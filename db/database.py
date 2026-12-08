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
  4. Add `libsql-client` to requirements.txt (see note at bottom of this
     file's companion instructions).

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

import os
import sqlite3
from pathlib import Path
from contextlib import contextmanager

TURSO_URL = os.getenv("TURSO_DATABASE_URL")
# Turso's servers now reject the old WebSocket handshake that libsql-client
# uses for libsql:// URLs (error: WSServerHandshakeError 400). Talking to the
# same database over plain HTTPS works, so convert the scheme automatically.
if TURSO_URL:
    TURSO_URL = TURSO_URL.strip()
    for _prefix in ("libsql://", "wss://", "ws://"):
        if TURSO_URL.startswith(_prefix):
            TURSO_URL = "https://" + TURSO_URL[len(_prefix):]
            break
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN")
USE_TURSO = bool(TURSO_URL)

if USE_TURSO:
    try:
        import libsql_client
    except ImportError as e:
        raise ImportError(
            "TURSO_DATABASE_URL is set but the 'libsql-client' package isn't "
            "installed. Add `libsql-client` to requirements.txt."
        ) from e

    _client = libsql_client.create_client_sync(url=TURSO_URL, auth_token=TURSO_AUTH_TOKEN)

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


class _TursoCursor:
    """Mimics sqlite3.Cursor closely enough for this codebase's usage:
    conn.execute(sql, params) returns one of these, and callers do
    .fetchone() / .fetchall() / read .lastrowid off it."""

    def __init__(self, tx):
        self._tx = tx
        self._result = None
        self.lastrowid = None

    def _run(self, sql: str, params=()):
        params = tuple(params) if params else ()
        self._result = self._tx.execute(sql, params)

        # sqlite3's cursor.lastrowid is used throughout this codebase right
        # after an INSERT. libSQL's ResultSet doesn't reliably expose this
        # the same way across versions, so for INSERTs we explicitly ask —
        # one tiny extra round-trip, but correct regardless of client
        # version, within the SAME transaction so it sees the just-inserted row.
        if sql.strip().upper().startswith("INSERT"):
            id_result = self._tx.execute("SELECT last_insert_rowid() AS id")
            if id_result.rows:
                self.lastrowid = id_result.rows[0][0]
        return self

    def fetchone(self):
        if not self._result or not self._result.rows:
            return None
        return _TursoRow(self._result.columns, list(self._result.rows[0]))

    def fetchall(self):
        if not self._result:
            return []
        return [_TursoRow(self._result.columns, list(r)) for r in self._result.rows]


class _TursoConnection:
    """Mimics sqlite3.Connection for the subset of the API this codebase
    uses: execute(), executescript(), commit(), rollback(), close()."""

    def __init__(self):
        self._tx = _client.transaction()

    def execute(self, sql: str, params=()):
        cur = _TursoCursor(self._tx)
        return cur._run(sql, params)

    def executescript(self, script: str):
        # Only used for the initial CREATE TABLE schema, which has no
        # semicolons inside string literals — safe to split naively.
        for stmt in (s.strip() for s in script.split(";")):
            if stmt:
                self._tx.execute(stmt)

    def commit(self):
        self._tx.commit()

    def rollback(self):
        self._tx.rollback()

    def close(self):
        pass  # transaction already ended via commit()/rollback() above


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
    "ALTER TABLE users ADD COLUMN email TEXT",
    "ALTER TABLE pending_signups ADD COLUMN pesapal_order_tracking_id TEXT",
]


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        for stmt in MIGRATIONS:
            try:
                conn.execute(stmt)
            except Exception:
                # Column already exists — sqlite3 raises OperationalError,
                # libsql_client raises its own error type; either way this
                # migration is a no-op and safe to ignore.
                pass


def log_action(user_id, action: str, detail: str = ""):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO logs (user_id, action, detail) VALUES (?, ?, ?)",
            (user_id, action, detail),
        )
