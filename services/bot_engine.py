"""
bot_engine.py — the automation behind "Start Auto Mode"/"Stop Bot".

Each cycle (every 45s) the bot:
  1. MANAGES what is already open — records trades the broker closed (with
     their real profit), moves stops to break-even / trails them, and closes
     trades that are stale, too old, or heading into the weekend.
  2. Reads the market with strategy.py (H1 trend + M15 regime + setups + key
     levels) and, per user, passes every candidate through the safety gates
     (session, news, daily loss, loss-streak pause, symbol cooldown, trade
     limits, correlation, performance memory) before sizing and placing it
     with a structure-based stop and a reward:risk-based target.

Every knob lives in bot_config.py and can be changed per user from the
dashboard. Nothing here is a promise of profit; the gates exist to keep losses
small and to stop the bot digging a hole on a bad day.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from datetime import datetime, timedelta

from db.database import get_db, log_action
from services import shadow, alerts
from services.user_ctx import as_user
from services.bridge_hub import hubs
_OFFLINE_USERS: set[int] = set()
from services import bot_config, risk_manager, strategy
from services.mt5_connector import connector
import ws_manager

CHECK_INTERVAL_SECONDS = 45
CONFIDENCE_THRESHOLD = bot_config.DEFAULTS["min_confidence"]      # kept for compatibility; per-user value is in cfg
# Hard ceiling on the bot's lot size per order, whatever the risk maths says.
BOT_MAX_LOT = float(os.getenv("BOT_MAX_LOT", "0.10"))
BOT_MAX_HOURS = float(os.getenv("BOT_MAX_HOURS", str(bot_config.DEFAULTS["max_hours"])))  # compatibility
BOT_STRATEGY = "Auto Mode (AI signal)"                  # what trades were labelled before the Adaptive engine
BOT_PREFIX = strategy.STRATEGY_NAME                    # "QUANTIS Adaptive"
BOT_SQL = f"(strategy = '{BOT_STRATEGY}' OR strategy LIKE '{BOT_PREFIX}%')"
WATCHLIST = strategy.WATCHLIST

# Instruments that share the same risk driver — never hold two the same way.
CORRELATED = [{"EURUSD", "GBPUSD"}, {"XAUUSD", "EURUSD"}, {"NAS100", "BTCUSD"}]


def is_bot_trade(t) -> bool:
    s = t["strategy"] or ""
    return s == BOT_STRATEGY or s.startswith(BOT_PREFIX)


def _meta(t) -> dict:
    try:
        return json.loads(t["meta"]) if t["meta"] else {}
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def _set_meta(trade_id: int, **updates):
    with get_db() as conn:
        row = conn.execute("SELECT meta FROM trades WHERE id = ?", (trade_id,)).fetchone()
        try:
            cur = json.loads(row["meta"]) if row and row["meta"] else {}
        except ValueError:
            cur = {}
        cur.update(updates)
        conn.execute("UPDATE trades SET meta = ? WHERE id = ?", (json.dumps(cur), trade_id))


# ---------------------------------------------------------------------------
# Live monitor support: a small in-memory activity feed per user, plus the
# state of the most recent scan cycle. Served by GET /bot/live. It is polled
# by the logged-in user's own browser, so one user's trades are never pushed
# to anyone else.
# ---------------------------------------------------------------------------
_EVENTS: dict[int, deque] = {}
_LAST_EMIT: dict[tuple, float] = {}
CYCLE: dict = {"last_at": None, "next_at": None, "scanned": 0, "best": None, "signals": [],
               "state": "idle", "note": ""}
_NEWS_CACHE: dict = {"at": 0.0, "events": []}
_WARNED: set = set()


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
                "BOT_SKIPPED": "warn", "BOT_ORDER_FAILED": "error", "BOT_CLOSE_FAILED": "error",
                "TRADE_SYNC_CLOSED": "info", "BOT_BREAKEVEN": "trade", "BOT_TRAIL": "trade"}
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


# ---------------------------------------------------------------------------
# Time / session / news filters
# ---------------------------------------------------------------------------
def in_weekend_window(now: datetime | None = None) -> bool:
    """Friday 19:00 UTC through Sunday 22:00 UTC — markets close/thin out and
    gaps are common, so the bot neither opens nor holds trades then."""
    now = now or datetime.utcnow()
    wd, h = now.weekday(), now.hour
    return (wd == 4 and h >= 19) or wd == 5 or (wd == 6 and h < 22)


def in_session(symbol: str, now: datetime | None = None) -> bool:
    """London + New York hours (07:00–20:00 UTC) when liquidity is best and
    spreads are tight. Crypto trades around the clock."""
    if symbol.upper().startswith("BTC"):
        return True
    now = now or datetime.utcnow()
    return 7 <= now.hour < 20


def _currencies(symbol: str) -> set[str]:
    s = symbol.upper()
    if s.startswith("XAU") or s.startswith("NAS") or s.startswith("BTC") or s.startswith("US"):
        return {"USD"}
    return {s[:3], s[3:6]} if len(s) >= 6 else {"USD"}


async def _news_block(symbol: str, now: datetime | None = None) -> str | None:
    """Reason string if a high-impact event for this symbol's currencies is
    within ±30 minutes. Uses the real free calendar feed only — the built-in
    sample events are fake and are never acted on; if the feed is unreachable
    the filter simply does nothing."""
    from services import economic_calendar
    now = now or datetime.utcnow()
    if time.time() - _NEWS_CACHE["at"] > 600:
        try:
            _NEWS_CACHE["events"] = await asyncio.to_thread(economic_calendar.get_real_events, 1) or []
            _NEWS_CACHE["at"] = time.time()
        except Exception:  # noqa: BLE001
            return None
    cur = _currencies(symbol)
    for e in _NEWS_CACHE["events"]:
        if e.get("impact") != "high" or e.get("country") not in cur:
            continue
        try:
            t = datetime.strptime(e["time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        if abs((t - now).total_seconds()) <= 1800:
            return f"{e.get('country')} {e.get('event')} at {t:%H:%M} UTC"
    return None


# ---------------------------------------------------------------------------
# Matching DB trades to broker positions / history
# ---------------------------------------------------------------------------
def _match_position(trade, positions):
    """Find the broker position for a DB trade: by ticket when we stored one,
    otherwise by symbol + direction + volume (older rows)."""
    if trade["ticket"]:
        return next((p for p in positions if p["ticket"] == trade["ticket"]), None)
    return next((p for p in positions if p["symbol"] == trade["symbol"]
                 and p["type"] == trade["type"] and abs(p["volume"] - trade["volume"]) < 1e-9), None)


def _risk_dist(t, pos=None) -> float:
    m = _meta(t)
    if m.get("risk_dist"):
        return float(m["risk_dist"])
    if t["sl"] and t["open_price"]:
        return abs(t["open_price"] - t["sl"])
    return 0.0


def _r_now(t, price, pos=None) -> float | None:
    rd = _risk_dist(t, pos)
    if not rd or price is None or not t["open_price"]:
        return None
    sign = 1 if t["type"] == "BUY" else -1
    return round((price - t["open_price"]) * sign / rd, 2)


async def _history_result(ticket) -> dict | None:
    """Realised result of a closed position from the broker's deal history."""
    if not ticket:
        return None
    try:
        hist = await connector.get_history(3)
    except Exception:  # noqa: BLE001
        return None
    deals = [h for h in hist if h.get("position") == ticket]
    if not deals:
        return None
    return {"profit": round(sum(h.get("profit") or 0 for h in deals), 2),
            "price": deals[-1].get("price"), "reason": deals[-1].get("reason")}


