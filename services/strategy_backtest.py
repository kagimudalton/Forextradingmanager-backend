"""
strategy_backtest.py — replays the live QUANTIS Adaptive logic on historical candles.

It calls the SAME code the bot uses (strategy.analyze + strategy.build_plan) bar by
bar, then manages each simulated trade the way the engine does: break-even,
ATR trailing stop, stale/max-time exits, weekend close, the daily loss limit, loss
streak pause, symbol cooldown and recovery sizing.

Honest limits (shown to the user with every result):
  * Orders fill at the next bar's open, plus a typical spread. Real fills differ.
  * When a bar touches both stop and target, the stop is assumed hit first.
  * No news filter (there is no historical calendar) and no minimum-lot effects:
    risk is exactly risk_pct of the balance per trade.
  * Past results never promise future ones.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

from services import bot_config, performance, strategy

# typical all-in spread in PRICE units (used as an entry cost); rough on purpose
SPREADS = {"EURUSD": 0.00012, "GBPUSD": 0.00015, "USDJPY": 0.015, "XAUUSD": 0.30, "NAS100": 1.5, "BTCUSD": 25.0}
M15_H = 0.25
WARMUP = 130


def _fmt(ts: int) -> str:
    return datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _in_weekend(d: datetime) -> bool:
    wd, h = d.weekday(), d.hour
    return (wd == 4 and h >= 19) or wd == 5 or (wd == 6 and h < 22)


def _in_session(symbol: str, d: datetime) -> bool:
    return True if symbol.upper().startswith("BTC") else 7 <= d.hour < 20


def simulate(symbol: str, m15: List[Dict], h1: List[Dict], h4: List[Dict], cfg: Optional[dict] = None,
             balance: float = 1000.0, risk_pct: float = 1.0, spread: Optional[float] = None,
             m5: Optional[List[Dict]] = None) -> dict:
    cfg = {**bot_config.DEFAULTS, **(cfg or {})}
    spread = SPREADS.get(symbol.upper(), 0.0) if spread is None else spread
    n = len(m15)
    if n < WARMUP + 50:
        return {"symbol": symbol, "error": f"Only {n} candles — need at least {WARMUP + 50} to test."}

    m5 = m5 or []
    h1i = h4i = m5i = 0                                    # pointers: completed higher-timeframe candles
    trades: List[dict] = []
    pos = None
    bal = start = float(balance)
    day = {"date": None, "pnl_r": 0.0, "opened": 0, "streak": 0, "pause_until": -1, "done": False, "lost_today": False}
    cooldown_until = -1                              # bar index
    limit_r = cfg["daily_loss_pct"] / max(risk_pct, 0.01)

    def close(j: int, price: float, reason: str):
        nonlocal pos, bal, cooldown_until
        sgn = 1 if pos["d"] == "BUY" else -1
        r = sgn * (price - pos["entry"]) / pos["rd"]
        pnl = r * pos["risk_cash"]
        bal += pnl
        trades.append({"symbol": symbol, "type": pos["d"], "status": "CLOSED", "profit": round(pnl, 2), "r": round(r, 2),
                       "strategy": f"QUANTIS Adaptive · {pos['setup']}", "confidence": pos["conf"], "reason": reason,
                       "opened_at": _fmt(m15[pos["i"]]["time"]), "closed_at": _fmt(m15[j]["time"]),
                       "meta": {"setup": pos["setup"], "confidence": pos["conf"], "exit_reason": reason, "r_multiple": round(r, 2)}})
        day["pnl_r"] += r
        if r < 0:
            day["streak"] += 1
            day["lost_today"] = True
            cooldown_until = j + int(cfg["symbol_cooldown_h"] / M15_H)
            if day["streak"] >= cfg["loss_streak_pause"]:
                if day["streak"] >= cfg["loss_streak_pause"] + 2:
                    day["done"] = True
                day["pause_until"] = j + int(cfg["pause_minutes"] / 15)
        else:
            day["streak"] = 0
        pos = None
        return cooldown_until

    for j in range(WARMUP, n - 1):
        bar = m15[j]
        dt = datetime.utcfromtimestamp(bar["time"])
        ds = dt.strftime("%Y-%m-%d")
        if day["date"] != ds:
            day.update(date=ds, pnl_r=0.0, opened=0, streak=0, pause_until=-1, done=False, lost_today=False)

        # ---- manage the open trade on this bar (it was opened at an earlier bar's open) ----
        if pos and j >= pos["i"]:
            sgn = 1 if pos["d"] == "BUY" else -1
            sl, tp = pos["sl"], pos["tp"]
            hit = None
            if (sgn == 1 and bar["open"] <= sl) or (sgn == -1 and bar["open"] >= sl):
                hit = (bar["open"], "SL")                       # gapped through the stop
            elif (sgn == 1 and bar["low"] <= sl) or (sgn == -1 and bar["high"] >= sl):
                hit = (sl, "SL" if not pos["be"] else "SL (break-even/trail)")
            elif (sgn == 1 and bar["high"] >= tp) or (sgn == -1 and bar["low"] <= tp):
                hit = (tp, "TP")
            if hit:
                close(j, hit[0], hit[1])
            else:
                age_h = (j - pos["i"]) * M15_H
                price = bar["close"]
                r_now = sgn * (price - pos["entry"]) / pos["rd"]
                if _in_weekend(dt):
                    close(j, price, "weekend close")
                elif age_h >= cfg["max_hours"]:
                    close(j, price, "max time")
                elif age_h >= cfg["stale_hours"] and r_now < 0.3:
                    close(j, price, "stale (no progress)")
                else:
                    if cfg["breakeven"] and not pos["be"] and r_now >= cfg["breakeven_at_r"]:
                        be = pos["entry"] + sgn * 0.1 * pos["rd"]
                        if (be > pos["sl"]) if sgn == 1 else (be < pos["sl"]):
                            pos["sl"] = be
                        pos["be"] = True
                    if cfg["trailing"] and r_now >= cfg["trail_start_r"]:
                        a = strategy.atr(m15[max(0, j - 39):j + 1])
                        if a:
                            cand = price - sgn * cfg["trail_atr_mult"] * a
                            floor = pos["entry"] + sgn * 0.1 * pos["rd"]
                            cand = max(cand, floor) if sgn == 1 else min(cand, floor)
                            if (cand > pos["sl"] + 0.15 * a) if sgn == 1 else (cand < pos["sl"] - 0.15 * a):
                                pos["sl"] = cand
                                pos["trail"] = True
            continue

        if pos:
            continue

        # ---- look for a new trade at the close of bar j (fill next bar open) ----
        if day["done"] or j < day["pause_until"] or j < cooldown_until or day["opened"] >= cfg["max_trades_day"]:
            continue
        if day["pnl_r"] <= -limit_r:
            continue
        if _in_weekend(dt) or (cfg["sessions_only"] and not _in_session(symbol, dt)):
            continue
        end_t = bar["time"] + 900
        while h1i < len(h1) and h1[h1i]["time"] + 3600 <= end_t:
            h1i += 1
        while h4i < len(h4) and h4[h4i]["time"] + 14400 <= end_t:
            h4i += 1
        while m5i < len(m5) and m5[m5i]["time"] + 300 <= end_t:
            m5i += 1
        if h1i < 70:
            continue
        sig = strategy.analyze(symbol, m15[max(0, j - 159):j + 1], h1[max(0, h1i - 260):h1i],
                               allow_range=cfg["trade_ranges"], h4=h4[max(0, h4i - 120):h4i], m5=m5[max(0, m5i - 80):m5i] if m5i >= 40 else None)
        if sig.get("direction") not in ("BUY", "SELL") or sig["confidence"] < cfg["min_confidence"]:
            continue
        if cfg["ema200_filter"] and sig.get("ema200_aligned") is False:
            continue
        if cfg["h4_filter"] and sig.get("h4_aligned") is False:
            continue
        nxt = m15[j + 1]
        d = sig["direction"]
        entry = nxt["open"] + (spread if d == "BUY" else -spread)
        plan = strategy.build_plan(sig, m15[max(0, j - 159):j + 1], entry, cfg)
        if not plan.get("ok"):
            continue
        mult = cfg["recovery_risk"] if day["lost_today"] else 1.0
        pos = {"d": d, "i": j + 1, "entry": entry, "sl": plan["sl"], "tp": plan["tp"], "rd": plan["risk_dist"],
               "setup": sig.get("setup") or "—", "conf": sig["confidence"], "be": False, "trail": False,
               "risk_cash": bal * risk_pct / 100 * mult}
        day["opened"] += 1

    if pos:                                        # still open at the end of the data
        close(n - 1, m15[-1]["close"], "end of data")

    rows = [{"id": i, **t, "meta": __import__("json").dumps(t["meta"])} for i, t in enumerate(trades)]
    perf = performance.compute(rows)
    r_list = [t["r"] for t in trades]
    out = {
        "symbol": symbol, "bars": n, "from": _fmt(m15[0]["time"]), "to": _fmt(m15[-1]["time"]),
        "days": round((m15[-1]["time"] - m15[0]["time"]) / 86400, 1),
        "starting_balance": start, "ending_balance": round(bal, 2), "risk_pct": risk_pct, "spread_used": spread,
        "trades": len(trades), "wins": sum(1 for r in r_list if r > 0),
        "total_r": round(sum(r_list), 2), "avg_r": round(sum(r_list) / len(r_list), 2) if r_list else None,
        "win_rate": perf["win_rate"], "profit_factor": perf.get("profit_factor"), "expectancy_money": perf["expectancy"],
        "max_drawdown_money": perf["max_drawdown"], "net_pct": round((bal - start) / start * 100, 2),
        "equity_curve": perf["equity_curve"], "by_setup": perf["by_setup"], "by_hour": perf["by_hour"],
        "exit_reasons": perf["exit_reasons"], "longest_loss_streak": perf["longest_loss_streak"],
        "trade_list": [{k: t[k] for k in ("type", "strategy", "confidence", "opened_at", "closed_at", "r", "profit", "reason")} for t in trades[-60:]],
    }
    out["verdict"] = verdict(out)
    return out


def verdict(o: dict) -> dict:
    """Plain-language reading with sample-size honesty."""
    n = o["trades"]
    if n == 0:
        return {"level": "none", "text": "The strategy found no trades in this period with your current settings. That can mean it is very selective, or this stretch of market had no clean setups."}
    if n < 30:
        return {"level": "thin", "text": f"Only {n} trades — far too few to judge. Test more days or more symbols before trusting any number here."}
    exp = o["avg_r"] or 0
    if exp > 0.1 and (o["profit_factor"] or 0) >= 1.2:
        return {"level": "promising", "text": f"Positive on this data: {exp:+.2f}R per trade over {n} trades. Promising, but this is past data — confirm on demo before risking real money."}
    if exp > 0:
        return {"level": "marginal", "text": f"Barely positive ({exp:+.2f}R per trade). Costs and slippage in real trading could erase this."}
    return {"level": "weak", "text": f"Negative on this data ({exp:+.2f}R per trade over {n} trades). Do not trade this live; tune on demo or change the settings first."}


def combine(results: List[dict]) -> dict:
    """Merge per-symbol results into one summary (each symbol was simulated on its own)."""
    ok = [r for r in results if "error" not in r]
    if not ok:
        return {"error": results[0].get("error") if results else "No data"}
    all_trades = sorted((t for r in ok for t in r["trade_list"]), key=lambda t: t["closed_at"])
    n = sum(r["trades"] for r in ok)
    rs = sum(r["total_r"] for r in ok)
    return {"symbols": [r["symbol"] for r in ok], "trades": n, "total_r": round(rs, 2),
            "avg_r": round(rs / n, 2) if n else None, "wins": sum(r["wins"] for r in ok),
            "win_rate": round(sum(r["wins"] for r in ok) / n * 100, 1) if n else 0.0,
            "avg_net_pct": round(sum(r["net_pct"] for r in ok) / len(ok), 2),
            "worst_drawdown_money": max(r["max_drawdown_money"] for r in ok),
            "verdict": verdict({"trades": n, "avg_r": round(rs / n, 2) if n else None,
                                "profit_factor": min((r["profit_factor"] or 0) for r in ok) if n else 0}),
            "recent_trades": all_trades[-40:]}
