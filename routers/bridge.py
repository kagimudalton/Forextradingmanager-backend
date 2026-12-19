"""
routers/bridge.py — the MT5 connection of each user.

Two kinds of endpoints:

1. Used ONLY by the QUANTIS Bridge program running next to a user's MT5
   terminal (/hello, /poll, /result). They are protected by that user's own
   bridge key (X-Bridge-Key). The key tells the backend WHICH user the bridge
   belongs to, so each customer's bridge talks only to their own account.
   The legacy shared secret (BRIDGE_SECRET) still works and belongs to the
   owner (first admin, or BRIDGE_OWNER_USER).

2. Used by the logged-in user in the browser: create a pairing code, see the
   connection status, disconnect.

Per-user keys are random, shown once (when the bridge redeems its pairing code)
and only their SHA-256 hash is stored.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time

from fastapi import APIRouter, Cookie, Header, HTTPException
from pydantic import BaseModel

from db.database import get_db
from services.bridge_hub import hubs
from services.security import get_current_user

router = APIRouter(prefix="/bridge", tags=["bridge"])

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I confusion
_PAIR_TTL = 600
_codes: dict[str, tuple[float, int]] = {}         # code -> (expires_at, user_id)
_fails: list[float] = []                          # timestamps of failed redeems
_key_cache: dict[str, tuple[float, int]] = {}     # key hash -> (cached_at, user_id)
_owner_cache: dict = {"at": 0.0, "id": None}


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _owner_id() -> int | None:
    """The user the legacy shared BRIDGE_SECRET belongs to."""
    if time.time() - _owner_cache["at"] < 60 and _owner_cache["id"] is not None:
        return _owner_cache["id"]
    env = os.getenv("BRIDGE_OWNER_USER")
    with get_db() as conn:
        row = None
        if env and env.isdigit():
            row = conn.execute("SELECT id FROM users WHERE id = ?", (int(env),)).fetchone()
        if row is None:
            row = conn.execute("SELECT id FROM users WHERE role = 'ADMIN' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
    _owner_cache.update(at=time.time(), id=row["id"] if row else None)
    return _owner_cache["id"]


def _key_user(x_bridge_key: str | None) -> int:
    """Which user does this bridge key belong to? (401 if it is not valid)"""
    if not x_bridge_key:
        raise HTTPException(401, "Invalid bridge key")
    secret = os.getenv("BRIDGE_SECRET")
    if secret and hmac.compare_digest(x_bridge_key, secret):
        uid = _owner_id()
        if uid is None:
            raise HTTPException(503, "No admin account exists to own the shared bridge key")
        return uid
    h = _hash(x_bridge_key)
    hit = _key_cache.get(h)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    with get_db() as conn:
        row = conn.execute(
            "SELECT k.user_id FROM bridge_keys k JOIN users u ON u.id = k.user_id WHERE k.key_hash = ? AND u.is_active = 1", (h,)).fetchone()
    if not row:
        _key_cache.pop(h, None)
        raise HTTPException(401, "Invalid bridge key")
    _key_cache[h] = (time.time(), row["user_id"])
    return row["user_id"]


def _enabled() -> bool:
    return bool(os.getenv("BRIDGE_SECRET") or os.getenv("BRIDGE_ENABLED"))


class Hello(BaseModel):
    server: str | None = None
    login: int | None = None
    account_type: str | None = None   # demo | real | contest
    trading_enabled: bool = True
    version: str | None = None


class Result(BaseModel):
    id: str
    ok: bool
    data: object | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Bridge program endpoints
# ---------------------------------------------------------------------------
@router.post("/hello")
async def hello(payload: Hello, x_bridge_key: str | None = Header(default=None)):
    uid = _key_user(x_bridge_key)
    hubs.get(uid).set_info(payload.model_dump())
    return {"ok": True}


@router.get("/poll")
async def poll(wait: float = 20.0, x_bridge_key: str | None = Header(default=None)):
    uid = _key_user(x_bridge_key)
    wait = max(1.0, min(wait, 25.0))
    return {"commands": await hubs.get(uid).poll(wait)}


@router.post("/result")
async def result(payload: Result, x_bridge_key: str | None = Header(default=None)):
    uid = _key_user(x_bridge_key)
    return {"accepted": hubs.get(uid).submit(payload.id, payload.ok, payload.data, payload.error)}


# ---------------------------------------------------------------------------
# Pairing: a logged-in user (or an admin, for a customer) generates a short
# one-time code; the bridge setup script trades it for that user's own bridge
# key, so nobody copies long secrets around. Codes live in memory for 10
# minutes and work once. Redeeming is rate-limited so a code can't be guessed.
# ---------------------------------------------------------------------------
def _clean_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch in _ALPHABET)


class PairRequest(BaseModel):
    user_id: int | None = None      # admins only: pair on behalf of a customer


@router.post("/pair")
async def create_pairing_code(payload: PairRequest | None = None, session_token: str | None = Cookie(default=None)):
    user = get_current_user(session_token)
    if not _enabled():
        raise HTTPException(503, "MT5 connections are not enabled on this server yet (set BRIDGE_SECRET on Render)")
    target = user["id"]
    if payload and payload.user_id and payload.user_id != user["id"]:
        if user["role"] != "ADMIN":
            raise HTTPException(403, "Only an admin can pair another user")
        target = payload.user_id
    now = time.time()
    for c in [c for c, (exp, _) in _codes.items() if exp < now]:
        _codes.pop(c, None)
    for c in [c for c, (_, uid) in _codes.items() if uid == target]:
        _codes.pop(c, None)                      # one live code per user
    code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    _codes[code] = (now + _PAIR_TTL, target)
    return {"code": f"{code[:4]}-{code[4:]}", "expires_in": _PAIR_TTL}


class Redeem(BaseModel):
    code: str


@router.post("/redeem")
async def redeem_pairing_code(payload: Redeem):
    if not _enabled():
        raise HTTPException(503, "Bridge is not enabled on this server")
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < 600]
    if len(_fails) >= 10:
        raise HTTPException(429, "Too many wrong codes. Wait a few minutes and generate a fresh code.")
    code = _clean_code(payload.code)
    entry = _codes.pop(code, None) if code else None
    if entry is None or entry[0] < now:
        _fails.append(now)
        raise HTTPException(400, "That pairing code is wrong or has expired. Generate a new one in the app.")
    uid = entry[1]
    key = "qb_" + secrets.token_urlsafe(32)
    with get_db() as conn:
        conn.execute("DELETE FROM bridge_keys WHERE user_id = ?", (uid,))     # replaces (and so revokes) any older key
        conn.execute("INSERT INTO bridge_keys (user_id, key_hash, created_ts) VALUES (?, ?, ?)", (uid, _hash(key), now))
    _key_cache.clear()
    return {"key": key}


# ---------------------------------------------------------------------------
# For the logged-in user
# ---------------------------------------------------------------------------
def _status_for(uid: int) -> dict:
    with get_db() as conn:
        k = conn.execute("SELECT created_ts FROM bridge_keys WHERE user_id = ?", (uid,)).fetchone()
    owner = os.getenv("BRIDGE_SECRET") and _owner_id() == uid
    online = hubs.is_online(uid)
    info = hubs.info(uid) if online else {}
    seen = hubs.last_seen(uid)
    return {
        "enabled": _enabled(),
        "paired": bool(k) or bool(owner),
        "online": online,
        "server": info.get("server"), "login": info.get("login"),
        "account_type": info.get("account_type"), "version": info.get("version"),
        "last_seen_s": int(time.time() - seen) if seen else None,
    }


@router.get("/status")
async def status(session_token: str | None = Cookie(default=None)):
    user = get_current_user(session_token)
    return _status_for(user["id"])


@router.post("/disconnect")
async def disconnect(session_token: str | None = Cookie(default=None)):
    """Revoke this user's bridge key. The bridge stops being accepted right away."""
    user = get_current_user(session_token)
    with get_db() as conn:
        conn.execute("DELETE FROM bridge_keys WHERE user_id = ?", (user["id"],))
    _key_cache.clear()
    return _status_for(user["id"])


@router.get("/overview")
async def overview(session_token: str | None = Cookie(default=None)):
    """Admin: every user's connection and bot state at a glance."""
    user = get_current_user(session_token)
    if user["role"] != "ADMIN":
        raise HTTPException(403, "Admin role required")
    with get_db() as conn:
        users = [dict(r) for r in conn.execute(
            "SELECT u.id, u.username, u.role, u.is_active, COALESCE(b.running, 0) AS bot_running "
            "FROM users u LEFT JOIN bot_status b ON b.user_id = u.id ORDER BY u.id").fetchall()]
        keyed = {r["user_id"] for r in conn.execute("SELECT user_id FROM bridge_keys").fetchall()}
    owner = _owner_id() if os.getenv("BRIDGE_SECRET") else None
    out = []
    for u in users:
        st = _status_for(u["id"])
        out.append({"id": u["id"], "username": u["username"], "role": u["role"], "active": bool(u["is_active"]),
                    "bot_running": bool(u["bot_running"]), "paired": u["id"] in keyed or u["id"] == owner,
                    "online": st["online"], "server": st["server"], "login": st["login"], "account_type": st["account_type"],
                    "last_seen_s": st["last_seen_s"]})
    return {"users": out}
