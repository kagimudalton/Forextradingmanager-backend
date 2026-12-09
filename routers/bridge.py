"""
routers/bridge.py — endpoints used ONLY by the QUANTIS Bridge program that
runs next to the MT5 terminal. Protected by a shared secret (BRIDGE_SECRET),
sent in the X-Bridge-Key header. Browsers/users never call these.
"""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from services.bridge_hub import hub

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
