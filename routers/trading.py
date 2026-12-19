from datetime import datetime

from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from services.security import get_current_user
from services.mt5_connector import connector
from services import risk_manager
from db.database import get_db, log_action
from ws_manager import broadcast
from services import bot_engine, bot_config, shadow

router = APIRouter(tags=["trading"])


def _auth(session_token: str | None = Cookie(default=None)):
    user = get_current_user(session_token)
    if user["role"] not in ("ADMIN", "TRADER"):
        raise HTTPException(403, "TRADER or ADMIN role required")

    # Subscription gate: only enforced if a subscription row actually exists
    # for this user (i.e. they came through the paid signup flow). Accounts
    # created directly by an admin with no subscription row are unaffected —
    # that's the intended escape hatch for admin/test accounts.
    if user["role"] == "TRADER":
        with get_db() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?", (user["id"],)).fetchone()
        if sub:
            period_end = datetime.fromisoformat(sub["current_period_end"])
            if sub["status"] != "active" or period_end < datetime.utcnow():
                raise HTTPException(402, "Your subscription has expired. Please renew to continue trading.")
    return user


class TradeRequest(BaseModel):
    symbol: str
    volume: float = 0.10
    sl: float | None = None
    tp: float | None = None
    strategy: str | None = None


@router.post("/trade/buy")
async def trade_buy(payload: TradeRequest, user=Depends(_auth)):
    return await _execute_trade(payload, "BUY", user)


@router.post("/trade/sell")
async def trade_sell(payload: TradeRequest, user=Depends(_auth)):
    return await _execute_trade(payload, "SELL", user)


async def _execute_trade(payload: TradeRequest, direction: str, user: dict):
    with get_db() as conn:
        settings_row = conn.execute("SELECT max_trades FROM settings WHERE user_id = ?", (user["id"],)).fetchone()
        open_count = conn.execute(
            "SELECT COUNT(*) c FROM trades WHERE user_id = ? AND status = 'OPEN'", (user["id"],)
        ).fetchone()["c"]

    max_trades = settings_row["max_trades"] if settings_row else 5
    allowed, reason = risk_manager.check_trade_allowed(
        open_trades=open_count, max_trades=max_trades, daily_loss_percent=0, max_daily_loss_percent=100,
    )
    if not allowed:
        raise HTTPException(400, reason)

    result = await connector.open_trade(payload.symbol, direction, payload.volume, payload.sl, payload.tp)
    if not result.get("success"):
        raise HTTPException(400, f"Order failed: {result}")

    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (user_id, symbol, type, volume, open_price, sl, tp, status, strategy, ticket) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)",
            (user["id"], payload.symbol, direction, payload.volume, result.get("price"),
             payload.sl, payload.tp, payload.strategy, result.get("ticket")),
        )
    log_action(user["id"], f"TRADE_{direction}", f"{payload.symbol} vol={payload.volume}")
    await broadcast({"event": "trade_opened", "data": result}, user["id"])
    return result


class CloseRequest(BaseModel):
    ticket: int


def _record_close(ticket: int, pos: dict | None):
    """Mark the matching DB trade closed (by ticket, else symbol+direction)."""
    profit = pos.get("profit") if pos else None
    price = pos.get("current_price") if pos else None
    with get_db() as conn:
        row = conn.execute("SELECT id, user_id FROM trades WHERE status = 'OPEN' AND ticket = ?", (ticket,)).fetchone()
        if not row and pos:
            row = conn.execute(
                "SELECT id, user_id FROM trades WHERE status = 'OPEN' AND symbol = ? AND type = ? "
                "ORDER BY id DESC LIMIT 1", (pos["symbol"], pos["type"])).fetchone()
        if row:
            conn.execute(
                "UPDATE trades SET status = 'CLOSED', closed_at = datetime('now'), profit = ?, close_price = ? WHERE id = ?",
                (profit, price, row["id"]),
            )
    return row


async def _close_ticket(ticket: int, user, positions: list[dict]):
    pos = next((p for p in positions if p["ticket"] == ticket), None)
    result = await connector.close_trade(ticket)
    if result.get("success"):
        _record_close(ticket, pos)
        log_action(user["id"], "TRADE_CLOSE", f"ticket={ticket}")
    return result


@router.post("/trade/close")
async def trade_close(payload: CloseRequest, user=Depends(_auth)):
    try:
        positions = await connector.get_positions()
    except Exception:  # noqa: BLE001
        positions = []
    result = await _close_ticket(payload.ticket, user, positions)
    if not result.get("success"):
        raise HTTPException(400, f"Close failed: {result}")
    await broadcast({"event": "trade_closed", "data": result}, user["id"])
    return result


@router.post("/trade/close-all")
async def trade_close_all(user=Depends(_auth)):
    """Close every open position on the connected MT5 account. Admin only,
    because with a single connected account this affects everyone."""
    if user["role"] != "ADMIN":
        raise HTTPException(403, "Only an admin can close all positions")
    positions = await connector.get_positions()
    closed, failed = 0, []
    for p in positions:
        r = await _close_ticket(p["ticket"], user, positions)
        if r.get("success"):
            closed += 1
        else:
            failed.append({"ticket": p["ticket"], "error": r.get("error", "rejected")})
    log_action(user["id"], "TRADE_CLOSE_ALL", f"closed={closed} failed={len(failed)}")
    await broadcast({"event": "trade_closed", "data": {"closed": closed}}, user["id"])
    return {"closed": closed, "failed": failed}


