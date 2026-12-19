"""
services/bridge_hub.py

In-memory message hub between the backend (on Render) and the QUANTIS
Bridge program running on a Windows machine next to the MT5 terminal.

The bridge only ever makes OUTGOING requests to this backend (no open ports
on the trader's PC):

  1. Bridge long-polls  GET  /api/bridge/poll   -> receives pending commands
  2. Bridge runs them against MT5 and POSTs      /api/bridge/result

The rest of the backend calls `hub.call("open", {...})` and simply awaits the
answer, exactly like it awaits MetaApi today.

Safety rules baked in:
  * Commands expire quickly (COMMAND_TTL). A stale order is NEVER executed
    late: if the backend gave up waiting, the command is dropped.
  * Orders are never retried automatically.
  * If the bridge is offline, calls fail fast instead of hanging.
"""
from __future__ import annotations

import asyncio
import time
import uuid

ONLINE_WINDOW = 45      # seconds without a poll before the bridge counts as offline
COMMAND_TTL = 25        # seconds a command may wait before being discarded
CALL_TIMEOUT = 20       # seconds the backend waits for an answer


class BridgeOffline(Exception):
    pass


class BridgeError(Exception):
    pass


class BridgeHub:
    def __init__(self):
        self._pending: list[dict] = []
        self._waiters: dict[str, asyncio.Future] = {}
        self._event: asyncio.Event | None = None
        self.last_seen: float = 0.0
        self.info: dict = {}

    def _ev(self) -> asyncio.Event:
        # Created lazily so it binds to the running event loop.
        if self._event is None:
            self._event = asyncio.Event()
        return self._event

    # ----- status ---------------------------------------------------------
    def is_online(self) -> bool:
        return (time.time() - self.last_seen) < ONLINE_WINDOW

    def set_info(self, info: dict):
        self.info = dict(info or {})
        self.last_seen = time.time()

    # ----- backend side ---------------------------------------------------
    async def call(self, op: str, args: dict | None = None, timeout: float = CALL_TIMEOUT):
        if not self.is_online():
            raise BridgeOffline("MT5 bridge is offline")
        cmd_id = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self._waiters[cmd_id] = fut
        self._pending.append({
            "id": cmd_id, "op": op, "args": args or {},
            "expires_at": time.time() + COMMAND_TTL,
        })
        self._ev().set()
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            # Drop it if the bridge hasn't picked it up yet, so it can't run late.
            self._pending = [c for c in self._pending if c["id"] != cmd_id]
            raise BridgeError(f"Bridge did not answer '{op}' in time")
        finally:
            self._waiters.pop(cmd_id, None)

    # ----- bridge side ----------------------------------------------------
    async def poll(self, wait: float = 20.0) -> list[dict]:
        self.last_seen = time.time()
        self._drop_expired()
        if not self._pending:
            ev = self._ev()
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), wait)
            except asyncio.TimeoutError:
                pass
        self.last_seen = time.time()
        self._drop_expired()
        cmds, self._pending = self._pending, []
        return [{"id": c["id"], "op": c["op"], "args": c["args"],
                 "ttl": max(1, int(c["expires_at"] - time.time()))} for c in cmds]

    def submit(self, cmd_id: str, ok: bool, data=None, error: str | None = None) -> bool:
        self.last_seen = time.time()
        fut = self._waiters.get(cmd_id)
        if fut is None or fut.done():
            return False
        if ok:
            fut.set_result(data)
        else:
            fut.set_exception(BridgeError(error or "Bridge reported an error"))
        return True

    def _drop_expired(self):
        now = time.time()
        self._pending = [c for c in self._pending if c["expires_at"] > now]


class HubRegistry:
    """One BridgeHub per user: each customer's MT5 bridge talks only to their own hub."""

    def __init__(self):
        self._hubs: dict[int, BridgeHub] = {}

    def get(self, user_id: int) -> BridgeHub:
        h = self._hubs.get(user_id)
        if h is None:
            h = self._hubs[user_id] = BridgeHub()
        return h

    def is_online(self, user_id: int | None) -> bool:
        if user_id is None:
            return self.any_online()
        h = self._hubs.get(user_id)
        return bool(h and h.is_online())

    def any_online(self) -> bool:
        return any(h.is_online() for h in self._hubs.values())

    def online_users(self) -> list[int]:
        return [u for u, h in self._hubs.items() if h.is_online()]

    def pick(self, prefer: int | None = None) -> BridgeHub | None:
        """A hub for MARKET DATA: the user's own if online, otherwise any online one."""
        if prefer is not None and self.is_online(prefer):
            return self._hubs[prefer]
        for h in self._hubs.values():
            if h.is_online():
                return h
        return None

    def info(self, user_id: int | None) -> dict:
        h = self._hubs.get(user_id) if user_id is not None else None
        return dict(h.info) if h else {}

    def last_seen(self, user_id: int) -> float:
        h = self._hubs.get(user_id)
        return h.last_seen if h else 0.0


hubs = HubRegistry()

