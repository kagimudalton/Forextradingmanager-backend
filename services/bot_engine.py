"""
bot_engine.py — the automation behind "Start Auto Mode"/"Stop Bot".
"""
from __future__ import annotations

import asyncio
import os
import time
from collections import deque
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


# ---------------------------------------------------------------------------
# Live monitor support: a small in-memory activity feed per user, plus the
# state of the most recent scan cycle. Served by GET /bot/live. It is polled
# by the logged-in user's own browser, so one user's trades are never pushed
# to anyone else.
# ---------------------------------------------------------------------------
_EVENTS: dict[int, deque] = {}
_LAST_EMIT: dict[tuple, float] = {}
CYCLE: dict = {"last_at": None, "next_at": None, "scanned": 0, "best": None, "state": "idle", "note": ""}


def emit(user_id: int, level: str, text: str, key: str | None = None, min_gap: float = 0):
    """Add an event to a user's live feed. With `key`, identical repeats are
    suppressed for `min_gap` seconds so the feed doesn't fill with noise."""
    now = time.time()
    if key:
        last = _LAST_EMIT.get((user_id, key), 0)
        if now - last < min_gap:
            return
        _LAST_EMIT[(user_id, key)] = now
    _EVENTS.setdefault(user_id, deque(maxlen=120)).appendleft({"ts": now, "level": level, "text": text})


def recent_events(user_id: int, limit: int = 40) -> list[dict]:
    events = list(_EVENTS.get(user_id, []))[:limit]
    if events:
        return events
    # After a server restart the buffer is empty: rebuild from the saved log.
    level_of = {"BOT_AUTO_TRADE": "trade", "BOT_AUTO_CLOSE": "trade", "BOT_STOP": "info", "BOT_START": "info",
                "BOT_SKIPPED": "warn", "BOT_ORDER_FAILED": "error", "BOT_CLOSE_FAILED": "error", "TRADE_SYNC_CLOSED": "info"}
    with get_db() as conn:
        rows = conn.execute(
            "SELECT action, detail, timestamp FROM logs WHERE user_id = ? AND action LIKE 'BOT_%' "
            "OR (user_id = ? AND action = 'TRADE_SYNC_CLOSED') ORDER BY id DESC LIMIT ?", (user_id, user_id, limit)).fetchall()
    out = []
    for r in rows:
        try:
            ts = datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=None)
            tsf = (ts - datetime(1970, 1, 1)).total_seconds()
        except (ValueError, TypeError):
            tsf = time.time()
        out.append({"ts": tsf, "level": level_of.get(r["action"], "info"), "text": f"{r['action'].replace('BOT_', '').replace('_', ' ').title()}: {r['detail'] or ''}".strip(": ")})
    return out


async def bot_loop():
    while True:
        CYCLE["next_at"] = time.time() + CHECK_INTERVAL_SECONDS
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
            emit(t["user_id"], "info", f"{t['symbol']} {t['type']} is no longer open at the broker (stop-loss/take-profit hit, or closed in MT5)")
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
            emit(t["user_id"], "trade", f"Closed {t['symbol']} {t['type']} — {reason} · P/L {pos.get('profit', 0):+.2f}")
            await ws_manager.broadcast({"event": "trade_closed", "data": {"ticket": pos["ticket"], "reason": reason}})
        else:
            log_action(t["user_id"], "BOT_CLOSE_FAILED", f"{t['symbol']}: {res.get('error', 'rejected')}")
            emit(t["user_id"], "error", f"Could not close {t['symbol']}: {res.get('error', 'rejected')}")


