"""
TV endpoints for the PCV2 Android TV launcher
(https://github.com/MelihAydinYanibol/PCV2-AndroTVLauncher).

The TV reports how long each kid has watched and gets back how much time is left.
Unlike the computer's data, everything here is stored on this server, so it works
while the kid's computer is off.

* Limits have the same shape as timelimit.json, with Android package names
  (or OVERALL) instead of .exe names. An unset day means "no limit", 0 means blocked.
* Exceptions follow the same rules as on the computer: an int adds or removes
  seconds, a numeric string sets the limit for that day.
* Night lockdown is the computer's own schedule unless the kid has one for the TV.
"""

import json
import sqlite3
import time
from datetime import date as Date, datetime, timedelta, timezone

from flask import Blueprint, jsonify, request

from widget import DAYS, compute_limit, lockdown_info

OVERALL = "OVERALL"
DAY_SECONDS = 24 * 60 * 60
KEEP_USAGE_DAYS = 90
KEEP_LOGIN_DAYS = 90
PRESENCE_SECONDS = 150  # a TV reports every 60 seconds while somebody is signed in
ACCEPT_USAGE_DAYS = 31  # how old a day delivered late by a TV may be


class BadRequest(ValueError):
    """The request is invalid; the message is shown to the caller."""


# ---------------------------------------------------------------- validation
def _name(value):
    name = str(value or "").strip().lower()
    if not name or len(name) > 64 or "/" in name:
        raise BadRequest("Invalid user name")
    return name


