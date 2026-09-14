"""
SQLite database setup and schema for the QUANTIS trading platform.
"""
import sqlite3
from pathlib import Path
from contextlib import contextmanager

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "dashboard.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def get_connection() -> sqlite3.Connection:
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
    # Payment provider switched from Flutterwave to Pesapal — flw_transaction_id
    # is left in place (unused, harmless) rather than dropped, since SQLite
    # column drops are riskier than an unused nullable column sitting idle.
    "ALTER TABLE pending_signups ADD COLUMN pesapal_order_tracking_id TEXT",
]


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        for stmt in MIGRATIONS:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass


def log_action(user_id, action: str, detail: str = ""):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO logs (user_id, action, detail) VALUES (?, ?, ?)",
            (user_id, action, detail),
        )
