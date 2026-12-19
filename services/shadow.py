"""Shadow tracker.

Every time the bot skips a setup it still builds the trade it WOULD have taken
(entry, stop, target) and stores it. Later we replay real candles after that
moment to see how the trade would have ended. Grouping by the reason for the
skip shows which rules protect money and which ones cost it — evidence from
the user's own market, instead of guesses.

Simplifications (it is a measuring stick, not a promise): no spread or
slippage, stop assumed first when one candle touches both levels, and trades
still unfinished after 24h are marked to the last price.
"""
from __future__ import annotations

import time

from db.database import get_db
from services import strategy

_SEEN: dict[tuple, float] = {}
DEDUPE_S = 3 * 3600          # the same skip is recorded once per 3 hours
EXPIRE_S = 24 * 3600
MIN_AGE_S = 15 * 60
_LAST_RESOLVE = {"at": 0.0}

LABELS = {
    "below_bar": "Below the confidence bar",
    "memory": "Bot's own track record lowered it",
    "ema200": "Against the H1 200 EMA",
    "h4": "Against the 4-hour trend",
    "session": "Outside London/New York hours",
    "news": "News filter",
    "safety": "Safety net (loss limits, pauses)",
    "limits": "Open-trade limits / correlation",
    "lot_size": "Lot too big for the account",
}


def record(user_id: int, signal: dict, cfg: dict, reason: str, detail: str = "", conf: float | None = None) -> bool:
    """Store the trade the bot would have taken. Never raises."""
    try:
        sym, d = signal["symbol"], signal["direction"]
        if d not in ("BUY", "SELL"):
            return False
        key = (user_id, sym, d, reason)
        now = time.time()
        if now - _SEEN.get(key, 0) < DEDUPE_S:
            return False
        m15, entry = signal.get("_m15"), signal.get("price")
        if not m15 or not entry:
            return False
        plan = strategy.build_plan(signal, m15, entry, cfg)
        if not plan.get("ok"):
            return False
        _SEEN[key] = now
        with get_db() as conn:
            conn.execute(
                "INSERT INTO skipped_setups (user_id, symbol, direction, confidence, setup, reason, detail, entry, sl, tp, rr, created_ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (user_id, sym, d, conf if conf is not None else signal.get("confidence"), signal.get("setup"), reason,
                 (detail or "")[:200], float(entry), float(plan["sl"]), float(plan["tp"]), float(plan["rr"]), now))
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[shadow] record failed: {e}")
        return False


def judge(row: dict, candles: list[dict], now: float | None = None) -> tuple[str, float] | None:
    """How would this skipped trade have ended? -> (outcome, r) or None if still open and fresh."""
    now = now or time.time()
    buy = row["direction"] == "BUY"
    risk = abs(row["entry"] - row["sl"]) or 1e-9
    last_close = None
    for c in candles:
        t = c.get("time", 0)
        if t + 900 <= row["created_ts"]:          # candle finished before the skip
            continue
        hit_sl = c["low"] <= row["sl"] if buy else c["high"] >= row["sl"]
        hit_tp = c["high"] >= row["tp"] if buy else c["low"] <= row["tp"]
        if hit_sl:                                  # stop first when both are touched
            return "SL", -1.0
        if hit_tp:
            return "TP", round(row["rr"] or abs(row["tp"] - row["entry"]) / risk, 2)
        last_close = c["close"]
    if now - row["created_ts"] >= EXPIRE_S and last_close is not None:
        r = ((last_close - row["entry"]) if buy else (row["entry"] - last_close)) / risk
        return "EXPIRED", round(r, 2)
    return None


async def resolve(connector, force: bool = False) -> int:
    """Settle old unresolved rows. Throttled to once every 10 minutes."""
    if not force and time.time() - _LAST_RESOLVE["at"] < 600:
        return 0
    _LAST_RESOLVE["at"] = time.time()
    if connector.mode == "bridge" and not connector.market_available():
        return 0
    with get_db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM skipped_setups WHERE outcome IS NULL AND created_ts < ? ORDER BY id LIMIT 200",
            (time.time() - MIN_AGE_S,)).fetchall()]
    if not rows:
        return 0
    by_sym: dict[str, list] = {}
    done = 0
    for r in rows:
        if r["symbol"] not in by_sym:
            try:
                by_sym[r["symbol"]] = await connector.get_rates(r["symbol"], timeframe="M15", count=220) or []
            except Exception:  # noqa: BLE001
                by_sym[r["symbol"]] = []
        res = judge(r, by_sym[r["symbol"]])
        if res:
            with get_db() as conn:
                conn.execute("UPDATE skipped_setups SET outcome=?, r_result=?, resolved_ts=? WHERE id=?",
                             (res[0], res[1], time.time(), r["id"]))
            done += 1
    return done


def _verdict(n_done: int, total_r: float, avg_r: float) -> str:
    if n_done < 8:
        return "Too few results yet — keep the bot running."
    if avg_r > 0.25:
        return "These skips would have MADE money — this rule may be too strict."
    if avg_r < -0.15:
        return "These skips would have LOST money — the rule is protecting you."
    return "Roughly break-even — no clear verdict."


def summary(user_id: int, days: int = 14) -> dict:
    since = time.time() - days * 86400
    with get_db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM skipped_setups WHERE user_id = ? AND created_ts >= ? ORDER BY id DESC", (user_id, since)).fetchall()]
    groups: dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(r["reason"], {"reason": r["reason"], "label": LABELS.get(r["reason"], r["reason"]),
                                            "skipped": 0, "resolved": 0, "wins": 0, "losses": 0, "total_r": 0.0})
        g["skipped"] += 1
        if r["outcome"]:
            g["resolved"] += 1
            g["total_r"] += r["r_result"] or 0
            if (r["r_result"] or 0) > 0:
                g["wins"] += 1
            elif (r["r_result"] or 0) < 0:
                g["losses"] += 1
    out = []
    for g in groups.values():
        n = g["resolved"]
        g["total_r"] = round(g["total_r"], 2)
        g["avg_r"] = round(g["total_r"] / n, 2) if n else None
        g["win_rate"] = round(g["wins"] / n * 100) if n else None
        g["verdict"] = _verdict(n, g["total_r"], g["total_r"] / n) if n else "Waiting for prices to play out."
        out.append(g)
    out.sort(key=lambda g: g["skipped"], reverse=True)
    recent = [{"symbol": r["symbol"], "direction": r["direction"], "confidence": r["confidence"], "setup": r["setup"],
               "reason": LABELS.get(r["reason"], r["reason"]), "outcome": r["outcome"], "r": r["r_result"],
               "ts": r["created_ts"]} for r in rows[:25]]
    return {"days": days, "total": len(rows), "resolved": sum(1 for r in rows if r["outcome"]), "groups": out, "recent": recent}