async def _finalize_closed(t):
    """The broker no longer has this trade: store how it ended."""
    res = await _history_result(t["ticket"])
    with get_db() as conn:
        if res:
            conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = datetime('now'), profit = ?, close_price = ? WHERE id = ?",
                         (res["profit"], res["price"], t["id"]))
        else:
            conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = datetime('now') WHERE id = ?", (t["id"],))
    extra = {}
    if res:
        extra["exit_reason"] = res.get("reason") or "OTHER"
        r = _r_now(t, res["price"])
        if r is not None:
            extra["r_multiple"] = r
    if extra:
        _set_meta(t["id"], **extra)
    why = {"SL": "stop-loss hit", "TP": "take-profit hit", "MANUAL": "closed in MT5"}.get((res or {}).get("reason"), "closed at the broker")
    pl = f" · P/L {res['profit']:+.2f}" if res else ""
    log_action(t["user_id"], "TRADE_SYNC_CLOSED", f"{t['symbol']} {why}{pl}")
    emit(t["user_id"], "trade" if res else "info", f"{t['symbol']} {t['type']} closed — {why}{pl}")
    _p = (res or {}).get("profit")
    alerts.send(t["user_id"], "close", f"{'✅' if (_p or 0) >= 0 else '🔴'} {t['symbol']} {t['type']} closed", f"{why}{pl}")


