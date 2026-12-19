"""Which user is this code acting for?

Each customer has their own MT5 connection. Anything that touches an
ACCOUNT (balance, positions, orders, history) must know whose account it is.
Rather than threading a user id through every function, the API middleware
sets it for each request and the bot sets it while it works for one user.

If no user is set, account operations FAIL (they never fall back to someone
else's account). Market-data reads (candles) don't need a user.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar

_current: ContextVar[int | None] = ContextVar("quantis_user", default=None)


def get() -> int | None:
    return _current.get()


@contextlib.contextmanager
def as_user(user_id: int | None):
    tok = _current.set(user_id)
    try:
        yield
    finally:
        _current.reset(tok)


def set_for_request(user_id: int | None):
    return _current.set(user_id)


def reset(token) -> None:
    _current.reset(token)
