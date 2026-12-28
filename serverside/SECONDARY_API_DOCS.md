# Secondary Server API - Documentation

## Overview

The Secondary Server API acts as a **buffering proxy** between the client and the primary API. It:

- ✅ Receives all requests from the web dashboard
- ✅ Forwards requests to the primary API (client-side)
- ✅ If primary API is down, automatically **queues** requests to SQLite
- ✅ Periodically syncs queued requests when primary API comes back online
- ✅ Provides status and queue management endpoints

## Architecture

```
[Dashboard] → [Secondary API (Server)] → [Primary API (Client)]
                       ↓
                   [SQLite Queue]
                   (if offline)
```

## Setup

### Installation

Install Flask and requests:
```bash
pip install flask requests
```

### Run the Server

```bash
python secondary_api.py
```

The secondary API will start on `http://YOUR_SERVER_IP:5001`

### Update Dashboard

Change the API URL in `dashboard.html`:

**Before:**
```javascript
const API_URL = 'http://127.0.0.1:5000/api';
```

**After:**
```javascript
const API_URL = 'http://YOUR_SERVER_IP:5001/api';
```

## How It Works

### Scenario 1: Primary API Online (Normal Operation)
```
User Action → Secondary API (receives) → Forwards to Primary API → Returns response
```

### Scenario 2: Primary API Offline (Buffering)
```
User Action → Secondary API (receives) → Can't reach Primary → Queues request
            → Returns: "status": "queued"
            
[Time passes, Primary API comes back online]
            
Background Worker → Checks Primary Status → Syncs all queued requests
                  → Primary API processes them → Queue cleared
```

## Authentication

Every endpoint (and the dashboard at `/`) requires sign-in. Set `DASHBOARD_PASSWORD`
(or `DASHBOARD_PASSWORD_HASH`, made with `python auth.py --hash`) in `serverside/.env`.

- Browsers: sign in at `/login`; a session cookie is set. `POST /logout` ends it.
- Scripts: set `DASHBOARD_API_TOKEN` in `.env` and send `Authorization: Bearer <token>`.
- Unauthenticated API calls get `401 {"status": "error", "auth": "required"}`.
- Writes carrying an `Origin` header from another site get `403`.

The secondary API also authenticates itself to the primary API on the kid's PC: set
`PRIMARY_API_TOKEN` in `serverside/.env` to the same value as in `clientside/.env`. It is
sent as `Authorization: Bearer <token>` on every forwarded request and status probe; the
primary API rejects anything else with `401`.

```bash
curl -H "Authorization: Bearer $DASHBOARD_API_TOKEN" http://YOUR_SERVER:5035/api/server/status
```

## Widget

- `GET /widget` — embeddable page for homelab dashboards (see README → Homelab Dashboard Widget).
  The only page that may be framed by other sites (`WIDGET_FRAME_ANCESTORS`).
- `GET /api/widget/data` — read-only summary of today. Needs a sign-in, or the read-only
  `WIDGET_TOKEN` as `X-Widget-Key: <token>` (or `?key=<token>`).

```json
{
  "status": "success",
  "data": {
    "online": true,
    "pc_remaining": 4700, "pc_reason": "limit",
    "overall": { "limit": 9000, "used": 4300, "remaining": 4700, "running": true, "exception_added": 1800 },
    "lockdown": { "enabled": true, "active": false, "starts_at": "2026-10-14T22:00:00", "starts_in": 15261 },
    "apps": [{ "name": "chrome.exe", "limit": 3600, "used": 2950, "remaining": 650, "effective_remaining": 650 }],
    "pending_changes": 0,
    "status_text": "1h 18m left", "remaining_text": "1h 18m", "used_text": "1h 11m",
    "limit_text": "2h 30m", "lockdown_text": "22:00", "online_text": "Online"
  }
}
```