async def _backfill_profits():
    """Fill in profit for trades closed earlier whose history wasn't available yet."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM trades WHERE status = 'CLOSED' AND profit IS NULL AND ticket IS NOT NULL "
            "AND closed_at >= datetime('now', '-3 days') ORDER BY id DESC LIMIT 20").fetchall()
    for t in rows:
        with as_user(t["user_id"]):
            res = await _history_result(t["ticket"])
        if res:
            with get_db() as conn:
                conn.execute("UPDATE trades SET profit = ?, close_price = COALESCE(close_price, ?) WHERE id = ?",
                             (res["profit"], res["price"], t["id"]))
            extra = {"exit_reason": res.get("reason") or "OTHER"}
            r = _r_now(t, res["price"])
            if r is not None:
                extra["r_multiple"] = r
            _set_meta(t["id"], **extra)


# ---------------------------------------------------------------------------
# Managing open trades
# ---------------------------------------------------------------------------
async def _close_bot_position(t, pos, reason: str, cfg=None) -> bool:
    res = await connector.close_trade(pos["ticket"])
    if res.get("success"):
        with get_db() as conn:
            conn.execute(
                "UPDATE trades SET status = 'CLOSED', closed_at = datetime('now'), profit = ?, close_price = ? WHERE id = ?",
                (pos.get("profit"), pos.get("current_price"), t["id"]))
        r = _r_now(t, pos.get("current_price"))
        _set_meta(t["id"], exit_reason=reason, **({"r_multiple": r} if r is not None else {}))
        log_action(t["user_id"], "BOT_AUTO_CLOSE", f"{t['symbol']} {reason} profit={pos.get('profit')}")
        emit(t["user_id"], "trade", f"Closed {t['symbol']} {t['type']} — {reason} · P/L {pos.get('profit', 0):+.2f}")
        _pl = pos.get("profit") or 0
        alerts.send(t["user_id"], "close", f"{'✅' if _pl >= 0 else '🔴'} Closed {t['symbol']} {t['type']}", f"{reason}\nP/L {_pl:+.2f}")
        await ws_manager.broadcast({"event": "trade_closed", "data": {"ticket": pos["ticket"], "reason": reason}}, t["user_id"])
        return True
    log_action(t["user_id"], "BOT_CLOSE_FAILED", f"{t['symbol']}: {res.get('error', 'rejected')}")
    emit(t["user_id"], "error", f"Could not close {t['symbol']}: {res.get('error', 'rejected')}", key=f"closefail:{t['id']}", min_gap=300)
    return False


async def _move_stop(t, pos, new_sl: float, label: str, **meta_updates) -> bool:
    """Ask MT5 to move the stop. Failures are remembered so we don't hammer the broker."""
    m = _meta(t)
    if time.time() - m.get("mod_fail_at", 0) < 300:
        return False
    res = await connector.modify_trade(pos["ticket"], sl=new_sl, tp=None)
    if res.get("success"):
        with get_db() as conn:
            conn.execute("UPDATE trades SET sl = ? WHERE id = ?", (new_sl, t["id"]))
        _set_meta(t["id"], **meta_updates)
        log_action(t["user_id"], "BOT_BREAKEVEN" if label.startswith("break") else "BOT_TRAIL", f"{t['symbol']} stop → {new_sl}")
        emit(t["user_id"], "trade", f"{t['symbol']}: stop moved to {new_sl} ({label})")
        return True
    if res.get("needs_bridge_update"):
        if "bridge-old" not in _WARNED:
            _WARNED.add("bridge-old")
        emit(t["user_id"], "warn", "Your MT5 bridge is out of date — it can't move stops yet. Update it (v1.2) to enable break-even and trailing.",
             key="bridge-old", min_gap=3600)
    else:
        _set_meta(t["id"], mod_fail_at=time.time())
        emit(t["user_id"], "warn", f"{t['symbol']}: MT5 refused the stop change ({res.get('error', 'rejected')})", key=f"modfail:{t['id']}", min_gap=900)
    return False


