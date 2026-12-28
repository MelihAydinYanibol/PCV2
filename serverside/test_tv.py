"""Tests for the TV endpoints. Run from serverside/:  python -m unittest test_tv"""

import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from flask import Flask

from auth import init_auth
from tv import evaluate, init_tv

TODAY = date.today().isoformat()
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
PARENT = {"Authorization": "Bearer parent-token"}
TV = {"Authorization": "Bearer tv-token"}
HA = {"Authorization": "Bearer ha-token"}


def every_day(seconds):
    return {d: seconds for d in DAYS}


class TvTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        env = {"DASHBOARD_PASSWORD": "a long passphrase", "DASHBOARD_API_TOKEN": "parent-token",
               "TV_TOKEN": "tv-token", "HA_TOKEN": "ha-token", "AUTH_DISABLED": "false"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        app = Flask(__name__)
        db = os.path.join(tmp.name, "test.db")
        init_auth(app, db)
        self.pc_lockdown = None
        init_tv(app, db, lambda: self.pc_lockdown)
        self.http = app.test_client()
        self.put(limits={"OVERALL": every_day(3600), "yt": every_day(600)})

    def put(self, **data):
        return self.http.put("/api/tv/users/deniz", json=data, headers=PARENT)

    def sync(self, used=0, yt=0, device="a", day=TODAY, user="deniz", usage=None):
        return self.http.post("/api/tv/sync", headers=TV, json={
            "user": user, "device": device, "date": day, "active": True, "app": "yt",
            "usage": usage or {day: {"OVERALL": used, "yt": yt}}})

    def data(self, response, code=200):
        self.assertEqual(response.status_code, code, response.get_json())
        return response.get_json()["data"]

