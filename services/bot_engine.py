"""
bot_engine.py — the automation behind "Start Auto Mode"/"Stop Bot".
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime

from db.database import get_db, log_action
from services import market_analyzer as ma
from services import risk_manager
from services.mt5_connector import connector
import ws_manager

CONFIDENCE_THRESHOLD = 75
CHECK_INTERVAL_SECONDS = 45
# Hard ceiling on the bot's lot size per order, whatever the risk maths says.
BOT_MAX_LOT = float(os.getenv("BOT_MAX_LOT", "0.10"))
# Bot trades are closed after this many hours if neither SL nor TP was hit.
BOT_MAX_HOURS = float(os.getenv("BOT_MAX_HOURS", "8"))
BOT_STRATEGY = "Auto Mode (AI signal)"


async def bot_loop():
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        try:
            await _run_cycle()
        except Exception as e:  # noqa: BLE001
            print(f"[bot_engine] cycle error: {e}")


def in_weekend_window(now: datetime | None = None) -> bool:
    """Friday 19:00 UTC through Sunday 22:00 UTC — markets close/thin out and
    gaps are common, so the bot neither opens nor holds trades then."""
    now = now or datetime.utcnow()
    wd, h = now.weekday(), now.hour
    return (wd == 4 and h >= 19) or wd == 5 or (wd == 6 and h < 22)


def _match_position(trade, positions):
    """Find the broker position for a DB trade: by ticket when we stored one,
    otherwise by symbol + direction + volume (older rows)."""
    if trade["ticket"]:
        return next((p for p in positions if p["ticket"] == trade["ticket"]), None)
    return next((p for p in positions if p["symbol"] == trade["symbol"]
                 and p["type"] == trade["type"] and abs(p["volume"] - trade["volume"]) < 1e-9), None)


async def _manage_open_trades():
    """Housekeeping every cycle:
      1. Mark DB trades CLOSED when the broker already closed them (SL/TP hit
         or closed by hand in MT5), so they don't block new entries forever.
      2. Close bot trades that outlived BOT_MAX_HOURS or reached the weekend.
    Skipped in mock mode and whenever live data can't be trusted."""
    if connector.mode == "mock" or not connector.data_available():
        return
    try:
        positions = await connector.get_positions_strict()
    except Exception as e:  # noqa: BLE001
        print(f"[bot_engine] housekeeping skipped: {e}")
        return

    with get_db() as conn:
        open_trades = conn.execute("SELECT * FROM trades WHERE status = 'OPEN'").fetchall()

    weekend = in_weekend_window()
    now = datetime.utcnow()
    for t in open_trades:
        pos = _match_position(t, positions)
        if pos is None:
            with get_db() as conn:
                conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = datetime('now') WHERE id = ?", (t["id"],))
            log_action(t["user_id"], "TRADE_SYNC_CLOSED", f"{t['symbol']} no longer open at broker")
            continue

        if t["strategy"] != BOT_STRATEGY:
            continue
        try:
            age_h = (now - datetime.strptime(t["opened_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
        except (ValueError, TypeError):
            age_h = 0
        reason = None
        if age_h >= BOT_MAX_HOURS:
            reason = f"held {age_h:.1f}h (limit {BOT_MAX_HOURS:g}h)"
        elif weekend:
            reason = "weekend close"
        if not reason:
            continue
        res = await connector.close_trade(pos["ticket"])
        if res.get("success"):
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET status = 'CLOSED', closed_at = datetime('now'), profit = ?, close_price = ? WHERE id = ?",
                    (pos.get("profit"), pos.get("current_price"), t["id"]),
                )
            log_action(t["user_id"], "BOT_AUTO_CLOSE", f"{t['symbol']} {reason} profit={pos.get('profit')}")
            await ws_manager.broadcast({"event": "trade_closed", "data": {"ticket": pos["ticket"], "reason": reason}})
        else:
            log_action(t["user_id"], "BOT_CLOSE_FAILED", f"{t['symbol']}: {res.get('error', 'rejected')}")


async def _run_cycle():
    await _manage_open_trades()

    with get_db() as conn:
        active_users = conn.execute("SELECT user_id FROM bot_status WHERE running = 1").fetchall()
    if not active_users:
        return
    if in_weekend_window():
        return  # no new bot entries over the weekend

    signals = await ma.analyze_watchlist()
    if not signals:
        return
    best = signals[0]
    if best["confidence"] < CONFIDENCE_THRESHOLD or best["direction"] == "HOLD":
        return

    for row in active_users:
        await _maybe_trade_for_user(row["user_id"], best)


async def _maybe_trade_for_user(user_id: int, signal: dict):
    with get_db() as conn:
        settings_row = conn.execute(
            "SELECT risk_percent, max_trades FROM settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        open_count = conn.execute(
            "SELECT COUNT(*) c FROM trades WHERE user_id = ? AND status = 'OPEN'", (user_id,)
        ).fetchone()["c"]

    if not settings_row:
        return

    allowed, _ = risk_manager.check_trade_allowed(
        open_trades=open_count, max_trades=settings_row["max_trades"], daily_loss_percent=0, max_daily_loss_percent=100,
    )
    if not allowed:
        return

    # Never stack a second position on a symbol this user already holds
    # (otherwise the same top signal re-opens every cycle).
    with get_db() as conn:
        dup = conn.execute(
            "SELECT 1 FROM trades WHERE user_id = ? AND status = 'OPEN' AND symbol = ?",
            (user_id, signal["symbol"]),
        ).fetchone()
    if dup:
        return

    # Every bot order carries a stop-loss and take-profit based on recent
    # volatility (ATR): SL = 1.5 x ATR away, TP = 2x that distance.
    candles = await connector.get_rates(signal["symbol"], timeframe="M15", count=100)
    atr_value = ma.atr(candles) if candles else 0
    entry = signal.get("price") or (candles[-1]["close"] if candles else None)
    if not atr_value or not entry:
        log_action(user_id, "BOT_SKIPPED", f"{signal['symbol']}: no volatility data to set a stop-loss")
        return
    sl = risk_manager.calculate_stop_loss(entry, signal["direction"], atr_value)
    tp = risk_manager.calculate_take_profit(entry, signal["direction"], atr_value)

    account = await connector.get_account()
    if not account.get("balance"):
        return  # no account data (e.g. MT5 bridge offline) — don't trade blind

    # Size the order from the REAL stop distance and the broker's contract
    # specs so that hitting the stop loses about risk_percent of the balance.
    specs = await connector.get_symbol_specs(signal["symbol"])
    sized = risk_manager.position_size_from_stop(
        account["balance"], settings_row["risk_percent"], entry, sl, specs) if specs else None
    if sized:
        lots, actual_risk = sized
        intended = account["balance"] * settings_row["risk_percent"] / 100
        if actual_risk > intended * 2:
            log_action(user_id, "BOT_SKIPPED",
                       f"{signal['symbol']}: smallest lot would risk {actual_risk:.2f}, above 2x the {intended:.2f} limit")
            return
    else:
        # Specs unavailable (e.g. mock mode) — old rough estimate.
        lots = risk_manager.position_size(
            balance=account["balance"], risk_percent=settings_row["risk_percent"], stop_loss_pips=20, pip_value=10.0,
        )
    lots = round(min(lots, BOT_MAX_LOT), 2)
    result = await connector.open_trade(signal["symbol"], signal["direction"], lots, sl=sl, tp=tp)
    if not result.get("success"):
        log_action(user_id, "BOT_ORDER_FAILED", f"{signal['symbol']}: {result.get('error', 'rejected')}")
        return

    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (user_id, symbol, type, volume, open_price, sl, tp, status, strategy, ticket) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)",
            (user_id, signal["symbol"], signal["direction"], lots, result.get("price"), sl, tp,
             BOT_STRATEGY, result.get("ticket")),
        )
    log_action(user_id, "BOT_AUTO_TRADE", f"{signal['symbol']} {signal['direction']} vol={lots} sl={sl} tp={tp} confidence={signal['confidence']}%")
    await ws_manager.broadcast({"event": "bot_trade", "data": {**result, "confidence": signal["confidence"], "user_id": user_id}})
