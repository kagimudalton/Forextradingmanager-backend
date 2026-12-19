"""
Lightweight WebSocket broadcast manager for real-time dashboard events.

Events about one user's trades or bot go ONLY to that user's connections.
Market-wide events (prices) can go to everyone. A connection whose session
cookie could not be read gets market-wide events only.
"""
import json
from fastapi import WebSocket

active_connections: list[WebSocket] = []
_owner: dict[int, int | None] = {}     # id(websocket) -> user id


async def connect(ws: WebSocket, user_id: int | None = None):
    await ws.accept()
    active_connections.append(ws)
    _owner[id(ws)] = user_id


def disconnect(ws: WebSocket):
    if ws in active_connections:
        active_connections.remove(ws)
    _owner.pop(id(ws), None)


async def broadcast(message: dict, user_id: int | None = None):
    """user_id=None -> market-wide (everyone). Otherwise only that user's connections."""
    payload = json.dumps(message)
    dead = []
    for conn in list(active_connections):
        if user_id is not None and _owner.get(id(conn)) != user_id:
            continue
        try:
            await conn.send_text(payload)
        except Exception:
            dead.append(conn)
    for d in dead:
        disconnect(d)