def _date(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise BadRequest("Invalid date format. Use YYYY-MM-DD")


def _app(value):
    if not isinstance(value, str) or not value or len(value) > 200:
        raise BadRequest("Invalid app name")
    return value


def _limits(value):
    if not isinstance(value, dict):
        raise BadRequest("limits must be an object of {app: {day: seconds}}")
    result = {}
    for app, days in value.items():
        if not isinstance(days, dict) or any(d not in DAYS for d in days):
            raise BadRequest(f"Limits for {app} must use the day names {', '.join(DAYS)}")
        for secs in days.values():
            if secs is not None and (type(secs) is not int or not 0 <= secs <= DAY_SECONDS):
                raise BadRequest(f"Limits for {app} must be whole seconds from 0 to {DAY_SECONDS}, or null")
        result[_app(app)] = days
    return result


def _schedule(value):
    if not isinstance(value, dict):
        raise BadRequest("A schedule must be an object with 'blocked' and 'whitelist'")
    for key in ("blocked", "whitelist"):
        windows = value.get(key) or []
        if not isinstance(windows, list):
            raise BadRequest(f"'{key}' must be a list of [start, end] pairs")
        for window in windows:
            try:
                start, end = window
                datetime.strptime(start, "%H:%M"), datetime.strptime(end, "%H:%M")
            except (TypeError, ValueError):
                raise BadRequest(f"Invalid time window {window}. Use [\"HH:MM\", \"HH:MM\"] (24h)")
    return {"blocked": value.get("blocked") or [], "whitelist": value.get("whitelist") or []}


def _night_lockdown(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequest("night_lockdown must be an object, or null to follow the computer")
    days = value.get("days") or {}
    if not isinstance(days, dict) or any(d not in DAYS for d in days):
        raise BadRequest(f"night_lockdown days must be {', '.join(DAYS)}")
    return {
        "enabled": bool(value.get("enabled")),
        "per_day": bool(value.get("per_day")),
        "all_days": _schedule(value.get("all_days") or {}),
        "days": {d: _schedule(days.get(d) or {}) for d in DAYS},
    }


def _usage(value, today):
    """{date: {app: seconds}} -> rows. Days that are too old or in the future are skipped."""
    if not isinstance(value, dict):
        raise BadRequest("usage must be an object of {date: {app: seconds}}")
    rows = []
    for day, apps in value.items():
        day = _date(day)
        if not isinstance(apps, dict) or len(apps) > 500:
            raise BadRequest(f"Invalid usage for {day}")
        for app, secs in apps.items():
            if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not 0 <= secs <= 2 * DAY_SECONDS:
                raise BadRequest(f"Invalid usage for {app}")
            if today - timedelta(days=ACCEPT_USAGE_DAYS) <= day <= today:
                rows.append((day.isoformat(), _app(app), int(secs)))
    return rows


# ------------------------------------------------------------------- storage
class Store:
    def __init__(self, db_path):
        self.db_path = db_path
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tv_users (
                name TEXT PRIMARY KEY, limits TEXT NOT NULL DEFAULT '{}',
                night_lockdown TEXT, paused INTEGER NOT NULL DEFAULT 0, message TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS tv_exceptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT NOT NULL, date TEXT NOT NULL,
                app TEXT NOT NULL, time TEXT NOT NULL, reason TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS tv_usage (
                user TEXT NOT NULL, date TEXT NOT NULL, device TEXT NOT NULL, app TEXT NOT NULL,
                seconds INTEGER NOT NULL, PRIMARY KEY (user, date, device, app))""")
            db.execute("""CREATE TABLE IF NOT EXISTS tv_devices (
                user TEXT NOT NULL, device TEXT NOT NULL, last_seen TEXT NOT NULL,
                active INTEGER NOT NULL, app TEXT, PRIMARY KEY (user, device))""")
            # One row per sign-in on a TV, adults included. Times are Unix seconds.
            db.execute("""CREATE TABLE IF NOT EXISTS tv_logins (
                session TEXT PRIMARY KEY, device TEXT NOT NULL, user TEXT NOT NULL, pcv2_user TEXT,
                at INTEGER NOT NULL, last_seen INTEGER NOT NULL, watched INTEGER NOT NULL,
                watching INTEGER NOT NULL, ended INTEGER NOT NULL DEFAULT 0)""")

    def db(self):
        """Use as ``with store.db() as db``: commits, or rolls back on an error, and closes."""
        return _Connection(self.db_path)

    @staticmethod
    def user(db, name):
        row = db.execute("SELECT * FROM tv_users WHERE name = ?", (name,)).fetchone()
        return row and {
            "name": row["name"],
            "limits": json.loads(row["limits"]),
            "night_lockdown": json.loads(row["night_lockdown"]) if row["night_lockdown"] else None,
            "paused": bool(row["paused"]),
            "message": row["message"],
        }

    @staticmethod
    def exceptions(db, name, day):
        rows = db.execute("SELECT * FROM tv_exceptions WHERE user = ? AND date = ? ORDER BY id", (name, day))
        return [{"id": r["id"], "app_name": r["app"], "exception_time": json.loads(r["time"]), "reason": r["reason"]}
                for r in rows]

    @staticmethod
    def usage(db, name, day):
        """Seconds per app on that day, all TVs together."""
        rows = db.execute("SELECT app, SUM(seconds) s FROM tv_usage WHERE user = ? AND date = ? GROUP BY app", (name, day))
        return {r["app"]: r["s"] for r in rows}


class _Connection:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, timeout=10)
        self.conn.row_factory = sqlite3.Row

    def __enter__(self):
        return self.conn

    def __exit__(self, kind, *_):
        self.conn.rollback() if kind else self.conn.commit()
        self.conn.close()


# --------------------------------------------------------------------- rules
def evaluate(user, exceptions, usage, day, pc_lockdown, now=None):
    """What the kid may do right now, in the form the launcher expects."""
    now = now or datetime.now()
    weekday = DAYS[day.weekday()]
    by_app = {}
    for e in exceptions:
        by_app.setdefault(e["app_name"], []).append([e["exception_time"], e["reason"]])

    def left(app):
        limit = compute_limit(app, weekday, user["limits"], by_app)
        return None if limit["unlimited"] else max(0, limit["effective"] - usage.get(app, 0))

    remaining = left(OVERALL)
    reason = "limit" if remaining == 0 else None
    blocked_until = None

    lock = lockdown_info(user["night_lockdown"] if user["night_lockdown"] is not None else pc_lockdown, now)
    if lock["active"]:
        remaining, reason = 0, "lockdown"
        blocked_until = int(lock["ends_at"].timestamp()) if lock["ends_at"] else None
    elif lock["starts_at"]:
        until = max(0, int((lock["starts_at"] - now).total_seconds()))
        remaining = until if remaining is None else min(remaining, until)
    if user["paused"]:
        remaining, reason, blocked_until = 0, "disabled", None

    apps = {a: left(a) for a in {*user["limits"], *by_app} - {OVERALL}}
    return {
        "allowed": reason is None,
        "remaining_seconds": remaining,
        "reason": reason,
        "message": user["message"] if reason else None,
        "blocked_until": blocked_until,
        "locks_at": int(lock["starts_at"].timestamp()) if lock["starts_at"] and not lock["active"] else None,
        "apps": {a: {"remaining_seconds": s} for a, s in sorted(apps.items()) if s is not None},
    }


# ----------------------------------------------------------------- endpoints
def init_tv(app, db_path, pc_lockdown):
    """Adds /api/tv/*. ``pc_lockdown()`` returns the computer's night lockdown, or None."""
    store = Store(db_path)
    tv = Blueprint("tv", __name__, url_prefix="/api/tv")

    def ok(data, code=200):
        return jsonify({"status": "success", "data": data}), code

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise BadRequest("Send a JSON object")
        return data

    @tv.errorhandler(BadRequest)
    def bad_request(error):
        return jsonify({"status": "error", "message": str(error)}), 400

    def missing(what):
        return jsonify({"status": "error", "message": f"{what} not found"}), 404

    # ---- for the launcher (TV_TOKEN is enough)
    @tv.get("/status")
    def status():
        return ok({"api": 1})

    @tv.post("/sync")
    def sync():
        data = body()
        name = _name(data.get("user"))
        device = str(data.get("device") or "tv").strip()[:64]
        day, server_day = _date(data.get("date")), Date.today()
        # A TV with a wrong clock would book its usage on the wrong day. It then falls
        # back to its own offline limit. One day off is fine: midnight, time zones.
        if abs((day - server_day).days) > 1:
            raise BadRequest(f"The TV's date is {day}, but it is {server_day} here")
        rows = _usage(data.get("usage") or {}, day)
        front = data.get("app")
        with store.db() as db:
            user = store.user(db, name)
            if not user:
                # 400, not 404: a 404 tells the launcher that this server has no TV API
                raise BadRequest(f"No TV user named '{name}'. Create it with PUT /api/tv/users/{name}")
            # Totals, so repeating a request is harmless. They never shrink: a TV that was
            # reset starts at 0 again, which must not hand out the day's time twice.
            db.executemany(
                """INSERT INTO tv_usage (user, date, device, app, seconds) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (user, date, device, app) DO UPDATE SET seconds = MAX(seconds, excluded.seconds)""",
                [(name, d, device, a, s) for d, a, s in rows])
            db.execute("DELETE FROM tv_usage WHERE date < ?", ((server_day - timedelta(days=KEEP_USAGE_DAYS)).isoformat(),))
            db.execute("INSERT OR REPLACE INTO tv_devices (user, device, last_seen, active, app) VALUES (?, ?, ?, ?, ?)",
                       (name, device, datetime.now().isoformat(timespec="seconds"), int(bool(data.get("active"))),
                        front[:200] if isinstance(front, str) else None))
            exceptions = store.exceptions(db, name, day.isoformat())
            usage = store.usage(db, name, day.isoformat())
        return ok({"server_date": server_day.isoformat(), **evaluate(user, exceptions, usage, day, pc_lockdown())})

    def seconds(data, key):
        value = data.get(key, 0)
        if type(value) is not int or not 0 <= value <= 365 * DAY_SECONDS:
            raise BadRequest(f"{key} must be whole seconds")
        return value

    @tv.post("/presence")
    def presence():
        """Who is signed in on this TV right now; without "user" nobody is."""
        data = body()
        device = str(data.get("device") or "tv").strip()[:64]
        now = int(time.time())
        with store.db() as db:
            if not data.get("user"):
                db.execute("UPDATE tv_logins SET ended = 1, watching = 0, last_seen = ? WHERE device = ? AND ended = 0 AND last_seen >= ?",
                           (now, device, now - PRESENCE_SECONDS))
                db.execute("UPDATE tv_logins SET ended = 1, watching = 0 WHERE device = ? AND ended = 0", (device,))
                return ok({})
            session = str(data.get("session") or "")
            if not 8 <= len(session) <= 64:
                raise BadRequest("session must be a random text of 8 to 64 characters")
            user = str(data["user"]).strip()[:64]
            pcv2_user = _name(data["pcv2_user"]) if data.get("pcv2_user") else None
            db.execute("UPDATE tv_logins SET ended = 1, watching = 0 WHERE device = ? AND session != ? AND ended = 0", (device, session))
            # An age instead of a time, so a wrong clock on the TV doesn't matter
            db.execute(
                """INSERT INTO tv_logins (session, device, user, pcv2_user, at, last_seen, watched, watching) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (session) DO UPDATE SET last_seen = excluded.last_seen, watched = excluded.watched, watching = excluded.watching""",
                (session, device, user, pcv2_user, now - seconds(data, "seconds"), now, seconds(data, "watched"), int(bool(data.get("watching")))))
            db.execute("DELETE FROM tv_logins WHERE last_seen < ?", (now - KEEP_LOGIN_DAYS * DAY_SECONDS,))
        return ok({})

    # ---- for Home Assistant (HA_TOKEN is enough)
    @tv.get("/overview")
    def overview():
        now, today = int(time.time()), Date.today()

        def iso(ts):
            return datetime.fromtimestamp(ts, timezone.utc).isoformat()

        def signed_in(row):
            return not row["ended"] and row["last_seen"] >= now - PRESENCE_SECONDS

        def login(row):
            return {"user": row["user"], "device": row["device"], "at": iso(row["at"]), "watched_seconds": row["watched"],
                    "until": None if signed_in(row) else iso(row["last_seen"])}

        with store.db() as db:
            tvs = []
            for row in db.execute("SELECT *, MAX(at) FROM tv_logins GROUP BY device ORDER BY device").fetchall():
                here = signed_in(row)
                app_row = here and row["watching"] and row["pcv2_user"] and db.execute(
                    "SELECT app FROM tv_devices WHERE user = ? AND device = ?", (row["pcv2_user"], row["device"])).fetchone()
                tvs.append({
                    "device": row["device"], "user": row["user"] if here else None, "kid": bool(here and row["pcv2_user"]),
                    "signed_in_at": iso(row["at"]) if here else None, "watched_seconds": row["watched"] if here else 0,
                    "watching": bool(here and row["watching"]), "app": app_row["app"] if app_row else None,
                    "last_login": login(row),
                })
            kids = []
            for name in [r["name"] for r in db.execute("SELECT name FROM tv_users ORDER BY name").fetchall()]:
                info = details(db, store.user(db, name), today)
                kids.append({"name": name, "used_seconds": info["usage"].get(OVERALL, 0),
                             **{k: info["now"][k] for k in ("allowed", "remaining_seconds", "reason")}})
            logins = [login(r) for r in db.execute("SELECT * FROM tv_logins ORDER BY at DESC LIMIT 50")]
        return ok({"tvs": tvs, "kids": kids, "logins": logins})

    # ---- for the parent (dashboard sign-in or DASHBOARD_API_TOKEN)
    def details(db, user, day):
        now = datetime.now()
        exceptions = store.exceptions(db, user["name"], day.isoformat())
        usage = store.usage(db, user["name"], day.isoformat())
        devices = db.execute("SELECT device, last_seen, active, app FROM tv_devices WHERE user = ? ORDER BY device", (user["name"],))
        return {
            **user, "date": day.isoformat(), "usage": usage, "exceptions": exceptions,
            # An age, because the browser may be in another time zone than this server
            "devices": [{**dict(d), "active": bool(d["active"]),
                         "seconds_ago": max(0, int((now - datetime.fromisoformat(d["last_seen"])).total_seconds()))}
                        for d in devices],
            "now": evaluate(user, exceptions, usage, day, pc_lockdown()) if day == Date.today() else None,
        }

    def asked_day():
        return _date(request.args["date"]) if "date" in request.args else Date.today()

    @tv.get("/users")
    def users():
        day = asked_day()
        with store.db() as db:
            names = [r["name"] for r in db.execute("SELECT name FROM tv_users ORDER BY name")]
            return ok([details(db, store.user(db, n), day) for n in names])

    @tv.get("/users/<name>")
    def get_user(name):
        name, day = _name(name), asked_day()
        with store.db() as db:
            user = store.user(db, name)
            return ok(details(db, user, day)) if user else missing("TV user")

    @tv.put("/users/<name>")
    def put_user(name):
        """Creates or updates a user. Fields that are left out keep their value."""
        name, data = _name(name), body()
        unknown = set(data) - {"limits", "night_lockdown", "paused", "message"}
        if unknown:
            raise BadRequest(f"Unknown fields: {', '.join(sorted(unknown))}")
        with store.db() as db:
            old = store.user(db, name)
            user = old or {"name": name, "limits": {}, "night_lockdown": None, "paused": False, "message": None}
            if "limits" in data:
                user["limits"] = _limits(data["limits"])
            if "night_lockdown" in data:
                user["night_lockdown"] = _night_lockdown(data["night_lockdown"])
            if "paused" in data:
                if not isinstance(data["paused"], bool):
                    raise BadRequest("paused must be true or false")
                user["paused"] = data["paused"]
            if "message" in data:
                user["message"] = str(data["message"])[:300] if data["message"] else None
            db.execute("INSERT OR REPLACE INTO tv_users (name, limits, night_lockdown, paused, message) VALUES (?, ?, ?, ?, ?)",
                       (name, json.dumps(user["limits"]),
                        json.dumps(user["night_lockdown"]) if user["night_lockdown"] is not None else None,
                        int(user["paused"]), user["message"]))
            return ok(details(db, user, Date.today()), 200 if old else 201)

    @tv.delete("/users/<name>")
    def delete_user(name):
        name = _name(name)
        with store.db() as db:
            if not store.user(db, name):
                return missing("TV user")
            db.execute("DELETE FROM tv_users WHERE name = ?", (name,))
            db.execute("DELETE FROM tv_logins WHERE pcv2_user = ?", (name,))
            for table in ("tv_exceptions", "tv_usage", "tv_devices"):
                db.execute(f"DELETE FROM {table} WHERE user = ?", (name,))
        return ok({"deleted": name})

    @tv.post("/users/<name>/exceptions")
    def add_exception(name):
        """Same body as POST /api/exceptions; date defaults to today, app_name to OVERALL."""
        name, data = _name(name), body()
        day = _date(data["date"]) if data.get("date") else Date.today()
        app_name = _app(data.get("app_name") or OVERALL)
        value = data.get("exception_time")
        try:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError
            if abs(int(value)) > DAY_SECONDS or (isinstance(value, str) and int(value) < 0):
                raise ValueError
        except ValueError:
            raise BadRequest('exception_time must be seconds to add (3600, -600) or the new limit as text ("7200")')
        reason = str(data["reason"])[:300] if data.get("reason") else None
        with store.db() as db:
            user = store.user(db, name)
            if not user:
                return missing("TV user")
            db.execute("INSERT INTO tv_exceptions (user, date, app, time, reason) VALUES (?, ?, ?, ?, ?)",
                       (name, day.isoformat(), app_name, json.dumps(value), reason))
            return ok(details(db, user, day), 201)

    @tv.delete("/users/<name>/exceptions/<int:exception_id>")
    def delete_exception(name, exception_id):
        with store.db() as db:
            gone = db.execute("DELETE FROM tv_exceptions WHERE id = ? AND user = ?", (exception_id, _name(name))).rowcount
        return ok({"deleted": exception_id}) if gone else missing("Exception")

    app.register_blueprint(tv)
