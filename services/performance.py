"""
performance.py — honest statistics from a user's CLOSED trades.

Pure calculation over rows (dicts with profit, symbol, type, strategy, meta,
opened_at, closed_at). Only trades with a recorded profit count. Insights are
observations from the data and are only produced when the sample is big
enough to mean something; they are never predictions.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta


def _meta(t: dict) -> dict:
    try:
        return json.loads(t.get("meta") or "{}")
    except ValueError:
        return {}


def _dt(s):
    try:
        return datetime.strptime(s[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _bucket(rows: list[dict], keyfn) -> list[dict]:
    d: dict = defaultdict(lambda: {"trades": 0, "wins": 0, "pnl": 0.0})
    for t in rows:
        k = keyfn(t)
        if k is None:
            continue
        b = d[k]
        b["trades"] += 1
        b["pnl"] += t["profit"]
        b["wins"] += 1 if t["profit"] > 0 else 0
    out = [{"key": k, "trades": v["trades"], "pnl": round(v["pnl"], 2),
            "win_rate": round(v["wins"] / v["trades"] * 100, 1)} for k, v in d.items()]
    return sorted(out, key=lambda x: x["pnl"], reverse=True)


def label_of(t: dict) -> str:
    s = t.get("strategy") or "Unlabeled"
    return "QUANTIS Adaptive" if s.startswith("QUANTIS Adaptive") else ("Auto Mode (legacy)" if s.startswith("Auto Mode") else s)


def setup_of(t: dict) -> str | None:
    return _meta(t).get("setup") or (t["strategy"].split("· ", 1)[1] if t.get("strategy") and "· " in t["strategy"] else None)


def compute(trades: list[dict]) -> dict:
    closed = [t for t in trades if t.get("status") == "CLOSED" and t.get("profit") is not None]
    closed.sort(key=lambda t: (t.get("closed_at") or "", t.get("id") or 0))
    n = len(closed)
    out: dict = {"closed_trades": n}
    if not n:
        out.update(win_rate=0.0, total_pnl=0.0, expectancy=0.0, payoff_ratio=None, max_drawdown=0.0,
                   equity_curve=[], by_strategy=[], by_setup=[], by_symbol=[], by_hour=[], by_weekday=[],
                   exit_reasons=[], periods={}, insights=[], avg_r=None, longest_win_streak=0, longest_loss_streak=0)
        return out

    wins = [t for t in closed if t["profit"] > 0]
    losses = [t for t in closed if t["profit"] <= 0]
    gross_win = sum(t["profit"] for t in wins)
    gross_loss = abs(sum(t["profit"] for t in losses))
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = -gross_loss / len(losses) if losses else 0.0
    out.update(
        win_rate=round(len(wins) / n * 100, 1),
        total_pnl=round(gross_win - gross_loss, 2),
        avg_win=round(avg_win, 2), avg_loss=round(avg_loss, 2),
        profit_factor=round(gross_win / gross_loss, 2) if gross_loss else (round(gross_win, 2) if gross_win else 0.0),
        payoff_ratio=round(avg_win / abs(avg_loss), 2) if wins and losses and avg_loss else None,
        expectancy=round((gross_win - gross_loss) / n, 2),
        best_trade=round(max(t["profit"] for t in closed), 2), worst_trade=round(min(t["profit"] for t in closed), 2),
    )

    # equity curve + max drawdown (on realised P/L)
    eq, peak, mdd, curve = 0.0, 0.0, 0.0, []
    for t in closed:
        eq += t["profit"]
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
        curve.append({"t": (t.get("closed_at") or "")[:16], "equity": round(eq, 2)})
    out["equity_curve"] = curve[-200:]
    out["max_drawdown"] = round(mdd, 2)

    # streaks
    best_w = best_l = cw = cl = 0
    for t in closed:
        if t["profit"] > 0:
            cw += 1; cl = 0
        else:
            cl += 1; cw = 0
        best_w, best_l = max(best_w, cw), max(best_l, cl)
    out["longest_win_streak"], out["longest_loss_streak"] = best_w, best_l

    # R multiples (only where the bot stored them)
    rs = [(_meta(t).get("r_multiple")) for t in closed]
    rs = [r for r in rs if r is not None]
    out["avg_r"] = round(sum(rs) / len(rs), 2) if rs else None
    out["r_trades"] = len(rs)

    out["by_strategy"] = _bucket(closed, label_of)
    out["by_setup"] = _bucket(closed, setup_of)
    out["by_symbol"] = [{"symbol": b["key"], **{k: v for k, v in b.items() if k != "key"}} for b in _bucket(closed, lambda t: t["symbol"])]
    hours = _bucket(closed, lambda t: (_dt(t.get("opened_at")) or datetime(1970, 1, 1)).hour if _dt(t.get("opened_at")) else None)
    out["by_hour"] = sorted(hours, key=lambda x: x["key"])
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    out["by_weekday"] = _bucket(closed, lambda t: names[_dt(t["opened_at"]).weekday()] if _dt(t.get("opened_at")) else None)
    out["exit_reasons"] = _bucket(closed, lambda t: _meta(t).get("exit_reason") or ("manual/other" if not _meta(t) else None))

    now = datetime.utcnow()
    periods = {}
    for name, days in (("today", 0), ("7d", 7), ("30d", 30)):
        cut = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0) if days == 0 else now - timedelta(days=days)
        rows = [t for t in closed if (_dt(t.get("closed_at")) or datetime(1970, 1, 1)) >= cut]
        periods[name] = {"trades": len(rows), "pnl": round(sum(t["profit"] for t in rows), 2),
                         "wins": sum(1 for t in rows if t["profit"] > 0)}
    out["periods"] = periods
    out["insights"] = insights(closed, out)
    return out


def insights(closed: list[dict], s: dict) -> list[str]:
    """Plain observations, only when the sample supports them."""
    tips: list[str] = []
    n = len(closed)
    if n < 10:
        return [f"Only {n} closed trades so far — patterns become reliable around 30+. Keep logging."]
    if s.get("payoff_ratio") is not None:
        need = 100 - s["win_rate"]
        be = round(need / 100 / (s["win_rate"] / 100) if s["win_rate"] else 99, 2)
        tips.append(f"With a {s['win_rate']:.0f}% win rate you need an average win of at least {be:g}x your average loss to break even; yours is {s['payoff_ratio']:g}x"
                    + (" — you're above it." if s["payoff_ratio"] > be else " — below it, so improve exits or entries."))
    if s["expectancy"] < 0:
        tips.append(f"Expectancy is {s['expectancy']:+.2f} per trade: on average each trade currently costs money. Reduce size until this turns positive.")
    else:
        tips.append(f"Expectancy is {s['expectancy']:+.2f} per trade — positive so far.")
    if s["max_drawdown"] and s["total_pnl"] is not None:
        tips.append(f"Worst peak-to-trough drop in realised P/L: {s['max_drawdown']:.2f}.")
    hours = [h for h in s["by_hour"] if h["trades"] >= 4]
    if len(hours) >= 3:
        worst = min(hours, key=lambda h: h["pnl"])
        if worst["pnl"] < 0:
            tips.append(f"Trades opened around {worst['key']:02d}:00 UTC have lost {abs(worst['pnl']):.2f} over {worst['trades']} trades — consider avoiding that hour.")
    syms = [x for x in s["by_symbol"] if x["trades"] >= 4]
    if syms:
        worst = min(syms, key=lambda x: x["pnl"])
        if worst["pnl"] < 0:
            tips.append(f"{worst['symbol']} is your weakest symbol ({worst['trades']} trades, {worst['pnl']:+.2f}).")
        best = max(syms, key=lambda x: x["pnl"])
        if best["pnl"] > 0 and best["symbol"] != worst["symbol"]:
            tips.append(f"{best['symbol']} is your strongest ({best['trades']} trades, {best['pnl']:+.2f}).")
    ex = {e["key"]: e for e in s["exit_reasons"]}
    stale = [e for k, e in ex.items() if k and k.startswith("stale")]
    if stale and sum(e["trades"] for e in stale) >= 3:
        tips.append("Several trades were closed as 'stale' (no progress): the time-stop is cutting trades that go nowhere, which keeps losses small.")
    hi = [t for t in closed if (_meta(t).get("confidence") or 0) >= 80]
    lo = [t for t in closed if 0 < (_meta(t).get("confidence") or 0) < 80]
    if len(hi) >= 5 and len(lo) >= 5:
        wr_h = sum(1 for t in hi if t["profit"] > 0) / len(hi) * 100
        wr_l = sum(1 for t in lo if t["profit"] > 0) / len(lo) * 100
        tips.append(f"Bot trades at 80%+ confidence won {wr_h:.0f}% vs {wr_l:.0f}% below 80% ({len(hi)} vs {len(lo)} trades).")
    if s["longest_loss_streak"] >= 4:
        tips.append(f"Your longest losing streak was {s['longest_loss_streak']} trades — the bot's streak pause exists for exactly this.")
    return tips
