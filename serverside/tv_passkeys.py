"""
Passkey sign-in for the Android TV launcher.

The TV shows a QR code, a phone opens it, the owner approves with a fingerprint or
face (Samsung Pass, Google Password Manager, iCloud Keychain, ...), and the TV learns
who it was. Set up a phone the same way, from the TV's Admin page.

1. The TV asks for a request (TV_TOKEN) and gets ``id`` (for polling) and ``url`` (QR).
2. The phone opens ``url``. Its long random token is the only thing the page needs.
3. The phone creates or uses a passkey; this server verifies it.
4. The TV polls the request and reads the result once.

Passkeys belong to one HTTPS domain, set as PASSKEY_ORIGIN. The ``webauthn`` package
does the cryptography; without it, or without PASSKEY_ORIGIN, only this feature is off.
"""

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlparse

from flask import Blueprint, jsonify, request, send_from_directory

try:
    import webauthn
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
except ImportError:
    webauthn = None

LIFETIME = 180       # seconds a QR code works
MAX_REQUESTS = 100   # open QR codes at once
USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
HERE = os.path.dirname(os.path.abspath(__file__))


def passkey_origin():
    """(origin, domain) from PASSKEY_ORIGIN, or None if it can't be used for passkeys."""
    parsed = urlparse((os.getenv("PASSKEY_ORIGIN") or "").strip().rstrip("/"))
    host = (parsed.hostname or "").lower()
    # Browsers allow passkeys only on HTTPS domains (and on localhost, for testing)
    if not host or parsed.path or not (parsed.scheme == "https" or (parsed.scheme == "http" and host == "localhost")):
        return None
    if ":" in host or re.fullmatch(r"[\d.]+", host):
        return None
    return f"{parsed.scheme}://{parsed.netloc.lower()}", host