async def _run_cycle():
    await _manage_open_trades()

    with get_db() as conn:
        active_users = conn.execute("SELECT user_id FROM bot_status WHERE running = 1").fetchall()
    CYCLE["last_at"] = time.time()
    if not active_users:
        CYCLE.update(state="stopped", note="Bot is stopped")
        return
    uids = [r["user_id"] for r in active_users]

    if in_weekend_window():
        CYCLE.update(state="weekend", note="Weekend window — no new entries until Sunday 22:00 UTC")
        for u in uids:
            emit(u, "info", "Weekend window — the bot opens no new trades until Sunday 22:00 UTC", key="weekend", min_gap=3600)
        return  # no new bot entries over the weekend

    CYCLE.update(state="scanning", note="Scanning the watchlist")
    signals = await ma.analyze_watchlist()
    CYCLE["scanned"] = len(signals or [])
    if not signals:
        CYCLE.update(state="idle", note="No market data this cycle", best=None)
        for u in uids:
            emit(u, "warn", "No market data available this cycle", key="nodata", min_gap=600)
        return
    best = signals[0]
    CYCLE["best"] = {"symbol": best["symbol"], "direction": best["direction"], "confidence": best["confidence"]}
    summary = f"Scanned {len(signals)} symbols · best: {best['symbol']} {best['direction']} {best['confidence']}%"
    if best["confidence"] < CONFIDENCE_THRESHOLD or best["direction"] == "HOLD":
        CYCLE.update(state="waiting", note=f"Waiting for a signal of {CONFIDENCE_THRESHOLD}%+")
        for u in uids:
            emit(u, "signal", f"{summary} — below the {CONFIDENCE_THRESHOLD}% needed, waiting",
                 key=f"scan:{best['symbol']}:{best['direction']}", min_gap=300)
        return

    CYCLE.update(state="signal", note=f"Strong signal: {best['symbol']} {best['direction']} {best['confidence']}%")
    for u in uids:
        emit(u, "signal", f"{summary} — strong enough to act on", key=f"hit:{best['symbol']}:{best['direction']}", min_gap=300)
        await _maybe_trade_for_user(u, best)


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
        emit(user_id, "info", f"Max open trades reached ({open_count}/{settings_row['max_trades']}) — not opening more", key="max", min_gap=900)
        return

    # Never stack a second position on a symbol this user already holds
    # (otherwise the same top signal re-opens every cycle).
    with get_db() as conn:
        dup = conn.execute(
            "SELECT 1 FROM trades WHERE user_id = ? AND status = 'OPEN' AND symbol = ?",
            (user_id, signal["symbol"]),
        ).fetchone()
    if dup:
        emit(user_id, "info", f"Already holding {signal['symbol']} — skipping a second position", key=f"dup:{signal['symbol']}", min_gap=900)
        return

    # Every bot order carries a stop-loss and take-profit based on recent
    # volatility (ATR): SL = 1.5 x ATR away, TP = 2x that distance.
    candles = await connector.get_rates(signal["symbol"], timeframe="M15", count=100)
    atr_value = ma.atr(candles) if candles else 0
    entry = signal.get("price") or (candles[-1]["close"] if candles else None)
    if not atr_value or not entry:
        log_action(user_id, "BOT_SKIPPED", f"{signal['symbol']}: no volatility data to set a stop-loss")
        emit(user_id, "warn", f"Skipped {signal['symbol']}: no volatility data to place a safe stop-loss", key="novol", min_gap=600)
        return
    sl = risk_manager.calculate_stop_loss(entry, signal["direction"], atr_value)
    tp = risk_manager.calculate_take_profit(entry, signal["direction"], atr_value)

    account = await connector.get_account()
    if not account.get("balance"):
        emit(user_id, "warn", "No account data from MT5 (bridge offline?) — not trading blind", key="noacct", min_gap=600)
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
            emit(user_id, "warn", f"Skipped {signal['symbol']}: the smallest lot would risk {actual_risk:.2f}, more than 2x your {intended:.2f} limit",
                 key=f"risk:{signal['symbol']}", min_gap=900)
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
        emit(user_id, "error", f"Order for {signal['symbol']} failed: {result.get('error', 'rejected')}")
        return

    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (user_id, symbol, type, volume, open_price, sl, tp, status, strategy, ticket) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)",
            (user_id, signal["symbol"], signal["direction"], lots, result.get("price"), sl, tp,
             BOT_STRATEGY, result.get("ticket")),
        )
    log_action(user_id, "BOT_AUTO_TRADE", f"{signal['symbol']} {signal['direction']} vol={lots} sl={sl} tp={tp} confidence={signal['confidence']}%")
    emit(user_id, "trade", f"Opened {signal['direction']} {signal['symbol']} · {lots} lots @ {result.get('price')} · SL {sl} · TP {tp}")
    CYCLE.update(state="trading", note=f"Opened {signal['symbol']}")
    await ws_manager.broadcast({"event": "bot_trade", "data": {"symbol": signal["symbol"], "type": signal["direction"]}})