async def _manage_one(t, pos, cfg: dict, weekend: bool, now: datetime):
    try:
        age_h = (now - datetime.strptime(t["opened_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    except (ValueError, TypeError):
        age_h = 0
    price = pos.get("current_price")
    r_now = _r_now(t, price, pos)

    # --- exits ---------------------------------------------------------
    if weekend:
        return await _close_bot_position(t, pos, "weekend close")
    if age_h >= cfg["max_hours"]:
        return await _close_bot_position(t, pos, f"held {age_h:.1f}h (limit {cfg['max_hours']:g}h)")
    if age_h >= cfg["stale_hours"] and r_now is not None and r_now < 0.3:
        return await _close_bot_position(t, pos, f"stale: {age_h:.1f}h without progress ({r_now:+.1f}R)")

    if r_now is None or price is None:
        return
    m = _meta(t)
    cur_sl = pos.get("sl") or t["sl"]
    entry = t["open_price"]
    sign = 1 if t["type"] == "BUY" else -1
    rd = _risk_dist(t, pos)

    # --- break-even ----------------------------------------------------
    if cfg["breakeven"] and not m.get("be_done") and r_now >= cfg["breakeven_at_r"]:
        be = round(entry + sign * 0.1 * rd, 5)           # lock a sliver of profit, not just zero
        improves = cur_sl is None or (be > cur_sl if sign == 1 else be < cur_sl)
        valid = (be < price) if sign == 1 else (be > price)
        if improves and valid:
            await _move_stop(t, pos, be, "break-even", be_done=True)
            return
        elif not improves:
            _set_meta(t["id"], be_done=True)

    # --- trailing ------------------------------------------------------
    if cfg["trailing"] and r_now >= cfg["trail_start_r"]:
        candles = await connector.get_rates(t["symbol"], timeframe="M15", count=40)
        a = strategy.atr(candles) if candles else 0
        if a:
            cand = round(price - sign * cfg["trail_atr_mult"] * a, 5)
            floor = round(entry + sign * 0.1 * rd, 5)
            cand = max(cand, floor) if sign == 1 else min(cand, floor)
            better = cur_sl is None or (cand > cur_sl + 0.15 * a if sign == 1 else cand < cur_sl - 0.15 * a)
            valid = (cand < price) if sign == 1 else (cand > price)
            if better and valid:
                await _move_stop(t, pos, cand, "trailing", trailing=True)


async def _manage_open_trades():
    """Housekeeping every cycle, once per user against THEIR OWN MT5 account.
    Skipped in mock mode and for any user whose live data can't be trusted."""
    if connector.mode == "mock":
        return
    with get_db() as conn:
        open_trades = conn.execute("SELECT * FROM trades WHERE status = 'OPEN'").fetchall()

    weekend = in_weekend_window()
    now = datetime.utcnow()
    by_user: dict[int, list] = {}
    for t in open_trades:
        by_user.setdefault(t["user_id"], []).append(t)
    for uid, trades in by_user.items():
        with as_user(uid):
            if not connector.data_available():
                continue                      # that user's bridge is offline: touch nothing
            try:
                positions = await connector.get_positions_strict()
            except Exception as e:  # noqa: BLE001
                print(f"[bot_engine] housekeeping skipped for user {uid}: {e}")
                continue
            cfg = bot_config.load(uid)
            for t in trades:
                pos = _match_position(t, positions)
                if pos is None:
                    await _finalize_closed(t)
                    continue
                if not is_bot_trade(t):
                    continue
                try:
                    await _manage_one(t, pos, cfg, weekend, now)
                except Exception as e:  # noqa: BLE001 — one bad trade must not stop the rest
                    print(f"[bot_engine] manage {t['symbol']} failed: {e}")
    await _backfill_profits()


# ---------------------------------------------------------------------------
# Risk gates
# ---------------------------------------------------------------------------
def _day_stats(user_id: int) -> dict:
    with get_db() as conn:
        closed = conn.execute(
            f"SELECT symbol, profit, closed_at FROM trades WHERE user_id = ? AND status = 'CLOSED' AND {BOT_SQL} "
            "AND profit IS NOT NULL ORDER BY id DESC LIMIT 25", (user_id,)).fetchall()
        today = conn.execute(
            f"SELECT COUNT(*) c FROM trades WHERE user_id = ? AND {BOT_SQL} AND date(opened_at) = date('now')", (user_id,)).fetchone()["c"]
        pnl_today = conn.execute(
            f"SELECT COALESCE(SUM(profit), 0) s, COALESCE(SUM(CASE WHEN profit < 0 THEN 1 ELSE 0 END), 0) l "
            f"FROM trades WHERE user_id = ? AND status = 'CLOSED' AND {BOT_SQL} AND date(closed_at) = date('now') AND profit IS NOT NULL",
            (user_id,)).fetchone()
    streak = 0
    for r in closed:
        if r["profit"] < 0:
            streak += 1
        else:
            break
    last_close = None
    if closed:
        try:
            last_close = datetime.strptime(closed[0]["closed_at"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            pass
    return {"closed": [dict(r) for r in closed], "streak": streak, "last_close": last_close,
            "opened_today": today, "pnl_closed_today": float(pnl_today["s"]), "losses_today": int(pnl_today["l"])}


async def _risk_state(user_id: int, cfg: dict, symbol: str | None = None, account: dict | None = None) -> dict:
    """Everything the safety net needs, as one dict: {ok, why, risk_mult, ...}."""
    st = _day_stats(user_id)
    account = account or await connector.get_account()
    balance = account.get("balance") or 0
    floating = (account.get("equity", balance) - balance) if balance else 0
    day_pnl = st["pnl_closed_today"] + floating
    limit_amt = balance * cfg["daily_loss_pct"] / 100 if balance else 0
    out = {"ok": True, "why": None, "risk_mult": 1.0, "day_pnl": round(day_pnl, 2), "limit_amount": round(limit_amt, 2),
           "streak": st["streak"], "opened_today": st["opened_today"], "paused_until": None, "state": st}
    if balance and day_pnl <= -limit_amt:
        out.update(ok=False, why=f"daily loss limit reached ({day_pnl:+.2f}, limit −{limit_amt:.2f}) — no more trades today")
        return out
    if st["opened_today"] >= cfg["max_trades_day"]:
        out.update(ok=False, why=f"{st['opened_today']} trades opened today (limit {cfg['max_trades_day']})")
        return out
    if st["streak"] >= cfg["loss_streak_pause"] and st["last_close"]:
        if st["streak"] >= cfg["loss_streak_pause"] + 2:
            out.update(ok=False, why=f"{st['streak']} losses in a row — done for today, protect your capital")
            return out
        until = st["last_close"] + timedelta(minutes=cfg["pause_minutes"])
        if datetime.utcnow() < until:
            mins = int((until - datetime.utcnow()).total_seconds() // 60) + 1
            out.update(ok=False, paused_until=until.isoformat(), why=f"paused {mins} more min after {st['streak']} losses in a row")
            return out
    if symbol and cfg["symbol_cooldown_h"] > 0:
        for r in st["closed"]:
            if r["symbol"] == symbol:
                if r["profit"] < 0:
                    try:
                        ct = datetime.strptime(r["closed_at"], "%Y-%m-%d %H:%M:%S")
                        if datetime.utcnow() - ct < timedelta(hours=cfg["symbol_cooldown_h"]):
                            out.update(ok=False, why=f"{symbol} lost recently — cooling off for {cfg['symbol_cooldown_h']:g}h")
                            return out
                    except (ValueError, TypeError):
                        pass
                break
    if st["losses_today"] >= 1 and day_pnl < 0:
        out["risk_mult"] = cfg["recovery_risk"]
    return out


def _memory_adjust(user_id: int, symbol: str, setup: str | None, regime: str | None = None,
                   hour: int | None = None) -> tuple[int, str | None]:
    """Performance memory: lean away from what has been losing lately, and
    give a small nod to what has been working. It looks at the symbol, the
    setup, the market regime and the hour of day. Every rule needs a minimum
    sample so a couple of trades never swing it."""
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT symbol, strategy, profit, meta, opened_at FROM trades WHERE user_id = ? AND status = 'CLOSED' AND {BOT_SQL} "
            "AND profit IS NOT NULL ORDER BY id DESC LIMIT 60", (user_id,)).fetchall()
    sym = [r["profit"] for r in rows if r["symbol"] == symbol][:8]
    stp = [r["profit"] for r in rows if setup and (r["strategy"] or "").endswith(setup)][:12]
    delta, notes = 0, []
    if len(sym) >= 4 and sum(1 for p in sym if p > 0) / len(sym) <= 0.25:
        delta -= 12; notes.append(f"last {len(sym)} {symbol} trades mostly lost")
    if len(stp) >= 6:
        wr = sum(1 for p in stp if p > 0) / len(stp)
        if wr <= 0.25:
            delta -= 8; notes.append(f"{setup} has been losing ({wr:.0%} of last {len(stp)})")
        elif wr >= 0.6:
            delta += 3
    if regime:
        reg = [r["profit"] for r in rows if _meta(r).get("regime") == regime][:12]
        if len(reg) >= 6 and sum(1 for p in reg if p > 0) / len(reg) <= 0.25:
            delta -= 8; notes.append(f"trades in {regime.lower()} markets have been losing ({len(reg)} recent)")
    if hour is not None:
        hrs = []
        for r in rows:
            try:
                if abs(int(r["opened_at"][11:13]) - hour) <= 1:
                    hrs.append(r["profit"])
            except (ValueError, TypeError, IndexError):
                continue
        if len(hrs) >= 6 and sum(1 for p in hrs if p > 0) / len(hrs) <= 0.2:
            delta -= 6; notes.append(f"trades around {hour:02d}:00 UTC have mostly lost ({len(hrs)})")
    return delta, ("; ".join(notes) if notes else None)


def _caution(user_id: int) -> tuple[int, str | None]:
    """Self-protection: when the bot's own recent results are poor it asks for a
    higher confidence before trading again. It only ever raises the bar."""
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT profit FROM trades WHERE user_id = ? AND status = 'CLOSED' AND {BOT_SQL} "
            "AND profit IS NOT NULL ORDER BY id DESC LIMIT 10", (user_id,)).fetchall()
    p = [r["profit"] for r in rows]
    extra, why = 0, []
    if len(p) >= 8 and sum(1 for x in p if x > 0) / len(p) <= 0.3:
        extra += 6; why.append(f"only {sum(1 for x in p if x > 0)} of its last {len(p)} trades won")
    if len(p) >= 3 and all(x <= 0 for x in p[:3]):
        extra += 4; why.append("last 3 trades all lost")
    return extra, ("; ".join(why) if why else None)


def _correlated_clash(symbol: str, direction: str, open_rows) -> str | None:
    for grp in CORRELATED:
        if symbol in grp:
            for o in open_rows:
                if o["symbol"] in grp and o["symbol"] != symbol and o["type"] == direction:
                    return f"already {direction} {o['symbol']}, which moves with {symbol}"
    return None


# ---------------------------------------------------------------------------
# The cycle
# ---------------------------------------------------------------------------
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
        return

    if connector.mode == "bridge":
        # Each user trades through their own MT5 bridge. Tell users whose bridge is down.
        for u in uids:
            if not hubs.is_online(u):
                emit(u, "warn", "Your MT5 bridge is offline — the bot is paused for you until it reconnects", key="bridge_off", min_gap=900)
                if u not in _OFFLINE_USERS:
                    _OFFLINE_USERS.add(u)
                    alerts.send(u, "offline", "⚠️ MT5 bridge offline", "The bot is paused. Check that the bridge window is open and MT5 is logged in.")
            elif u in _OFFLINE_USERS:
                _OFFLINE_USERS.discard(u)
                alerts.send(u, "offline", "✅ MT5 bridge back online", "The bot is trading again.")
        uids = [u for u in uids if hubs.is_online(u)]
        if not uids:
            CYCLE.update(state="offline", note="MT5 bridge is offline — paused, not scanning stale prices", best=None, signals=[], scanned=0)
            return

    cfgs = {u: bot_config.load(u) for u in uids}
    CYCLE.update(state="scanning", note="Scanning the watchlist")
    want_range = any(c["trade_ranges"] for c in cfgs.values())
    sig_std = await asyncio.gather(*(strategy.analyze_symbol(s, allow_range=False) for s in WATCHLIST))
    sig_rng = await asyncio.gather(*(strategy.analyze_symbol(s, allow_range=True) for s in WATCHLIST)) if want_range else None
    signals = sorted(sig_std, key=lambda r: r["confidence"], reverse=True)
    CYCLE["scanned"] = len(signals)
    live = [s for s in signals if s.get("price")]
    if not live:
        CYCLE.update(state="idle", note="No market data this cycle", best=None, signals=[])
        for u in uids:
            emit(u, "warn", "No market data available this cycle", key="nodata", min_gap=600)
        return
    best = signals[0]
    CYCLE["best"] = {k: best.get(k) for k in ("symbol", "direction", "confidence", "setup", "trend_label", "regime")}
    CYCLE["signals"] = [{k: s.get(k) for k in ("symbol", "direction", "confidence", "setup", "trend_label", "regime")} for s in signals]

    acted = False
    held = None
    for u in uids:
        cfg = cfgs[u]
        pool = sorted(sig_rng, key=lambda r: r["confidence"], reverse=True) if (cfg["trade_ranges"] and sig_rng) else signals
        top = pool[0]
        thr = cfg["min_confidence"]
        summary = (f"Scanned {len(pool)} symbols · best: {top['symbol']} {top['direction']} {top['confidence']}%"
                   + (f" ({top['setup']})" if top.get("setup") else f" — {top['trend_label'].lower()}, {top['regime'].lower()}"))
        cands = [s for s in pool if s["direction"] != "HOLD" and s["confidence"] >= thr - 12   # memory may still lift/lower
                 and cfg.get("trade_" + s["symbol"].lower(), True)]
        if not cands:
            emit(u, "signal", f"{summary} — no setup meets the {thr}% bar, waiting", key=f"scan:{top['symbol']}:{top['direction']}", min_gap=300)
            continue
        emit(u, "signal", f"{summary}", key=f"hit:{top['symbol']}:{top['direction']}", min_gap=300)
        if top["direction"] != "HOLD" and top["confidence"] >= thr:
            held = top
        for s in cands:
            if await _maybe_trade_for_user(u, s, cfg):
                acted = True
                break           # at most one new trade per user per cycle
    try:
        await shadow.resolve(connector)
    except Exception as e:  # noqa: BLE001
        print(f"[bot_engine] shadow resolve failed: {e}")
    if acted:
        CYCLE.update(state="trading", note="Opened a trade")
    elif held:
        CYCLE.update(state="waiting", note=f"{held['symbol']} {held['direction']} reached {held['confidence']}% but a safety check held it back — see Activity for the reason")
    else:
        CYCLE.update(state="waiting", note=f"Waiting for a setup of {cfgs[uids[0]]['min_confidence']}%+")


async def _maybe_trade_for_user(user_id: int, signal: dict, cfg: dict) -> bool:
    with as_user(user_id):
        return await _maybe_trade_inner(user_id, signal, cfg)


async def _maybe_trade_inner(user_id: int, signal: dict, cfg: dict) -> bool:
    """Run one candidate through every gate; return True if a trade was opened."""
    sym, d = signal["symbol"], signal["direction"]

    # 1. confidence incl. performance memory
    delta, note = _memory_adjust(user_id, sym, signal.get("setup"), signal.get("regime"), datetime.utcnow().hour)
    extra, caution_note = _caution(user_id)
    need = cfg["min_confidence"] + extra
    conf = signal["confidence"] + delta
    if conf < need:
        shadow.record(user_id, signal, cfg, "below_bar" if signal["confidence"] < cfg["min_confidence"] else "memory",
                      note or "", conf=signal["confidence"])
        why = "; ".join(x for x in (note, f"raising the bar to {need}% — {caution_note}" if caution_note else None) if x)
        if why:
            emit(user_id, "info", f"Skipped {sym} {d}: {why} — confidence {signal['confidence']}% → {conf}% (needs {need}%)", key=f"mem:{sym}", min_gap=1800)
        return False

    if cfg.get("ema200_filter") and signal.get("ema200_aligned") is False:
        shadow.record(user_id, signal, cfg, "ema200")
        emit(user_id, "info", f"Skipped {sym} {d}: against the H1 200 EMA", key=f"e200:{sym}", min_gap=3600)
        return False

    if cfg.get("h4_filter") and signal.get("h4_aligned") is False:
        shadow.record(user_id, signal, cfg, "h4")
        emit(user_id, "info", f"Skipped {sym} {d}: the 4-hour trend points the other way", key=f"h4:{sym}", min_gap=3600)
        return False

    # 2. time + news
    if cfg["sessions_only"] and not in_session(sym):
        shadow.record(user_id, signal, cfg, "session")
        emit(user_id, "info", f"Skipped {sym}: outside London/New York hours (07:00–20:00 UTC)", key=f"sess:{sym}", min_gap=3600)
        return False
    if cfg["avoid_news"]:
        nb = await _news_block(sym)
        if nb:
            shadow.record(user_id, signal, cfg, "news", nb)
            emit(user_id, "info", f"Skipped {sym}: high-impact news near — {nb}", key=f"news:{sym}", min_gap=1800)
            return False

    # 3. account + safety net
    account = await connector.get_account()
    if not account.get("balance"):
        emit(user_id, "warn", "No account data from MT5 (bridge offline?) — not trading blind", key="noacct", min_gap=600)
        return False
    rs = await _risk_state(user_id, cfg, sym, account)
    if not rs["ok"]:
        shadow.record(user_id, signal, cfg, "safety", rs["why"])
        alerts.send(user_id, "limit", "🛑 Safety net stopped new trades", rs["why"], key=f"lim:{rs['why'][:20]}", min_gap=6 * 3600)
        emit(user_id, "warn", f"Safety net: {rs['why']}", key=f"gate:{rs['why'][:24]}", min_gap=1800)
        return False

    # 4. limits, duplicates, correlation
    with get_db() as conn:
        settings_row = conn.execute("SELECT risk_percent, max_trades FROM settings WHERE user_id = ?", (user_id,)).fetchone()
        open_rows = conn.execute("SELECT symbol, type FROM trades WHERE user_id = ? AND status = 'OPEN'", (user_id,)).fetchall()
    if not settings_row:
        return False
    max_open = min(cfg["max_open"], settings_row["max_trades"])
    if len(open_rows) >= max_open:
        shadow.record(user_id, signal, cfg, "limits", "max open trades")
        emit(user_id, "info", f"Max open trades reached ({len(open_rows)}/{max_open}) — not opening more", key="max", min_gap=900)
        return False
    if any(o["symbol"] == sym for o in open_rows):
        emit(user_id, "info", f"Already holding {sym} — skipping a second position", key=f"dup:{sym}", min_gap=900)
        return False
    clash = _correlated_clash(sym, d, open_rows)
    if clash:
        shadow.record(user_id, signal, cfg, "limits", clash)
        emit(user_id, "info", f"Skipped {sym}: {clash}", key=f"corr:{sym}", min_gap=1800)
        return False

    # 5. the trade plan: structure stop, reward:risk target, room to the next level
    m15 = signal.get("_m15") or await connector.get_rates(sym, timeframe="M15", count=100)
    entry = signal.get("price")
    plan = strategy.build_plan(signal, m15 or [], entry, cfg)
    if not plan["ok"]:
        log_action(user_id, "BOT_SKIPPED", f"{sym}: {plan['why']}")
        emit(user_id, "info", f"Skipped {sym} {d}: {plan['why']}", key=f"plan:{sym}", min_gap=1800)
        return False
    sl, tp = plan["sl"], plan["tp"]

    # 6. size from the REAL stop distance and the broker's contract specs
    risk_pct = settings_row["risk_percent"] * rs["risk_mult"]
    specs = await connector.get_symbol_specs(sym)
    sized = risk_manager.position_size_from_stop(account["balance"], risk_pct, entry, sl, specs) if specs else None
    if sized:
        lots, actual_risk = sized
        intended = account["balance"] * risk_pct / 100
        if actual_risk > intended * 2:
            shadow.record(user_id, signal, cfg, "lot_size", "smallest lot too large")
            log_action(user_id, "BOT_SKIPPED", f"{sym}: smallest lot would risk {actual_risk:.2f}, above 2x the {intended:.2f} limit")
            emit(user_id, "warn", f"Skipped {sym}: the smallest lot would risk {actual_risk:.2f}, more than 2x your {intended:.2f} limit",
                 key=f"risk:{sym}", min_gap=900)
            return False
    else:
        lots = risk_manager.position_size(balance=account["balance"], risk_percent=risk_pct, stop_loss_pips=20, pip_value=10.0)
    lots = round(min(lots, BOT_MAX_LOT), 2)

    result = await connector.open_trade(sym, d, lots, sl=sl, tp=tp)
    if not result.get("success"):
        log_action(user_id, "BOT_ORDER_FAILED", f"{sym}: {result.get('error', 'rejected')}")
        emit(user_id, "error", f"Order for {sym} failed: {result.get('error', 'rejected')}")
        return False

    label = f"{BOT_PREFIX} · {signal.get('setup') or 'Signal'}"
    meta = {"setup": signal.get("setup"), "confidence": conf, "raw_confidence": signal["confidence"],
            "regime": signal.get("regime"), "trend": signal.get("trend_label"), "rr": plan["rr"],
            "risk_dist": plan["risk_dist"], "atr": signal.get("atr"), "reasons": signal.get("reason", [])[:5],
            "warnings": signal.get("warnings", [])[:3], "plan_note": plan["note"], "risk_pct": round(risk_pct, 2),
            "recovery_mode": rs["risk_mult"] < 1, "memory_note": note}
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (user_id, symbol, type, volume, open_price, sl, tp, status, strategy, ticket, meta) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)",
            (user_id, sym, d, lots, result.get("price") or entry, sl, tp, label, result.get("ticket"), json.dumps(meta)))
    log_action(user_id, "BOT_AUTO_TRADE", f"{sym} {d} vol={lots} sl={sl} tp={tp} R:R={plan['rr']} conf={conf}% setup={signal.get('setup')}")
    emit(user_id, "trade", f"Opened {d} {sym} · {lots} lots @ {result.get('price') or entry} · SL {sl} · TP {tp} · {plan['rr']}R · {signal.get('setup')} ({conf}%)")
    alerts.send(user_id, "open", f"🟢 Opened {d} {sym}",
                f"{lots} lots @ {result.get('price') or entry}\nStop {sl} · Target {tp} · {plan['rr']}R\n{signal.get('setup')} ({conf}%)")
    await ws_manager.broadcast({"event": "bot_trade", "data": {"symbol": sym, "type": d}}, user_id)
    return True


# ---------------------------------------------------------------------------
# Stop-bot support: close every trade THIS bot opened for a user
# ---------------------------------------------------------------------------
async def close_bot_trades(user_id: int, reason: str = "bot stopped") -> dict:
    with as_user(user_id):
        return await _close_bot_trades_inner(user_id, reason)


async def _close_bot_trades_inner(user_id: int, reason: str) -> dict:
    """Close all open trades that Auto Mode opened for this user. Manual
    trades are never touched. If MT5 can't be reached, nothing is closed and
    the result says so plainly (the trades stay protected by their SL/TP)."""
    out = {"closed": 0, "already_closed": 0, "pnl": 0.0, "failed": []}
    with get_db() as conn:
        trades = conn.execute(
            f"SELECT * FROM trades WHERE user_id = ? AND status = 'OPEN' AND {BOT_SQL}", (user_id,)).fetchall()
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
            await _finalize_closed(t)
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
            r = _r_now(t, (pos or {}).get("current_price"))
            _set_meta(t["id"], exit_reason="MANUAL", **({"r_multiple": r} if r is not None else {}))
            out["closed"] += 1
            out["pnl"] += profit or 0
            emit(user_id, "trade", f"Closed {t['symbol']} {t['type']} — {reason}" + (f" · P/L {profit:+.2f}" if profit is not None else ""))
        else:
            err = res.get("error", "rejected")
            out["failed"].append({"symbol": t["symbol"], "error": err})
            emit(user_id, "error", f"Could not close {t['symbol']}: {err}")
    out["pnl"] = round(out["pnl"], 2)
    log_action(user_id, "BOT_CLOSE_ALL", f"{reason}: closed={out['closed']} synced={out['already_closed']} failed={len(out['failed'])} pnl={out['pnl']}")
    await ws_manager.broadcast({"event": "trade_closed", "data": {"closed": out["closed"]}}, user_id)
    return out


# ---------------------------------------------------------------------------
# Live monitor snapshot (GET /bot/live)
# ---------------------------------------------------------------------------
async def live_snapshot(user_id: int) -> dict:
    with as_user(user_id):
        return await _live_snapshot_inner(user_id)


async def _live_snapshot_inner(user_id: int) -> dict:
    now = time.time()
    cfg = bot_config.load(user_id)
    with get_db() as conn:
        running_row = conn.execute("SELECT running FROM bot_status WHERE user_id = ?", (user_id,)).fetchone()
        rows = conn.execute(
            f"SELECT * FROM trades WHERE user_id = ? AND status = 'OPEN' AND {BOT_SQL} ORDER BY id DESC", (user_id,)).fetchall()
        stats = conn.execute(
            "SELECT "
            " COALESCE(SUM(CASE WHEN date(opened_at) = date('now') THEN 1 ELSE 0 END), 0) AS opened_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') THEN 1 ELSE 0 END), 0) AS closed_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') THEN COALESCE(profit, 0) ELSE 0 END), 0) AS pnl_today,"
            " COALESCE(SUM(CASE WHEN status = 'CLOSED' AND date(closed_at) = date('now') AND profit > 0 THEN 1 ELSE 0 END), 0) AS wins_today "
            f"FROM trades WHERE user_id = ? AND {BOT_SQL}",
            (user_id,)).fetchone()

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
        m = _meta(t)
        price = pos.get("current_price") if pos else None
        open_trades.append({
            "id": t["id"], "ticket": pos["ticket"] if pos else t["ticket"],
            "symbol": t["symbol"], "type": t["type"], "volume": t["volume"],
            "open_price": t["open_price"], "current_price": price,
            "sl": (pos.get("sl") if pos and pos.get("sl") else t["sl"]),
            "tp": (pos.get("tp") if pos and pos.get("tp") else t["tp"]),
            "profit": profit, "age_min": age_min, "max_hours": cfg["max_hours"],
            "strategy": t["strategy"], "setup": m.get("setup"), "confidence": m.get("confidence"),
            "regime": m.get("regime"), "trend": m.get("trend"), "rr": m.get("rr"),
            "r_now": _r_now(t, price), "breakeven": bool(m.get("be_done")), "trailing": bool(m.get("trailing")),
            "reasons": m.get("reasons") or [],
        })

    last_at, next_at = CYCLE.get("last_at"), CYCLE.get("next_at")
    running = bool(running_row["running"]) if running_row else False
    risk = None
    try:
        rs = await _risk_state(user_id, cfg)
        risk = {"day_pnl": rs["day_pnl"], "day_limit": rs["limit_amount"], "streak": rs["streak"],
                "opened_today": rs["opened_today"], "max_trades_day": cfg["max_trades_day"],
                "blocked": None if rs["ok"] else rs["why"], "recovery_mode": rs["risk_mult"] < 1}
    except Exception:  # noqa: BLE001
        pass
    return {
        "running": running,
        "mode": connector.mode,
        "data_live": live_ok,
        "strategy": BOT_PREFIX,
        "cycle": {
            "state": CYCLE.get("state") if running else "stopped",
            "note": CYCLE.get("note") if running else "Bot is stopped",
            "scanned": CYCLE.get("scanned", 0),
            "best": CYCLE.get("best"),
            "signals": CYCLE.get("signals", []),
            "threshold": cfg["min_confidence"],
            "interval": CHECK_INTERVAL_SECONDS,
            "last_ago": int(now - last_at) if last_at else None,
            "next_in": max(0, int(next_at - now)) if next_at else None,
            "weekend": in_weekend_window(),
        },
        "risk": risk,
        "open_trades": open_trades,
        "stats": {
            "opened_today": stats["opened_today"], "closed_today": stats["closed_today"],
            "wins_today": stats["wins_today"], "pnl_today": round(stats["pnl_today"] or 0, 2),
            "open_pnl": round(open_pnl, 2),
        },
        "events": recent_events(user_id),
        "server_time": now,
    }