def init_tv_passkeys(app, db_path):
    bp = Blueprint("tv_passkeys", __name__)
    lock = threading.Lock()
    open_requests = {}  # id -> request; short-lived, so memory is enough

    def db():
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    conn = db()
    conn.execute("""CREATE TABLE IF NOT EXISTS tv_passkeys (
        credential_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL,
        public_key BLOB NOT NULL, sign_count INTEGER NOT NULL, created_at INTEGER NOT NULL)""")
    conn.commit()
    conn.close()

    def ok(data):
        return jsonify({"status": "success", "data": data})

    def error(message, code):
        return jsonify({"status": "error", "message": message}), code

    def find(token):
        """The open request behind a phone's address. Call with the lock held."""
        now = time.time()
        for key in [k for k, r in open_requests.items() if r["expires"] < now]:
            del open_requests[key]
        return next((r for r in open_requests.values() if secrets.compare_digest(r["token"], token)), None)

    # ---------------------------------------------------- for the TV (TV_TOKEN)
    @bp.post("/api/tv/passkey/requests")
    def create_request():
        origin = passkey_origin()
        if webauthn is None:
            return error("Passkeys need the 'webauthn' package: pip install -r requirements.txt", 409)
        if origin is None:
            return error("Set PASSKEY_ORIGIN to this server's https:// address", 409)
        data = request.get_json(silent=True) or {}
        kind, user_id = data.get("kind"), data.get("user_id")
        if kind not in ("login", "register"):
            return error("kind must be 'login' or 'register'", 400)
        if kind == "register" and not (isinstance(user_id, str) and USER_ID.fullmatch(user_id)):
            return error("Invalid user_id", 400)
        item = {
            "id": secrets.token_urlsafe(16), "token": secrets.token_urlsafe(24), "kind": kind,
            "user_id": user_id if kind == "register" else None,
            "name": str(data.get("name") or "").strip()[:64] or "TV user",
            "device": str(data.get("device") or "TV").strip()[:64],
            "expires": time.time() + LIFETIME, "challenge": None, "state": "waiting",
        }
        with lock:
            find("")  # drops expired ones
            if len(open_requests) >= MAX_REQUESTS:
                return error("Too many open QR codes, try again in a few minutes", 429)
            open_requests[item["id"]] = item
        return ok({"id": item["id"], "url": f"{origin[0]}/tv/pass/{item['token']}", "expires_in": LIFETIME})

    @bp.get("/api/tv/passkey/requests/<request_id>")
    def poll(request_id):
        with lock:
            item = open_requests.get(request_id)
            if not item or item["expires"] < time.time():
                return ok({"state": "expired"})
            if item["state"] == "done":  # may be read only once
                del open_requests[request_id]
                return ok({"state": "done", "user_id": item["user_id"]})
            return ok({"state": "waiting"})

    @bp.delete("/api/tv/passkey/requests/<request_id>")
    def cancel(request_id):
        with lock:
            open_requests.pop(request_id, None)
        return ok({})

    @bp.delete("/api/tv/passkey/users/<user_id>")
    def forget(user_id):
        conn = db()
        gone = conn.execute("DELETE FROM tv_passkeys WHERE user_id = ?", (user_id,)).rowcount
        conn.commit()
        conn.close()
        return ok({"deleted": gone})

    # ------------------------------- for the phone (the address is the secret)
    @bp.get("/tv/pass/<token>")
    def page(token):
        response = send_from_directory(HERE, "tv_pass.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.post("/tv/pass/<token>/options")
    def options(token):
        origin = passkey_origin()
        with lock:
            item = find(token)
            if not item or item["state"] != "waiting" or not origin:
                return error("expired", 410)
            item["challenge"] = secrets.token_bytes(32)
            item = dict(item)
        if item["kind"] == "register":
            conn = db()
            known = conn.execute("SELECT credential_id FROM tv_passkeys WHERE user_id = ?", (item["user_id"],)).fetchall()
            conn.close()
            public_key = webauthn.generate_registration_options(
                rp_id=origin[1], rp_name="PCV2 TV", challenge=item["challenge"],
                user_id=item["user_id"].encode(), user_name=item["name"], user_display_name=item["name"],
                authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
                exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["credential_id"])) for k in known])
        else:
            public_key = webauthn.generate_authentication_options(
                rp_id=origin[1], challenge=item["challenge"], user_verification=UserVerificationRequirement.REQUIRED)
        return ok({"kind": item["kind"], "name": item["name"], "device": item["device"],
                   "options": json.loads(webauthn.options_to_json(public_key))})

    @bp.post("/tv/pass/<token>/verify")
    def verify(token):
        origin = passkey_origin()
        credential = request.get_json(silent=True)
        if not isinstance(credential, dict):
            return error("Send a JSON object", 400)
        with lock:
            item = find(token)
            if not item or item["state"] != "waiting" or not item["challenge"] or not origin:
                return error("expired", 410)
            # A challenge is good for one try only
            challenge, item["challenge"] = item["challenge"], None
        expected = {"expected_challenge": challenge, "expected_origin": origin[0], "expected_rp_id": origin[1],
                    "require_user_verification": True}
        conn = db()
        try:
            if item["kind"] == "register":
                result = webauthn.verify_registration_response(credential=credential, **expected)
                user_id = item["user_id"]
                conn.execute("INSERT INTO tv_passkeys VALUES (?, ?, ?, ?, ?, ?)",
                             (bytes_to_base64url(result.credential_id), user_id, item["name"],
                              result.credential_public_key, result.sign_count, int(time.time())))
            else:
                known = conn.execute("SELECT * FROM tv_passkeys WHERE credential_id = ?", (str(credential.get("id")),)).fetchone()
                if not known:
                    return error("unknown", 403)
                result = webauthn.verify_authentication_response(
                    credential=credential, credential_public_key=known["public_key"],
                    credential_current_sign_count=known["sign_count"], **expected)
                user_id = known["user_id"]
                conn.execute("UPDATE tv_passkeys SET sign_count = ? WHERE credential_id = ?",
                             (result.new_sign_count, known["credential_id"]))
            conn.commit()
        except Exception as e:  # anything the library or the database refuses is a failed try
            print(f"[PASSKEY] Refused: {type(e).__name__}: {e}")
            return error("refused", 403)
        finally:
            conn.close()
        with lock:
            item.update(state="done", user_id=user_id)
        return ok({})

    app.register_blueprint(bp)