@router.post("/bot/start")
async def bot_start(user=Depends(_auth)):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO bot_status (user_id, running, updated_at) VALUES (?, 1, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET running = 1, updated_at = datetime('now')",
            (user["id"],),
        )
    log_action(user["id"], "BOT_START")
    bot_engine.emit(user["id"], "info", "Bot started — scanning every 45 seconds")
    await broadcast({"event": "bot_status", "data": {"running": True}}, user["id"])
    return {"running": True}


@router.post("/bot/stop")
async def bot_stop(close_trades: bool = True, user=Depends(_auth)):
    """Stop the bot, and (by default) close every trade the bot opened for
    this user. Manual trades are left alone."""
    # Stop first, so nothing new opens while we are closing.
    with get_db() as conn:
        conn.execute(
            "INSERT INTO bot_status (user_id, running, updated_at) VALUES (?, 0, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET running = 0, updated_at = datetime('now')",
            (user["id"],),
        )
    log_action(user["id"], "BOT_STOP")
    bot_engine.emit(user["id"], "info", "Bot stopped" + (" — closing its open trades" if close_trades else ""))
    await broadcast({"event": "bot_status", "data": {"running": False}}, user["id"])

    result = {"closed": 0, "already_closed": 0, "pnl": 0.0, "failed": []}
    if close_trades:
        result = await bot_engine.close_bot_trades(user["id"], "bot stopped")
    return {"running": False, **result}


@router.get("/bot/live")
async def bot_live(user=Depends(_auth)):
    """Everything the dashboard's Live Bot window needs, for THIS user only."""
    return await bot_engine.live_snapshot(user["id"])


@router.get("/bot/shadow")
def bot_shadow(days: int = 14, user=Depends(_auth)):
    """Scoreboard of setups the bot skipped: would each kind of skip have won or lost?"""
    return shadow.summary(user["id"], min(max(days, 1), 60))


@router.get("/bot/status")
def bot_status(user=Depends(_auth)):
    with get_db() as conn:
        row = conn.execute("SELECT running FROM bot_status WHERE user_id = ?", (user["id"],)).fetchone()
    return {"running": bool(row["running"]) if row else False}


# ---------------------------------------------------------------------------
# Bot settings (risk, reward:risk, trailing, limits) — per user, bounded
# ---------------------------------------------------------------------------
@router.get("/bot/config")
def get_bot_config(user=Depends(_auth)):
    return {"config": bot_config.load(user["id"]), "fields": bot_config.describe(), "defaults": bot_config.DEFAULTS}


@router.put("/bot/config")
def put_bot_config(payload: dict, user=Depends(_auth)):
    cfg = bot_config.save(user["id"], payload or {})
    log_action(user["id"], "BOT_CONFIG", "bot settings updated")
    bot_engine.emit(user["id"], "info", "Bot settings updated")
    return {"config": cfg}


@router.post("/bot/config/reset")
def reset_bot_config(user=Depends(_auth)):
    cfg = bot_config.reset(user["id"])
    log_action(user["id"], "BOT_CONFIG", "bot settings reset to defaults")
    return {"config": cfg}


# ---------------------------------------------------------------------------
# Adjust SL / TP of one of the user's own open trades
# ---------------------------------------------------------------------------
class ModifyRequest(BaseModel):
    trade_id: int
    sl: float | None = None
    tp: float | None = None


@router.post("/trade/modify")
async def modify_trade(payload: ModifyRequest, user=Depends(_auth)):
    if payload.sl is None and payload.tp is None:
        raise HTTPException(400, "Give a new stop-loss and/or take-profit")
    with get_db() as conn:
        t = conn.execute("SELECT * FROM trades WHERE id = ? AND user_id = ? AND status = 'OPEN'",
                         (payload.trade_id, user["id"])).fetchone()
    if not t:
        raise HTTPException(404, "Open trade not found")
    positions = await connector.get_positions() if connector.mode != "mock" else []
    pos = bot_engine._match_position(t, positions) if positions else None
    if connector.mode != "mock" and pos is None:
        raise HTTPException(409, "That trade is no longer open at the broker")
    price = (pos or {}).get("current_price") or t["open_price"]
    buy = t["type"] == "BUY"
    if payload.sl is not None and ((buy and payload.sl >= price) or (not buy and payload.sl <= price)):
        raise HTTPException(400, f"For a {t['type']}, the stop-loss must be {'below' if buy else 'above'} the current price ({price})")
    if payload.tp is not None and ((buy and payload.tp <= price) or (not buy and payload.tp >= price)):
        raise HTTPException(400, f"For a {t['type']}, the take-profit must be {'above' if buy else 'below'} the current price ({price})")
    res = await connector.modify_trade((pos or {}).get("ticket") or t["ticket"], sl=payload.sl, tp=payload.tp)
    if not res.get("success"):
        raise HTTPException(502, res.get("error", "MT5 rejected the change"))
    with get_db() as conn:
        if payload.sl is not None:
            conn.execute("UPDATE trades SET sl = ? WHERE id = ?", (payload.sl, t["id"]))
        if payload.tp is not None:
            conn.execute("UPDATE trades SET tp = ? WHERE id = ?", (payload.tp, t["id"]))
    log_action(user["id"], "TRADE_MODIFY", f"{t['symbol']} sl={payload.sl} tp={payload.tp}")
    bot_engine.emit(user["id"], "trade", f"You adjusted {t['symbol']}: SL {payload.sl if payload.sl is not None else '—'} · TP {payload.tp if payload.tp is not None else '—'}")
    return {"ok": True, "sl": payload.sl, "tp": payload.tp}
