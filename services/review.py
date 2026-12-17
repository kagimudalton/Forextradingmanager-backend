"""
review.py — a periodic review of the user's own trades, with tuning suggestions.

Suggestions are rule-based and only appear when the sample is big enough. Each
one that changes a setting carries the exact change; nothing is applied until
the user presses Apply.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from services import performance


def _meta(t):
    try:
        return json.loads(t.get("meta") or "{}")
    except ValueError:
        return {}


def _dt(s):
    try:
        return datetime.strptime((s or "")[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def window(trades: list[dict], period: str) -> list[dict]:
    days = {"day": 1, "week": 7, "month": 30}.get(period, 7)
    cut = datetime.utcnow() - timedelta(days=days)
    return [t for t in trades if t.get("status") == "CLOSED" and t.get("profit") is not None
            and (_dt(t.get("closed_at")) or datetime(1970, 1, 1)) >= cut]


def _wr(rows):
    return sum(1 for t in rows if t["profit"] > 0) / len(rows) * 100 if rows else 0.0


def suggestions(rows: list[dict], cfg: dict) -> list[dict]:
    """rows: closed BOT trades in the window."""
    out: list[dict] = []
    n = len(rows)
    if n < 8:
        return [{"id": "sample", "title": "Not enough trades to tune yet",
                 "why": f"{n} bot trades in this period. Suggestions start at 8 — changing settings on a handful of trades mostly chases luck.",
                 "apply": None}]
    perf = performance.compute(rows)
    hi = [t for t in rows if (_meta(t).get("confidence") or 0) >= 80]
    lo = [t for t in rows if 0 < (_meta(t).get("confidence") or 0) < 80]
    if len(hi) >= 5 and len(lo) >= 5 and _wr(hi) - _wr(lo) >= 15 and perf["expectancy"] < 0:
        new = min(95, cfg["min_confidence"] + 4)
        out.append({"id": "conf", "title": f"Raise minimum confidence to {new}%",
                    "why": f"Trades at 80%+ won {_wr(hi):.0f}% vs {_wr(lo):.0f}% below, and the period lost money. A higher bar trades less but better.",
                    "apply": {"min_confidence": new}})
    mt = [t for t in rows if (_meta(t).get("exit_reason") or "").startswith("max time")]
    if len(mt) >= 3 and sum(t["profit"] for t in mt) < 0:
        new = max(1.0, round(cfg["max_hours"] - 1.5, 1))
        out.append({"id": "hours", "title": f"Shorten the maximum trade time to {new:g}h",
                    "why": f"{len(mt)} trades ran to the time limit and lost {abs(sum(t['profit'] for t in mt)):.2f} in total — they were going nowhere.",
                    "apply": {"max_hours": new}})
    if perf["longest_loss_streak"] >= 4 or (perf["max_drawdown"] and perf["total_pnl"] < 0 and perf["max_drawdown"] > abs(perf["total_pnl"]) * 1.5):
        new = max(0.5, round(cfg["daily_loss_pct"] - 0.5, 1))
        if new < cfg["daily_loss_pct"]:
            out.append({"id": "dayloss", "title": f"Tighten the daily loss limit to {new:g}%",
                        "why": f"Longest losing streak {perf['longest_loss_streak']}, worst drop {perf['max_drawdown']:.2f}. A tighter limit ends a bad day sooner.",
                        "apply": {"daily_loss_pct": new}})
    rf = [t for t in rows if "Range" in (t.get("strategy") or "")]
    if cfg.get("trade_ranges") and len(rf) >= 4 and sum(t["profit"] for t in rf) < 0:
        out.append({"id": "ranges", "title": "Turn off sideways-market trading",
                    "why": f"Range trades lost {abs(sum(t['profit'] for t in rf)):.2f} over {len(rf)} trades.",
                    "apply": {"trade_ranges": False}})
    if perf["win_rate"] < 35 and perf["payoff_ratio"] and perf["payoff_ratio"] >= 2 and n >= 12:
        new = max(1.2, round(cfg["rr_target"] - 0.3, 1))
        if new < cfg["rr_target"]:
            out.append({"id": "rr_down", "title": f"Aim for a closer target ({new:g}R)",
                        "why": f"Only {perf['win_rate']:.0f}% of trades reach their target. A slightly closer target is hit more often.",
                        "apply": {"rr_target": new}})
    elif perf["win_rate"] > 58 and perf["payoff_ratio"] and perf["payoff_ratio"] < 0.9 and n >= 12:
        new = min(4.0, round(cfg["rr_target"] + 0.3, 1))
        if new > cfg["rr_target"]:
            out.append({"id": "rr_up", "title": f"Aim for a further target ({new:g}R)",
                        "why": f"You win {perf['win_rate']:.0f}% but wins are smaller than losses ({perf['payoff_ratio']}x). Letting winners run a bit further fixes the balance.",
                        "apply": {"rr_target": new}})
    # advice that is not a setting
    for x in perf["by_symbol"]:
        if x["trades"] >= 5 and x["pnl"] < 0 and x["win_rate"] < 35:
            out.append({"id": f"sym_{x['symbol']}", "title": f"Be careful with {x['symbol']}",
                        "why": f"{x['trades']} trades, {x['win_rate']:.0f}% won, net {x['pnl']:+.2f}. Consider skipping it for now (the bot already lowers its confidence there).",
                        "apply": None})
            break
    hrs = [h for h in perf["by_hour"] if h["trades"] >= 4 and h["pnl"] < 0]
    if hrs:
        w = min(hrs, key=lambda h: h["pnl"])
        out.append({"id": "hour", "title": f"Trades around {w['key']:02d}:00 UTC are losing",
                    "why": f"{w['trades']} trades, net {w['pnl']:+.2f}. Not changeable as a setting yet — keep an eye on it.", "apply": None})
    if not out:
        out.append({"id": "ok", "title": "No changes suggested",
                    "why": "Nothing in this period points to a clear, repeatable problem. Leave the settings alone and keep collecting trades.", "apply": None})
    return out


def facts(period: str, all_rows: list[dict], bot_rows: list[dict]) -> dict:
    perf = performance.compute(all_rows)
    return {"period": period, "trades": perf["closed_trades"], "net": perf["total_pnl"], "win_rate": perf["win_rate"],
            "expectancy": perf["expectancy"], "max_drawdown": perf["max_drawdown"], "avg_r": perf["avg_r"],
            "best_symbols": perf["by_symbol"][:2], "worst_symbols": perf["by_symbol"][-2:] if len(perf["by_symbol"]) > 2 else [],
            "exits": perf["exit_reasons"][:4], "insights": perf["insights"][:4], "bot_trades": len(bot_rows)}


def summary_text(f: dict) -> str:
    if not f["trades"]:
        return f"No closed trades in the last {f['period']}. Nothing to review yet — the bot only trades when a setup is clean."
    word = {"day": "today's 24 hours", "week": "the past week", "month": "the past 30 days"}.get(f["period"], "this period")
    tone = "made money" if f["net"] > 0 else "lost money" if f["net"] < 0 else "finished flat"
    t = (f"Over {word} you closed {f['trades']} trades and {tone} ({f['net']:+.2f}), winning {f['win_rate']:.0f}% of them. "
         f"On average each trade returned {f['expectancy']:+.2f}")
    t += f" ({f['avg_r']:+.2f}R)." if f.get("avg_r") is not None else "."
    if f["max_drawdown"]:
        t += f" The deepest dip in realised profit was {f['max_drawdown']:.2f}."
    if f["best_symbols"] and f["best_symbols"][0]["pnl"] > 0:
        b = f["best_symbols"][0]
        t += f" Best symbol: {b['symbol']} ({b['pnl']:+.2f})."
    w = [x for x in f["worst_symbols"] if x["pnl"] < 0]
    if w:
        t += f" Weakest: {w[-1]['symbol']} ({w[-1]['pnl']:+.2f})."
    t += " A short period is mostly noise — look at the trend across weeks, not one day."
    return t
