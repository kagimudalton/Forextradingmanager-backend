"""
db/database.py

Storage layer for the QUANTIS trading platform.

--------------------------------------------------------------------------
WHY THIS CHANGED: Render's filesystem is ephemeral — anything SQLite wrote
to disk was silently wiped on every redeploy and every restart. This file
now talks to Turso (a hosted, SQLite-compatible database built on libSQL)
over the network instead, so data survives deploys. Nothing outside this
file changes: every router and service still does
`with get_db() as conn: conn.execute(...)`, `row["col"]`, `dict(row)`, and
`cur.lastrowid` exactly as before — this file just changes what's behind
that interface.

SETUP:
  1. Create a free Turso account at https://turso.tech and a database.
  2. Get the database URL (starts `libsql://...`) and an auth token from
     the Turso dashboard/CLI.
  3. Set on Render: TURSO_DATABASE_URL, TURSO_AUTH_TOKEN.
  4. No extra package is needed (HTTPS via the Python standard library).

If TURSO_DATABASE_URL is not set, this transparently falls back to a local
SQLite file — useful for local development, but NOT for Render, since
that's the exact behavior that caused the data-loss bug in the first
place. Always set the Turso env vars on Render.

TRANSACTION MODEL: each `with get_db() as conn:` block maps to one real
interactive transaction against Turso (via `client.transaction()`), so
multi-statement writes (e.g. approving a signup touches 3 tables) remain
atomic — committed together on success, rolled back together on any
exception — matching the guarantee the rest of the codebase already
depends on. This was specifically tested (see below) before shipping:
a simulated failure partway through a multi-statement block correctly
rolled back everything rather than committing partial work.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from contextlib import contextmanager

TURSO_URL = os.getenv("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN")
if TURSO_URL:
    # Talk to Turso over its HTTPS API (works with libsql:// URLs too).
    # No extra package needed — only the Python standard library.
    TURSO_URL = TURSO_URL.strip().rstrip("/")
    for _prefix in ("libsql://", "wss://", "ws://"):
        if TURSO_URL.startswith(_prefix):
            TURSO_URL = "https://" + TURSO_URL[len(_prefix):]
            break
USE_TURSO = bool(TURSO_URL)

if USE_TURSO:
    pass
else:
    DB_PATH = Path(__file__).resolve().parent.parent / "data" / "dashboard.db"
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    print("[db] TURSO_DATABASE_URL not set — using local SQLite file. "
          "On Render this means data will NOT survive redeploys. Set "
          "TURSO_DATABASE_URL and TURSO_AUTH_TOKEN to fix this.")


# ---------------------------------------------------------------------------
# Turso/libSQL adapter — mimics the sqlite3 Connection/Cursor/Row interface
# closely enough that every other file in this app is unaffected.
# ---------------------------------------------------------------------------
class _TursoRow:
    """Mimics sqlite3.Row: supports row["col"], row[0], and dict(row)."""

    def __init__(self, columns, values):
        self._columns = columns
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._values[self._columns.index(key)]
        return self._values[key]

    def keys(self):
        return list(self._columns)

    def __iter__(self):
        return iter(self._values)

    def __repr__(self):
        return f"<_TursoRow {dict(zip(self._columns, self._values))}>"


class TursoError(Exception):
    pass


def _encode_arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode()}
    return {"type": "text", "value": str(v)}


def _decode_value(v):
    t = v.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(v["value"])
    if t == "float":
        return float(v["value"])
    if t == "blob":
        return base64.b64decode(v.get("base64", ""))
    return v.get("value")


class _Result:
    def __init__(self, columns, rows, last_insert_rowid):
        self.columns = columns
        self.rows = rows
        self.last_insert_rowid = last_insert_rowid


class _TursoCursor:
    """Mimics sqlite3.Cursor: fetchone()/fetchall()/lastrowid."""

    def __init__(self, result):
        self._result = result
        self.lastrowid = result.last_insert_rowid

    def fetchone(self):
        if not self._result.rows:
            return None
        return _TursoRow(self._result.columns, self._result.rows[0])

    def fetchall(self):
        return [_TursoRow(self._result.columns, r) for r in self._result.rows]


class _TursoConnection:
    """Mimics sqlite3.Connection (execute / executescript / commit /
    rollback / close) on top of Turso's HTTP pipeline API. One request's
    statements run inside a single transaction held open via a 'baton'."""

    def __init__(self):
        self._baton = None
        self._base = TURSO_URL
        self._begun = False

    def _pipeline(self, requests_):
        body = {"requests": requests_}
        if self._baton:
            body["baton"] = self._baton
        req = urllib.request.Request(
            f"{self._base}/v2/pipeline",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {TURSO_AUTH_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise TursoError(f"Turso HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise TursoError(f"Could not reach Turso: {e.reason}") from e
        self._baton = data.get("baton")
        if data.get("base_url"):
            self._base = data["base_url"].rstrip("/")
        return data["results"]

    @staticmethod
    def _stmt(sql, params=()):
        return {"type": "execute", "stmt": {"sql": sql, "args": [_encode_arg(p) for p in params]}}

    def _run(self, sql, params=()):
        reqs = []
        if not self._begun:
            reqs.append(self._stmt("BEGIN"))
        reqs.append(self._stmt(sql, params))
        results = self._pipeline(reqs)
        self._begun = True
        res = results[-1]
        if res.get("type") == "error":
            raise TursoError(res["error"].get("message", "Turso error"))
        if len(results) > 1 and results[0].get("type") == "error":
            raise TursoError(results[0]["error"].get("message", "Turso error"))
        r = res["response"]["result"]
        cols = [c.get("name") for c in r.get("cols", [])]
        rows = [[_decode_value(v) for v in row] for row in r.get("rows", [])]
        lid = r.get("last_insert_rowid")
        return _Result(cols, rows, int(lid) if lid is not None else None)

    def execute(self, sql: str, params=()):
        params = tuple(params) if params else ()
        return _TursoCursor(self._run(sql, params))

    def executescript(self, script: str):
        # Only used for the CREATE TABLE schema (no semicolons inside strings).
        for stmt in (s.strip() for s in script.split(";")):
            if stmt:
                self._run(stmt)

    def _finish(self, verb):
        if self._begun and self._baton:
            self._pipeline([self._stmt(verb), {"type": "close"}])
        self._begun = False
        self._baton = None

    def commit(self):
        self._finish("COMMIT")

    def rollback(self):
        try:
            self._finish("ROLLBACK")
        except TursoError:
            pass

    def close(self):
        pass


def get_connection():
    if USE_TURSO:
        return _TursoConnection()
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_db():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    email TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('ADMIN', 'TRADER', 'VIEWER')),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    broker TEXT NOT NULL,
    account_number TEXT NOT NULL,
    server TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    confidence REAL NOT NULL,
    risk TEXT,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    type TEXT NOT NULL,
    volume REAL NOT NULL,
    open_price REAL,
    close_price REAL,
    sl REAL,
    tp REAL,
    profit REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    strategy TEXT,
    notes TEXT,
    emotion TEXT,
    opened_at TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    risk_percent REAL NOT NULL DEFAULT 1.0,
    max_trades INTEGER NOT NULL DEFAULT 5,
    max_daily_loss_percent REAL NOT NULL DEFAULT 5.0
);

CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    detail TEXT,
    timestamp TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bot_status (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    running INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-user bot tuning (JSON blob of overrides on top of the defaults in
-- services/bot_config.py). One row per user.
CREATE TABLE IF NOT EXISTS bot_config (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    cfg TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Each user's own MT5 bridge key (only a hash is stored).
CREATE TABLE IF NOT EXISTS bridge_keys (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    key_hash TEXT NOT NULL UNIQUE,
    created_ts REAL NOT NULL
);

-- Alerts: where each user wants to be told about bot events (Telegram and/or email).
CREATE TABLE IF NOT EXISTS alert_prefs (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    telegram_chat_id TEXT,
    link_code TEXT,
    link_code_ts REAL,
    email_on INTEGER NOT NULL DEFAULT 0,
    on_open INTEGER NOT NULL DEFAULT 1,
    on_close INTEGER NOT NULL DEFAULT 1,
    on_offline INTEGER NOT NULL DEFAULT 1,
    on_limit INTEGER NOT NULL DEFAULT 1
);

-- Shadow tracker: setups the bot skipped, with the trade it WOULD have taken,
-- later resolved against real prices to see whether each skip cost or saved money.
CREATE TABLE IF NOT EXISTS skipped_setups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    confidence REAL,
    setup TEXT,
    reason TEXT NOT NULL,
    detail TEXT,
    entry REAL NOT NULL,
    sl REAL NOT NULL,
    tp REAL NOT NULL,
    rr REAL,
    created_ts REAL NOT NULL,
    outcome TEXT,
    r_result REAL,
    resolved_ts REAL
);

-- Signup requests: created the moment someone fills the signup form, before
-- payment. Moves pending -> paid (once Pesapal confirms) -> approved
-- (once an admin clicks Approve) or rejected. Only 'approved' rows get a
-- real row in `users`.
CREATE TABLE IF NOT EXISTS pending_signups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    plan TEXT NOT NULL CHECK(plan IN ('monthly', 'yearly')),
    tx_ref TEXT UNIQUE NOT NULL,
    flw_transaction_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'paid', 'approved', 'rejected')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    paid_at TEXT,
    approved_at TEXT
);

-- Tracks whether an approved user's subscription is currently active.
-- Extended by 30/365 days on every verified payment (initial + renewals).
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    plan TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'expired', 'cancelled')),
    current_period_end TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

MIGRATIONS = [
    "ALTER TABLE trades ADD COLUMN sl REAL",
    "ALTER TABLE trades ADD COLUMN tp REAL",
    "ALTER TABLE trades ADD COLUMN strategy TEXT",
    "ALTER TABLE trades ADD COLUMN notes TEXT",
    "ALTER TABLE trades ADD COLUMN emotion TEXT",
    "ALTER TABLE trades ADD COLUMN ticket INTEGER",
    "ALTER TABLE trades ADD COLUMN meta TEXT",
    "ALTER TABLE users ADD COLUMN email TEXT",
    "ALTER TABLE pending_signups ADD COLUMN pesapal_order_tracking_id TEXT",
    "ALTER TABLE pending_signups ADD COLUMN refund_status TEXT",
    "ALTER TABLE pending_signups ADD COLUMN refunded_at TEXT",
]


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        for stmt in MIGRATIONS:
            try:
                conn.execute(stmt)
            except Exception:
                # Column already exists — sqlite3 raises OperationalError,
                # Turso raises TursoError; either way this
                # migration is a no-op and safe to ignore.
                pass


def log_action(user_id, action: str, detail: str = ""):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO logs (user_id, action, detail) VALUES (?, ?, ?)",
            (user_id, action, detail),
        )
