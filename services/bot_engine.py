"""
bot_engine.py — the automation behind "Start Auto Mode"/"Stop Bot".
"""
from __future__ import annotations

import asyncio
import os

from db.database import get_db, log_action
from services import market_analyzer as ma
from services import risk_manager
from services.mt5_connector import connector
import ws_manager

CONFIDENCE_THRESHOLD = 75
CHECK_INTERVAL_SECONDS = 45
# Hard ceiling on the bot's lot size per order, whatever the risk maths says.
BOT_MAX_LOT = float(os.getenv("BOT_MAX_LOT", "0.10"))


async def bot_loop():
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        try:
            await _run_cycle()
        except Exception as e:  # noqa: BLE001
            print(f"[bot_engine] cycle error: {e}")


async def _run_cycle():
    with get_db() as conn:
        active_users = conn.execute("SELECT user_id FROM bot_status WHERE running = 1").fetchall()
    if not active_users:
        return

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
            "INSERT INTO trades (user_id, symbol, type, volume, open_price, sl, tp, status, strategy) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', 'Auto Mode (AI signal)')",
            (user_id, signal["symbol"], signal["direction"], lots, result.get("price"), sl, tp),
        )
    log_action(user_id, "BOT_AUTO_TRADE", f"{signal['symbol']} {signal['direction']} vol={lots} sl={sl} tp={tp} confidence={signal['confidence']}%")
    await ws_manager.broadcast({"event": "bot_trade", "data": {**result, "confidence": signal["confidence"], "user_id": user_id}})
