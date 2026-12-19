"""Alerts: tell the user when the bot opens/closes a trade, hits a limit, or
loses its MT5 bridge.

Channels
  * Telegram (free). Set TELEGRAM_BOT_TOKEN on Render (create the bot with
    @BotFather in Telegram). Each user links their own chat from the app.
  * Email, through the existing Brevo/SMTP setup in services/notify.py.

Everything is best-effort and runs in a background thread: an alert that fails
to send must never slow down or break the bot.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request

from db.database import get_db

KINDS = {"open": "on_open", "close": "on_close", "offline": "on_offline", "limit": "on_limit"}
CODE_TTL = 15 * 60
_state = {"offset": 0, "username": None}
_LAST: dict[tuple, float] = {}


def telegram_on() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN"))


def _tg(method: str, params: dict | None = None, timeout: int = 12) -> dict:
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data, method="POST"), timeout=timeout) as r:
        return json.loads(r.read().decode())


def bot_username() -> str | None:
    if not telegram_on():
        return None
    if not _state["username"]:
        try:
            _state["username"] = (_tg("getMe").get("result") or {}).get("username")
        except Exception as e:  # noqa: BLE001
            print(f"[alerts] getMe failed: {e}")
    return _state["username"]


def _row(user_id: int) -> dict:
    with get_db() as conn:
        r = conn.execute("SELECT * FROM alert_prefs WHERE user_id = ?", (user_id,)).fetchone()
        if not r:
            conn.execute("INSERT INTO alert_prefs (user_id) VALUES (?)", (user_id,))
            r = conn.execute("SELECT * FROM alert_prefs WHERE user_id = ?", (user_id,)).fetchone()
    return dict(r)


def get_prefs(user_id: int) -> dict:
    r = _row(user_id)
    return {
        "telegram_available": telegram_on(),
        "telegram_linked": bool(r["telegram_chat_id"]),
        "email_available": _email_ok(),
        "email_on": bool(r["email_on"]),
        "on_open": bool(r["on_open"]), "on_close": bool(r["on_close"]),
        "on_offline": bool(r["on_offline"]), "on_limit": bool(r["on_limit"]),
    }


def _email_ok() -> bool:
    try:
        from services import notify
        return notify.enabled()
    except Exception:  # noqa: BLE001
        return False


def set_prefs(user_id: int, data: dict) -> dict:
    _row(user_id)
    cols = {k: 1 if data[k] else 0 for k in ("email_on", "on_open", "on_close", "on_offline", "on_limit") if k in data}
    if cols:
        sets = ", ".join(f"{k} = ?" for k in cols)
        with get_db() as conn:
            conn.execute(f"UPDATE alert_prefs SET {sets} WHERE user_id = ?", (*cols.values(), user_id))
    return get_prefs(user_id)


def start_link(user_id: int) -> dict:
    if not telegram_on():
        raise ValueError("Telegram isn't set up on the server yet (TELEGRAM_BOT_TOKEN is missing).")
    _row(user_id)
    code = "Q" + secrets.token_hex(3).upper()
    with get_db() as conn:
        conn.execute("UPDATE alert_prefs SET link_code = ?, link_code_ts = ? WHERE user_id = ?", (code, time.time(), user_id))
    user = bot_username()
    return {"code": code, "bot": user, "link": f"https://t.me/{user}?start={code}" if user else None}


def check_link(user_id: int) -> dict:
    """Look at the bot's recent messages for a /start CODE and link whoever sent it."""
    if not telegram_on():
        raise ValueError("Telegram isn't set up on the server yet.")
    try:
        res = _tg("getUpdates", {"offset": _state["offset"], "timeout": 0})
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Could not reach Telegram: {e}") from e
    now = time.time()
    with get_db() as conn:
        pending = {r["link_code"]: r["user_id"] for r in conn.execute(
            "SELECT user_id, link_code FROM alert_prefs WHERE link_code IS NOT NULL AND link_code_ts > ?", (now - CODE_TTL,)).fetchall()}
    for upd in res.get("result", []):
        _state["offset"] = max(_state["offset"], upd["update_id"] + 1)
        msg = upd.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat = (msg.get("chat") or {}).get("id")
        code = text.split()[-1].upper() if text else ""
        if chat and code in pending:
            uid = pending[code]
            with get_db() as conn:
                conn.execute("UPDATE alert_prefs SET telegram_chat_id = ?, link_code = NULL, link_code_ts = NULL WHERE user_id = ?", (str(chat), uid))
            try:
                _tg("sendMessage", {"chat_id": chat, "text": "✅ QUANTIS alerts connected. You'll get bot trade and safety alerts here."})
            except Exception:  # noqa: BLE001
                pass
    return {"linked": get_prefs(user_id)["telegram_linked"]}


def unlink(user_id: int) -> dict:
    _row(user_id)
    with get_db() as conn:
        conn.execute("UPDATE alert_prefs SET telegram_chat_id = NULL, link_code = NULL, link_code_ts = NULL WHERE user_id = ?", (user_id,))
    return get_prefs(user_id)


def _deliver(user_id: int, title: str, text: str, row: dict) -> None:
    body = f"{title}\n{text}".strip()
    if row.get("telegram_chat_id") and telegram_on():
        try:
            _tg("sendMessage", {"chat_id": row["telegram_chat_id"], "text": body})
        except Exception as e:  # noqa: BLE001
            print(f"[alerts] telegram send failed: {e}")
    if row.get("email_on") and _email_ok():
        try:
            from services import notify
            with get_db() as conn:
                u = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
            if u and u["email"]:
                notify.send_email(u["email"], f"QUANTIS · {title}", text)
        except Exception as e:  # noqa: BLE001
            print(f"[alerts] email failed: {e}")


def send(user_id: int, kind: str, title: str, text: str = "", key: str | None = None, min_gap: float = 0, force: bool = False) -> bool:
    """Queue an alert if the user wants this kind. Returns True if it was queued."""
    try:
        if key:
            now = time.time()
            if now - _LAST.get((user_id, key), 0) < min_gap:
                return False
            _LAST[(user_id, key)] = now
        row = _row(user_id)
        if not force and not row.get(KINDS.get(kind, "")):
            return False
        if not (row.get("telegram_chat_id") or row.get("email_on")):
            return False
        threading.Thread(target=_deliver, args=(user_id, title, text, row), daemon=True).start()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[alerts] send failed: {e}")
        return False