`pc_reason` is `limit`, `lockdown` (lockdown starts before the limit runs out),
`lockdown-active` or `null` (no limit). Times use this server's clock.

## TV

For the [Android TV launcher](https://github.com/MelihAydinYanibol/PCV2-AndroTVLauncher). The
data is stored on this server, not on the kid's computer, so nothing here is ever queued.

### For the launcher

These, and the passkey endpoints below, accept `Authorization: Bearer <TV_TOKEN>`. That token
opens nothing else.

- `GET /api/tv/status`: connection test.
- `POST /api/tv/presence`: who is signed in on the TV, for Home Assistant.
- `POST /api/tv/sync`: reports usage and returns the time left. Sent every 30 seconds while a
  kid watches. `usage` holds totals per day for that TV, so repeating a request is harmless,
  and a total never goes down. With several TVs the kid's time is added together.

```json
{"user": "deniz", "device": "living-room", "date": "2026-12-27", "active": true, "app": "com.netflix.ninja",
 "usage": {"2026-12-27": {"OVERALL": 1260, "com.netflix.ninja": 1200}}}
```

```json
{"status": "success", "data": {
  "server_date": "2026-12-27", "allowed": true, "remaining_seconds": 2340,
  "reason": null, "message": null, "blocked_until": null, "locks_at": 1798401600,
  "apps": {"com.netflix.ninja": {"remaining_seconds": 600}}}}
```

`remaining_seconds` is `null` without a limit. It counts exceptions and the next night
lockdown. `reason` is `limit`, `lockdown`, `disabled` (paused) or `null`. `locks_at` is
the Unix time when the next lockdown starts, or `null`. `blocked_until` is
the Unix time when a lockdown ends. An unknown user or a TV whose date is more than a day off
gets `400`, and the TV then uses its own offline limit.

### Passkey sign-in

Needs `PASSKEY_ORIGIN` and the `webauthn` package, otherwise the first call answers `409`.

```
POST   /api/tv/passkey/requests          {"kind": "login", "device"} or
                                         {"kind": "register", "user_id", "name", "device"}
                                         -> {"id", "url", "expires_in"}
GET    /api/tv/passkey/requests/<id>     {"state": "waiting" | "expired"} or, once,
                                         {"state": "done", "user_id"}
DELETE /api/tv/passkey/requests/<id>     cancel
DELETE /api/tv/passkey/users/<user_id>   remove all phones of a user
```

The TV shows `url` as a QR code. It leads to `/tv/pass/<token>`, which needs no sign-in: the token is
random, works for three minutes and ends with the first accepted passkey. Each challenge is good for one
try, and a fingerprint, face or screen lock is always required.

### For Home Assistant

`GET /api/tv/overview` also accepts `Authorization: Bearer <HA_TOKEN>`, a token that opens nothing else:

```json
{
  "tvs": [{"device": "living-room", "user": "Deniz", "kid": true, "watching": true,
           "app": "com.netflix.ninja", "signed_in_at": "2026-12-28T17:00:00+00:00", "watched_seconds": 1260,
           "last_login": {"user": "Deniz", "device": "living-room", "at": "...", "until": null, "watched_seconds": 1260}}],
  "kids": [{"name": "deniz", "allowed": true, "remaining_seconds": 2340, "reason": null, "used_seconds": 1260}],
  "logins": [{"user": "Deniz", "device": "living-room", "at": "...", "until": null, "watched_seconds": 1260}]
}
```

`user` is `null` while nobody is signed in, and `until` while that sign-in lasts. `logins` holds the newest 50;
they are deleted after 90 days.

### For the parent

These need the dashboard sign-in or `DASHBOARD_API_TOKEN`. The dashboard's TV page uses them.

```
GET    /api/tv/users                          all kids (?date=YYYY-MM-DD for another day)
GET    /api/tv/users/<name>                   settings, usage, exceptions, TVs, time left
PUT    /api/tv/users/<name>                   create or change
DELETE /api/tv/users/<name>                   delete, with all usage
POST   /api/tv/users/<name>/exceptions        {"exception_time": 1800, "date"?, "app_name"?, "reason"?}
DELETE /api/tv/users/<name>/exceptions/<id>
```

`PUT` takes any of these; what you leave out stays as it is:

| Field | |
|---|---|
| `limits` | `{app: {day: seconds}}` like `timelimit.json`, with `OVERALL` and Android package names. Unset = no limit, `0` = blocked |
| `night_lockdown` | same format as `PUT /api/nightlockdown`; `null` = follow the computer (default) |
| `paused` | `true` closes the TV for this kid until you set it back |
| `message` | shown on the TV instead of the standard text while it is closed |

In `devices`, `seconds_ago` is the time since that TV last reported.

As on the computer, an `exception_time` number adds or removes seconds, and text such as
`"7200"` sets the limit for that day.

## Endpoints

### Standard API Endpoints (Proxy)

All endpoints from the primary API are available through the secondary API:

```
GET    /api/limits
POST   /api/limits
GET    /api/limits/<app>
PUT    /api/limits/<app>
DELETE /api/limits/<app>

GET    /api/exceptions
POST   /api/exceptions
DELETE /api/exceptions/<date>/<app>

GET    /api/usage
PUT    /api/usage/<date>/<app>

GET    /api/nightlockdown
PUT    /api/nightlockdown

GET    /api/config
POST   /api/config
```

**Response when Primary is Offline (Write Operations):**
```json
{
  "status": "queued",
  "message": "Primary API unavailable. Request queued for later processing.",
  "primary_status": "offline"
}
```

### Server Management Endpoints

#### Get Server & Primary Status
```bash
GET /api/server/status
```

Response:
```json
{
  "status": "success",
  "data": {
    "server_status": "online",
    "primary_api": "online",
    "queue": {
      "pending": 0,
      "synced": 5,
      "failed": 0
    },
    "timestamp": "2026-01-17T21:30:00.123456"
  }
}
```

#### Get Request Queue
```bash
GET /api/server/queue
```

Response:
```json
{
  "status": "success",
  "data": {
    "count": 2,
    "items": [
      {
        "id": 1,
        "method": "POST",
        "endpoint": "/limits",
        "data": {
          "app_name": "chrome.exe",
          "limits": {...}
        }
      },
      {
        "id": 2,
        "method": "PUT",
        "endpoint": "/exceptions/2026-01-17/discord.exe",
        "data": {...}
      }
    ]
  }
}
```

#### Manually Trigger Sync
```bash
POST /api/server/sync
```

Response:
```json
{
  "status": "success",
  "data": {
    "synced": 2,
    "failed": 0
  }
}
```

#### Clear Queue
```bash
POST /api/server/queue/clear
```

⚠️ **Warning**: This deletes all queued requests!

## Configuration

Edit these settings in `secondary_api.py`:

```python
PRIMARY_API_URL = 'http://127.0.0.1:5000/api'  # Primary API location
QUEUE_DB = 'request_queue.db'                   # SQLite database file
SYNC_INTERVAL = 5                               # Check every 5 seconds
REQUEST_TIMEOUT = 2                             # Timeout for requests
```

## Examples

### Using cURL

```bash
# Check if primary API is available
curl http://YOUR_SERVER:5001/api/server/status

# Create app (will queue if primary offline)
curl -X POST http://YOUR_SERVER:5001/api/limits \
  -H "Content-Type: application/json" \
  -d '{
    "app_name": "chrome.exe",
    "limits": {
      "Monday": 3600,
      "Tuesday": 3600,
      ...
    }
  }'

# Check queue
curl http://YOUR_SERVER:5001/api/server/queue

# Manually sync
curl -X POST http://YOUR_SERVER:5001/api/server/sync
```

### Using Python

```python
import requests

# Check status
response = requests.get('http://YOUR_SERVER:5001/api/server/status')
print(response.json())

# Get queue
response = requests.get('http://YOUR_SERVER:5001/api/server/queue')
queue = response.json()
print(f"Queued requests: {queue['data']['count']}")
```

## Database Schema

The `request_queue.db` SQLite database contains:

```sql
CREATE TABLE request_queue (
    id INTEGER PRIMARY KEY,
    method TEXT,              -- GET, POST, PUT, DELETE
    endpoint TEXT,            -- /limits, /exceptions, etc.
    data TEXT,               -- JSON payload
    created_at TIMESTAMP,    -- When request was queued
    retry_count INTEGER,     -- Number of sync attempts
    status TEXT              -- pending, synced, failed
)
```

## Troubleshooting

### Primary API Not Connecting

Check the `PRIMARY_API_URL` setting matches your primary API location:

```python
PRIMARY_API_URL = 'http://127.0.0.1:5000/api'  # Adjust IP/port as needed
```

If the log shows `Primary API rejected the token` (probe returns `401`), `PRIMARY_API_TOKEN`
differs between `serverside/.env` and `clientside/.env`.

### Requests Not Syncing

1. Check if primary API is online:
   ```bash
   curl http://YOUR_SERVER:5001/api/server/status
   ```

2. Manually trigger sync:
   ```bash
   curl -X POST http://YOUR_SERVER:5001/api/server/sync
   ```

3. Check queue contents:
   ```bash
   curl http://YOUR_SERVER:5001/api/server/queue
   ```

### Queue Growing Too Large

- Ensure primary API is actually online and responding
- Check if there are connectivity issues between server and client
- Manually clear if needed (data loss!):
  ```bash
  curl -X POST http://YOUR_SERVER:5001/api/server/queue/clear
  ```

## Deployment

### On Linux Server

```bash
# Install
pip install flask requests

# Run with nohup (stays running)
nohup python secondary_api.py > api.log 2>&1 &

# Check status
tail -f api.log
```

### Using systemd Service

Create `/etc/systemd/system/parental-secondary-api.service`:

```ini
[Unit]
Description=Parental Control Secondary API
After=network.target

[Service]
Type=simple
User=your_user
WorkingDirectory=/path/to/serverside
ExecStart=/usr/bin/python3 secondary_api.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Then:
```bash
sudo systemctl enable parental-secondary-api
sudo systemctl start parental-secondary-api
sudo systemctl status parental-secondary-api
```

## Security Notes

Password sign-in, CSRF protection and brute-force lockout are built in (see `auth.py`). For internet deployment also:

1. Use HTTPS/TLS encryption (reverse proxy) and set `TRUST_PROXY=true`, `COOKIE_SECURE=true`
2. Prefer `DASHBOARD_PASSWORD_HASH` over a plain password
3. Validate all input data
4. Add rate limiting
5. Use proper firewall rules
6. Consider reverse proxy (nginx)

## Flow Diagram

```
┌─────────────────────────────────────────────────────────────┐
│ Dashboard (Web Interface)                                    │
└──────────────────┬──────────────────────────────────────────┘
                   │ HTTP Requests
                   ↓
┌─────────────────────────────────────────────────────────────┐
│ Secondary Server API (Port 5001)                            │
│  • Receives all requests                                     │
│  • Acts as proxy to primary API                             │
│  • Queues if primary unavailable                            │
└──────────┬─────────────────────────────┬────────────────────┘
           │                             │
    Primary Online    Primary Offline
           │                    │
           ↓                    ↓
    ┌─────────────────┐  ┌──────────────┐
    │ Primary API     │  │ SQLite Queue │
    │ (Port 5000)     │  │ (Buffering)  │
    │ Client-side     │  │              │
    └─────────────────┘  └──────────────┘
           ↑                    │
           │                    │
           └────── Sync ────────┘
        (When Online Again)
```
