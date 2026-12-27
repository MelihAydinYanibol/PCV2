"""Tests for passkey sign-in on the TV, with a small software authenticator.
Run from serverside/:  python -m unittest test_tv_passkeys"""

import hashlib
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask
from webauthn.helpers import bytes_to_base64url as b64

from auth import init_auth
from tv_passkeys import init_tv_passkeys, passkey_origin

ORIGIN = "https://pcv2.example.com"
TV = {"Authorization": "Bearer a-long-tv-token-for-tests"}


class Phone:
    """Creates and uses one passkey, like Samsung Pass would."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = os.urandom(16)

    def _client(self, kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def _answer(self, **response):
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key",
                "response": {k: b64(v) for k, v in response.items()}}

    def create(self, options, origin=ORIGIN, flags=0x45):
        n = self.key.public_key().public_numbers()
        public = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        data = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([flags]) + bytes(4) + bytes(16)
                + len(self.id).to_bytes(2, "big") + self.id + public)
        return self._answer(clientDataJSON=self._client("webauthn.create", options["challenge"], origin),
                            attestationObject=cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}))

    def sign(self, options, origin=ORIGIN, flags=0x05):
        client = self._client("webauthn.get", options["challenge"], origin)
        data = hashlib.sha256(options["rpId"].encode()).digest() + bytes([flags]) + bytes(4)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._answer(clientDataJSON=client, authenticatorData=data, signature=signature)


class PasskeyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.dict(os.environ, {
            "DASHBOARD_PASSWORD": "a long passphrase", "TV_TOKEN": TV["Authorization"][7:],
            "PASSKEY_ORIGIN": ORIGIN, "AUTH_DISABLED": "false"})
        patch.start()
        self.addCleanup(patch.stop)
        app = Flask(__name__)
        db = os.path.join(tmp.name, "test.db")
        init_auth(app, db)
        init_tv_passkeys(app, db)
        self.http = app.test_client()

    def start(self, kind="login", **extra):
        r = self.http.post("/api/tv/passkey/requests", headers=TV, json={"kind": kind, "device": "living-room", **extra})
        self.assertEqual(r.status_code, 200, r.get_json())
        d = r.get_json()["data"]
        self.assertTrue(d["url"].startswith(ORIGIN + "/tv/pass/"))
        return d["id"], d["url"][len(ORIGIN):]

    def options(self, path):
        r = self.http.post(path + "/options", headers={"Origin": "http://localhost"})
        return r.get_json()["data"]["options"] if r.status_code == 200 else r.status_code

    def verify(self, path, answer):
        return self.http.post(path + "/verify", json=answer).status_code

    def poll(self, request_id):
        return self.http.get("/api/tv/passkey/requests/" + request_id, headers=TV).get_json()["data"]

    def enrol(self, user="u1"):
        phone = Phone()
        rid, path = self.start("register", user_id=user, name="Parent")
        self.assertEqual(self.verify(path, phone.create(self.options(path))), 200)
        self.assertEqual(self.poll(rid), {"state": "done", "user_id": user})
        return phone

    def test_set_up_and_sign_in(self):
        parent, kid = self.enrol("u1"), self.enrol("u2")
        for phone, user in ((kid, "u2"), (parent, "u1")):
            rid, path = self.start()
            self.assertEqual(self.poll(rid), {"state": "waiting"})
            self.assertEqual(self.verify(path, phone.sign(self.options(path))), 200)
            self.assertEqual(self.poll(rid), {"state": "done", "user_id": user})
            self.assertEqual(self.poll(rid), {"state": "expired"})  # the result is read once
            self.assertEqual(self.options(path), 410)

    def test_refuses_forged_answers(self):
        phone = self.enrol()
        for bad in ({"origin": "https://evil.example.com"}, {"flags": 0x01}):  # wrong site, no fingerprint
            rid, path = self.start()
            self.assertEqual(self.verify(path, phone.sign(self.options(path), **bad)), 403)
            self.assertEqual(self.poll(rid), {"state": "waiting"})
        rid, path = self.start()
        stranger = Phone()
        self.assertEqual(self.verify(path, stranger.sign(self.options(path))), 403)
        stranger.id = phone.id  # right passkey id, wrong key
        self.assertEqual(self.verify(path, stranger.sign(self.options(path))), 403)
        self.assertEqual(self.poll(rid), {"state": "waiting"})

    def test_an_answer_works_for_one_code_only(self):
        phone = self.enrol()
        _, first = self.start()
        answer = phone.sign(self.options(first))
        rid, second = self.start()
        self.options(second)
        self.assertEqual(self.verify(second, answer), 403)
        self.assertEqual(self.verify(second, answer), 410)  # the challenge is used up
        self.assertEqual(self.poll(rid), {"state": "waiting"})

    def test_login_code_cannot_add_a_passkey(self):
        rid, path = self.start("login", user_id="u1")
        options = self.options(path)
        self.assertEqual(self.verify(path, Phone().create({**options, "rp": {"id": options["rpId"]}})), 403)

    def test_codes_expire(self):
        rid, path = self.start()
        with mock.patch("tv_passkeys.time.time", return_value=time.time() + 181):
            self.assertEqual(self.poll(rid), {"state": "expired"})
            self.assertEqual(self.options(path), 410)

    def test_forget_a_users_phones(self):
        phone = self.enrol()
        self.assertEqual(self.http.delete("/api/tv/passkey/users/u1", headers=TV).get_json()["data"], {"deleted": 1})
        _, path = self.start()
        self.assertEqual(self.verify(path, phone.sign(self.options(path))), 403)

    def test_access(self):
        self.assertEqual(self.http.post("/api/tv/passkey/requests", json={"kind": "login"}).status_code, 401)
        self.assertEqual(self.http.delete("/api/tv/passkey/users/u1").status_code, 401)
        page = self.http.get("/tv/pass/whatever")  # the page itself holds no data
        self.assertEqual((page.status_code, page.headers["X-Frame-Options"]), (200, "DENY"))
        page.close()
        self.assertEqual(self.http.post("/tv/pass/whatever/options").status_code, 410)
        for bad in ({}, {"kind": "x"}, {"kind": "register"}, {"kind": "register", "user_id": "../x"}):
            self.assertEqual(self.http.post("/api/tv/passkey/requests", headers=TV, json=bad).status_code, 400, bad)

    def test_origin_must_be_a_secure_domain(self):
        for value, good in {"https://a.example.com/": True, "http://localhost:5035": True, "http://a.example.com": False,
                            "https://192.168.1.10": False, "https://a.example.com/x": False, "": False}.items():
            with mock.patch.dict(os.environ, {"PASSKEY_ORIGIN": value}):
                self.assertEqual(passkey_origin() is not None, good, value)
                if not good:
                    r = self.http.post("/api/tv/passkey/requests", headers=TV, json={"kind": "login"})
                    self.assertEqual(r.status_code, 409)


if __name__ == "__main__":
    unittest.main()
