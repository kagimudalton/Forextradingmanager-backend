"""
routers/bridge.py — endpoints used ONLY by the QUANTIS Bridge program that
runs next to the MT5 terminal. Protected by a shared secret (BRIDGE_SECRET),
sent in the X-Bridge-Key header. Browsers/users never call these.
"""
from __future__ import annotations

import hmac
import os
import secrets
import time

from fastapi import APIRouter, Cookie, Header, HTTPException
from pydantic import BaseModel

from services.bridge_hub import hub
from services.security import get_current_user

router = APIRouter(prefix="/bridge", tags=["bridge"])


def _check_key(x_bridge_key: str | None):
    secret = os.getenv("BRIDGE_SECRET")
    if not secret:
        raise HTTPException(503, "Bridge is not enabled on this server")
    if not x_bridge_key or not hmac.compare_digest(x_bridge_key, secret):
        raise HTTPException(401, "Invalid bridge key")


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


@router.post("/hello")
async def hello(payload: Hello, x_bridge_key: str | None = Header(default=None)):
    _check_key(x_bridge_key)
    hub.set_info(payload.model_dump())
    return {"ok": True}


@router.get("/poll")
async def poll(wait: float = 20.0, x_bridge_key: str | None = Header(default=None)):
    _check_key(x_bridge_key)
    wait = max(1.0, min(wait, 25.0))
    return {"commands": await hub.poll(wait)}


@router.post("/result")
async def result(payload: Result, x_bridge_key: str | None = Header(default=None)):
    _check_key(x_bridge_key)
    return {"accepted": hub.submit(payload.id, payload.ok, payload.data, payload.error)}


# ---------------------------------------------------------------------------
# Pairing: an admin generates a short one-time code in the Admin Panel; the
# bridge setup script trades it for the bridge key, so nobody has to copy the
# long secret between the PC and Render. Codes live in memory for 10 minutes
# and work once. Redeeming is rate-limited so a code can't be guessed.
# ---------------------------------------------------------------------------
_PAIR_TTL = 600
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I confusion
_codes: dict[str, float] = {}                     # code -> expires_at
_fails: list[float] = []                          # timestamps of failed redeems


def _clean_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch in _ALPHABET)


@router.post("/pair")
async def create_pairing_code(session_token: str | None = Cookie(default=None)):
    user = get_current_user(session_token)
    if user["role"] != "ADMIN":
        raise HTTPException(403, "Admin role required")
    if not os.getenv("BRIDGE_SECRET"):
        raise HTTPException(503, "Set BRIDGE_SECRET on Render first (any long random text), then try again")
    now = time.time()
    for c in [c for c, exp in _codes.items() if exp < now]:
        _codes.pop(c, None)
    code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    _codes[code] = now + _PAIR_TTL
    return {"code": f"{code[:4]}-{code[4:]}", "expires_in": _PAIR_TTL}


class Redeem(BaseModel):
    code: str


@router.post("/redeem")
async def redeem_pairing_code(payload: Redeem):
    secret = os.getenv("BRIDGE_SECRET")
    if not secret:
        raise HTTPException(503, "Bridge is not enabled on this server")
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < 600]
    if len(_fails) >= 10:
        raise HTTPException(429, "Too many wrong codes. Wait a few minutes and generate a fresh code.")
    code = _clean_code(payload.code)
    exp = _codes.pop(code, None) if code else None
    if exp is None or exp < now:
        _fails.append(now)
        raise HTTPException(400, "That pairing code is wrong or has expired. Generate a new one in the Admin Panel.")
    return {"key": secret}