# ---------------------------------------------------------------------------
# Stop-bot support: close every trade THIS bot opened for a user
# ---------------------------------------------------------------------------
async def close_bot_trades(user_id: int, reason: str = "bot stopped") -> dict:
    """Close all open trades that Auto Mode opened for this user. Manual
    trades are never touched. If MT5 can't be reached, nothing is closed and
    the result says so plainly (the trades stay protected by their SL/TP)."""
    out = {"closed": 0, "already_closed": 0, "pnl": 0.0, "failed": []}
    with get_db() as conn:
        trades = conn.execute(
            "SELECT * FROM trades WHERE user_id = ? AND status = 'OPEN' AND strategy = ?", (user_id, BOT_STRATEGY)).fetchall()
    if not trades:
        return out

    strict = connector.mode != "mock"
    positions: list[dict] = []
    if strict:
        try:
            positions = await connector.get_positions_strict()
        except Exception as e:  # noqa: BLE001
            msg = f"Could not reach MT5 ({e}). {len(trades)} trade(s) are still open at the broker."
            out["failed"].append({"error": msg})
            emit(user_id, "error", msg)
            return out

    for t in trades:
        pos = _match_position(t, positions) if strict else None
        if strict and pos is None:
            with get_db() as conn:
                conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = datetime('now') WHERE id = ?", (t["id"],))
            out["already_closed"] += 1
            continue
        ticket = pos["ticket"] if pos else t["ticket"]
        res = await connector.close_trade(ticket) if ticket else {"success": True}
        if res.get("success"):
            profit = (pos or {}).get("profit")
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET status = 'CLOSED', closed_at = datetime('now'), profit = ?, close_price = ? WHERE id = ?",
                    (profit, (pos or {}).get("current_price"), t["id"]))
            out["closed"] += 1
            out["pnl"] += profit or 0
            emit(user_id, "trade", f"Closed {t['symbol']} {t['type']} — {reason}" + (f" · P/L {profit:+.2f}" if profit is not None else ""))
        else:
            err = res.get("error", "rejected")
            out["failed"].append({"symbol": t["symbol"], "error": err})
            emit(user_id, "error", f"Could not close {t['symbol']}: {err}")
    out["pnl"] = round(out["pnl"], 2)
    log_action(user_id, "BOT_CLOSE_ALL", f"{reason}: closed={out['closed']} synced={out['already_closed']} failed={len(out['failed'])} pnl={out['pnl']}")
    await ws_manager.broadcast({"event": "trade_closed", "data": {"closed": out["closed"]}})
    return out


# ---------------------------------------------------------------------------
# Live monitor snapshot (GET /bot/live)
# ---------------------------------------------------------------------------
async def live_snapshot(user_id: int) -> dict:
    now = time.time()
    with get_db() as conn:
        running_row = conn.execute("SELECT running FROM bot_status WHERE user_id = ?", (user_id,)).fetchone()
        rows = conn.execute(
            "SELECT * FROM trades WHERE user_id = ? AND status = 'OPEN' AND strategy = ? ORDER BY id DESC",
            (user_id, BOT_STRATEGY)).fetchall()
        stats = conn.execute(
            "SELECT "
            " COALESCE(SUM(CASE WHEN date(opened_at) = date('now') THEN 1 ELSE 0 END), 0) AS opened_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') THEN 1 ELSE 0 END), 0) AS closed_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') THEN COALESCE(profit, 0) ELSE 0 END), 0) AS pnl_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') AND profit > 0 THEN 1 ELSE 0 END), 0) AS wins_today "
            "FROM trades WHERE user_id = ? AND strategy = ?",
            (user_id, BOT_STRATEGY)).fetchone()

    positions: list[dict] = []
    live_ok = True
    if connector.mode != "mock":
        live_ok = connector.data_available()
        if live_ok:
            try:
                positions = await connector.get_positions()
            except Exception:  # noqa: BLE001
                live_ok = False

    open_trades = []
    open_pnl = 0.0
    for t in rows:
        pos = _match_position(t, positions) if positions else None
        try:
            age_min = int((datetime.utcnow() - datetime.strptime(t["opened_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() // 60)
        except (ValueError, TypeError):
            age_min = None
        profit = pos.get("profit") if pos else None
        if profit is not None:
            open_pnl += profit
        open_trades.append({
            "id": t["id"], "ticket": pos["ticket"] if pos else t["ticket"],
            "symbol": t["symbol"], "type": t["type"], "volume": t["volume"],
            "open_price": t["open_price"], "current_price": pos.get("current_price") if pos else None,
            "sl": t["sl"], "tp": t["tp"], "profit": profit, "age_min": age_min,
            "max_hours": BOT_MAX_HOURS,
        })

    last_at, next_at = CYCLE.get("last_at"), CYCLE.get("next_at")
    running = bool(running_row["running"]) if running_row else False
    return {
        "running": running,
        "mode": connector.mode,
        "data_live": live_ok,
        "cycle": {
            "state": CYCLE.get("state") if running else "stopped",
            "note": CYCLE.get("note") if running else "Bot is stopped",
            "scanned": CYCLE.get("scanned", 0),
            "best": CYCLE.get("best"),
            "threshold": CONFIDENCE_THRESHOLD,
            "interval": CHECK_INTERVAL_SECONDS,
            "last_ago": int(now - last_at) if last_at else None,
            "next_in": max(0, int(next_at - now)) if next_at else None,
            "weekend": in_weekend_window(),
        },
        "open_trades": open_trades,
        "stats": {
            "opened_today": stats["opened_today"], "closed_today": stats["closed_today"],
            "wins_today": stats["wins_today"], "pnl_today": round(stats["pnl_today"] or 0, 2),
            "open_pnl": round(open_pnl, 2),
        },
        "events": recent_events(user_id),
        "server_time": now,
    }
