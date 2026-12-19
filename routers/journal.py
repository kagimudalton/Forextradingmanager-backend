from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from services.security import get_current_user
from db.database import get_db

router = APIRouter(tags=["journal"])


def _auth(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)


class JournalUpdate(BaseModel):
    strategy: str | None = None
    notes: str | None = None
    emotion: str | None = None


@router.patch("/journal/{trade_id}")
def update_journal(trade_id: int, payload: JournalUpdate, user=Depends(_auth)):
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM trades WHERE id = ? AND user_id = ?", (trade_id, user["id"])
        ).fetchone()
        if not existing:
            raise HTTPException(404, "Trade not found")

        conn.execute(
            "UPDATE trades SET "
            "strategy = COALESCE(?, strategy), "
            "notes = COALESCE(?, notes), "
            "emotion = COALESCE(?, emotion) "
            "WHERE id = ? AND user_id = ?",
            (payload.strategy, payload.notes, payload.emotion, trade_id, user["id"]),
        )
    return {"ok": True}


@router.get("/journal/stats")
def journal_stats(user=Depends(_auth)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, symbol, type, profit, sl, tp, open_price, strategy, status, meta, opened_at, closed_at "
            "FROM trades WHERE user_id = ? AND status = 'CLOSED' AND profit IS NOT NULL",
            (user["id"],),
        ).fetchall()

    trades = [dict(r) for r in rows]
    if not trades:
        return {
            "total_journaled": 0, "win_rate": 0, "avg_rr": None, "best_strategy": None,
            "best_session": None, "worst_session": None, "by_strategy": [],
            "insights": ["No closed trades yet — your journal insights will appear here."],
            "expectancy": 0, "max_drawdown": 0, "avg_r": None,
        }

    wins = [t for t in trades if t["profit"] > 0]
    win_rate = round(len(wins) / len(trades) * 100, 1)

    rrs = []
    for t in trades:
        if t["sl"] and t["tp"] and t["open_price"]:
            risk_d = abs(t["open_price"] - t["sl"])
            reward_d = abs(t["tp"] - t["open_price"])
            if risk_d > 0:
                rrs.append(reward_d / risk_d)
    avg_rr = round(sum(rrs) / len(rrs), 2) if rrs else None

    by_strategy: dict[str, dict] = {}
    for t in trades:
        key = t["strategy"] or "Unlabeled"
        s = by_strategy.setdefault(key, {"strategy": key, "trades": 0, "pnl": 0.0, "wins": 0})
        s["trades"] += 1
        s["pnl"] += t["profit"]
        if t["profit"] > 0:
            s["wins"] += 1
    for s in by_strategy.values():
        s["pnl"] = round(s["pnl"], 2)
        s["win_rate"] = round(s["wins"] / s["trades"] * 100, 1)
    best_strategy = max(by_strategy.values(), key=lambda s: s["pnl"])["strategy"] if by_strategy else None

    by_session: dict[str, float] = {}
    for t in trades:
        day = (t["closed_at"] or t["opened_at"] or "")[:10]
        by_session[day] = by_session.get(day, 0.0) + t["profit"]
    best_session = max(by_session, key=by_session.get) if by_session else None
    worst_session = min(by_session, key=by_session.get) if by_session else None

    from services import performance
    perf = performance.compute(trades)
    return {
        "insights": perf["insights"], "expectancy": perf["expectancy"], "max_drawdown": perf["max_drawdown"],
        "avg_r": perf["avg_r"], "by_setup": perf["by_setup"], "by_hour": perf["by_hour"],
        "total_journaled": len(trades),
        "win_rate": win_rate,
        "avg_rr": avg_rr,
        "best_strategy": best_strategy,
        "best_session": best_session,
        "worst_session": worst_session,
        "by_strategy": sorted(by_strategy.values(), key=lambda s: s["pnl"], reverse=True),
    }


@router.get("/journal/sources")
async def journal_sources(days: int = 30, user=Depends(_auth)):
    """Bot trades vs trades you placed yourself in MT5, from the broker's own history."""
    import time
    from datetime import datetime
    from services.mt5_connector import connector
    from services import shadow
    days = min(max(days, 1), 90)
    try:
        deals = await connector.get_history(days)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Could not read MT5 history: {e}")
    with get_db() as conn:
        bot_tix = {r["ticket"] for r in conn.execute(
            "SELECT ticket FROM trades WHERE user_id = ? AND ticket IS NOT NULL AND strategy LIKE 'QUANTIS Adaptive%'", (user["id"],)).fetchall()}
        skipped = [dict(r) for r in conn.execute(
            "SELECT symbol, direction, reason, created_ts FROM skipped_setups WHERE user_id = ? AND created_ts >= ?",
            (user["id"], time.time() - (days + 2) * 86400)).fetchall()]
    pos: dict = {}
    for d in deals:
        key = d.get("position") or d.get("ticket")
        p = pos.setdefault(key, {"symbol": d.get("symbol"), "type": d.get("type"), "profit": 0.0, "closed_at": d.get("closed_at")})
        p["profit"] += d.get("profit") or 0
        p["closed_at"] = d.get("closed_at") or p["closed_at"]
        pos[key] = p
    groups = {"bot": {"trades": 0, "wins": 0, "net": 0.0}, "manual": {"trades": 0, "wins": 0, "net": 0.0}}
    manual = []
    for key, p in pos.items():
        g = groups["bot" if key in bot_tix else "manual"]
        g["trades"] += 1; g["net"] += p["profit"]; g["wins"] += 1 if p["profit"] > 0 else 0
        if key not in bot_tix:
            try:
                ts = datetime.fromisoformat(p["closed_at"]).timestamp()
            except Exception:  # noqa: BLE001
                ts = None
            hint = None
            if ts:
                for sk in skipped:
                    if sk["symbol"] == p["symbol"] and sk["direction"] == p["type"] and ts - 86400 <= sk["created_ts"] <= ts + 3600:
                        hint = shadow.LABELS.get(sk["reason"], sk["reason"]); break
            manual.append({"symbol": p["symbol"], "type": p["type"], "profit": round(p["profit"], 2), "closed_at": p["closed_at"], "bot_skipped": hint})
    out = {}
    for k, g in groups.items():
        out[k] = {"trades": g["trades"], "wins": g["wins"], "net": round(g["net"], 2),
                  "win_rate": round(g["wins"] / g["trades"] * 100) if g["trades"] else None,
                  "avg": round(g["net"] / g["trades"], 2) if g["trades"] else None}
    manual.sort(key=lambda m: m["closed_at"] or "", reverse=True)
    return {"days": days, **out, "manual_recent": manual[:15]}