    def test_tv_token_only_opens_the_launcher_endpoints(self):
        self.assertEqual(self.http.get("/api/tv/status", headers=TV).status_code, 200)
        self.assertEqual(self.sync().status_code, 200)
        for method, path in [("get", "/api/tv/users"), ("put", "/api/tv/users/deniz"), ("delete", "/api/tv/users/deniz"),
                             ("post", "/api/tv/users/deniz/exceptions"), ("get", "/api/limits")]:
            self.assertEqual(getattr(self.http, method)(path, headers=TV).status_code, 401, path)
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self.http.get("/api/tv/status", headers=headers).status_code, 401)

    def test_limits_count_down_and_block(self):
        d = self.data(self.sync(used=600, yt=100))
        self.assertEqual((d["allowed"], d["remaining_seconds"], d["reason"]), (True, 3000, None))
        self.assertEqual(d["apps"], {"yt": {"remaining_seconds": 500}})
        d = self.data(self.sync(used=3600, yt=100))
        self.assertEqual((d["allowed"], d["remaining_seconds"], d["reason"]), (False, 0, "limit"))

    def test_repeating_is_harmless_and_a_reset_tv_gives_no_time_back(self):
        for used in (600, 600, 0):
            self.assertEqual(self.data(self.sync(used=used))["remaining_seconds"], 3000)

    def test_two_tvs_share_the_limit(self):
        self.sync(used=600, device="a")
        self.assertEqual(self.data(self.sync(used=1000, device="b"))["remaining_seconds"], 2000)

    def test_unset_is_unlimited_and_zero_is_blocked(self):
        self.put(limits={})
        d = self.data(self.sync(used=80000))
        self.assertEqual((d["allowed"], d["remaining_seconds"], d["apps"]), (True, None, {}))
        self.put(limits={"OVERALL": every_day(0)})
        self.assertFalse(self.data(self.sync())["allowed"])

    def test_exceptions_add_set_and_delete(self):
        self.sync(used=3600)
        add = lambda t: self.data(self.http.post("/api/tv/users/deniz/exceptions", headers=PARENT, json={"exception_time": t}), 201)
        first = add(900)["exceptions"][0]["id"]
        self.assertEqual(self.data(self.sync(used=3600))["remaining_seconds"], 900)
        add("7200")
        self.assertEqual(self.data(self.sync(used=3600))["remaining_seconds"], 3600)
        self.data(self.http.delete(f"/api/tv/users/deniz/exceptions/{first}", headers=PARENT))
        self.assertEqual(self.http.delete(f"/api/tv/users/deniz/exceptions/{first}", headers=PARENT).status_code, 404)
        for bad in (True, None, 1.5, "soon", "-5", 10 ** 9):
            r = self.http.post("/api/tv/users/deniz/exceptions", headers=PARENT, json={"exception_time": bad})
            self.assertEqual(r.status_code, 400, bad)

    def test_paused(self):
        self.put(paused=True, message="Homework first")
        d = self.data(self.sync())
        self.assertEqual((d["allowed"], d["reason"], d["message"]), (False, "disabled", "Homework first"))
        self.put(paused=False)
        self.assertTrue(self.data(self.sync())["allowed"])  # limits were kept
        self.assertEqual(self.data(self.sync())["remaining_seconds"], 3600)

    def test_night_lockdown(self):
        night = {"enabled": True, "per_day": False, "all_days": {"blocked": [["22:00", "07:00"]], "whitelist": []}}
        user = {"limits": {"OVERALL": every_day(3600)}, "night_lockdown": None, "paused": False, "message": None}
        at = lambda h, m: datetime(2026, 12, 28, h, m)
        run = lambda u, now: evaluate(u, [], {}, now.date(), night, now)
        self.assertEqual(run(user, at(12, 0))["remaining_seconds"], 3600)
        self.assertEqual(run(user, at(21, 30))["remaining_seconds"], 1800)
        self.assertEqual(run(user, at(12, 0))["locks_at"], int(at(22, 0).timestamp()))
        d = run(user, at(23, 0))
        self.assertIsNone(d["locks_at"])
        self.assertEqual((d["allowed"], d["reason"]), (False, "lockdown"))
        # The end minute is still blocked, as on the computer
        self.assertEqual(d["blocked_until"], int(datetime(2026, 12, 29, 7, 1).timestamp()))
        # A schedule of its own replaces the computer's
        self.assertTrue(run({**user, "night_lockdown": {"enabled": False}}, at(23, 0))["allowed"])

    def test_follows_the_computers_lockdown_by_default(self):
        self.pc_lockdown = {"enabled": True, "per_day": False, "all_days": {"blocked": [["00:00", "23:59"]], "whitelist": []}}
        self.assertEqual(self.data(self.sync())["reason"], "lockdown")
        self.put(night_lockdown={"enabled": False})
        self.assertTrue(self.data(self.sync())["allowed"])

    def test_late_usage_is_stored_on_its_own_day(self):
        old = (date.today() - timedelta(days=2)).isoformat()
        self.sync(usage={old: {"OVERALL": 500}, TODAY: {"OVERALL": 100}})
        get = lambda q="": self.data(self.http.get("/api/tv/users/deniz" + q, headers=PARENT))
        self.assertEqual(get("?date=" + old)["usage"], {"OVERALL": 500})
        self.assertEqual(get()["usage"], {"OVERALL": 100})
        self.assertEqual(get()["devices"][0]["device"], "a")

    def test_bad_requests(self):
        self.assertEqual(self.sync(user="nobody").status_code, 400)  # not 404, see tv.py
        self.assertEqual(self.sync(day="2010-01-01").status_code, 400)
        self.assertEqual(self.sync(usage={TODAY: {"OVERALL": -5}}).status_code, 400)
        self.assertEqual(self.sync(usage={TODAY: []}).status_code, 400)
        self.assertEqual(self.http.post("/api/tv/sync", headers=TV, data="x").status_code, 400)
        for bad in ({"limits": {"OVERALL": {"Someday": 5}}}, {"limits": {"OVERALL": {"Monday": -1}}}, {"limits": []},
                    {"night_lockdown": {"all_days": {"blocked": [["25:00", "07:00"]]}}}, {"paused": "yes"}, {"limit": {}}):
            self.assertEqual(self.put(**bad).status_code, 400, bad)

    def test_devices_report_how_long_ago_they_were_seen(self):
        self.sync(used=100, device="living room")
        [device] = self.data(self.http.get("/api/tv/users/deniz", headers=PARENT))["devices"]
        self.assertEqual((device["device"], device["active"], device["app"]), ("living room", True, "yt"))
        self.assertLess(device["seconds_ago"], 5)

    def presence(self, code=200, **data):
        self.data(self.http.post("/api/tv/presence", headers=TV, json={"device": "a", **data}), code)

    def overview(self):
        return self.data(self.http.get("/api/tv/overview", headers=HA))

    def test_home_assistant_token_only_reads_the_overview(self):
        self.assertEqual(self.http.get("/api/tv/overview", headers=HA).status_code, 200)
        self.assertEqual(self.http.get("/api/tv/overview", headers=TV).status_code, 401)
        for method, path in [("get", "/api/tv/users"), ("put", "/api/tv/users/deniz"), ("post", "/api/tv/sync"),
                             ("post", "/api/tv/presence"), ("get", "/api/limits")]:
            self.assertEqual(getattr(self.http, method)(path, headers=HA).status_code, 401, path)

    def test_who_is_watching(self):
        self.sync(used=600)
        self.presence(session="session-1", user="Deniz", pcv2_user="deniz", seconds=300, watched=240, watching=True)
        d = self.overview()
        [tv] = d["tvs"]
        self.assertEqual((tv["user"], tv["kid"], tv["watching"], tv["watched_seconds"], tv["app"]), ("Deniz", True, True, 240, "yt"))
        age = datetime.now().astimezone() - datetime.fromisoformat(tv["signed_in_at"])
        self.assertAlmostEqual(age.total_seconds(), 300, delta=5)
        self.assertEqual(d["kids"], [{"name": "deniz", "used_seconds": 600, "allowed": True, "remaining_seconds": 3000, "reason": None}])
        # Reports of the same sign-in don't add another one
        self.presence(session="session-1", user="Deniz", pcv2_user="deniz", seconds=360, watched=300)
        self.assertEqual(len(self.overview()["logins"]), 1)
        self.presence()
        [tv] = self.overview()["tvs"]
        self.assertEqual((tv["user"], tv["watched_seconds"], tv["last_login"]["user"]), (None, 0, "Deniz"))
        self.presence(session="session-2", user="Parent")
        d = self.overview()
        self.assertEqual((d["tvs"][0]["user"], d["tvs"][0]["kid"]), ("Parent", False))
        self.assertEqual([(x["user"], x["until"] is None) for x in d["logins"]], [("Parent", True), ("Deniz", False)])

    def test_a_tv_that_lost_power_is_not_watched_for_ever(self):
        self.presence(session="session-1", user="Parent", watching=True)
        with mock.patch("tv.time.time", return_value=datetime.now().timestamp() + 200):
            self.assertIsNone(self.overview()["tvs"][0]["user"])

    def test_bad_presence(self):
        for bad in ({"user": "x"}, {"user": "x", "session": "session-1", "seconds": -1}, {"user": "x", "session": "session-1", "watched": "1"}):
            self.assertEqual(self.http.post("/api/tv/presence", headers=TV, json=bad).status_code, 400, bad)

    def test_delete_user(self):
        self.sync(used=100)
        self.data(self.http.delete("/api/tv/users/deniz", headers=PARENT))
        self.assertEqual(self.http.get("/api/tv/users/deniz", headers=PARENT).status_code, 404)
        self.assertEqual(self.data(self.http.get("/api/tv/users", headers=PARENT)), [])


if __name__ == "__main__":
    unittest.main()
