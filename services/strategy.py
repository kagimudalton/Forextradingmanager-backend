"""
strategy.py — QUANTIS Adaptive: the bot's decision engine.

Replaces the old "EMA8 vs EMA21 + RSI" score with a multi-timeframe read of
the market:

  1. Higher-timeframe (H1) TREND  — UPTREND / DOWNTREND / SIDEWAYS (EMA21 vs
     EMA50, slope, ADX strength).
  2. Market REGIME on the entry timeframe (M15) — TRENDING / TRANSITION /
     RANGING / VOLATILE (ADX and ATR vs its own average).
  3. Three named setups, each scored separately:
        "Trend Pullback"    buy dips / sell rallies back to the M15 EMA21 *in
                            the direction of the H1 trend*, once price resumes.
        "Breakout Momentum" a strong-bodied close through the 20-bar high/low
                            with rising ADX, in the direction of the H1 trend.
        "Range Fade"        (opt-in) fade the edge of a clear range.
  4. KEY LEVELS — nearest swing support/resistance. A trade needs room to
     reach its target; if a level sits in the way, the plan shrinks the target
     or the trade is skipped.
  5. A TRADE PLAN — stop beyond market structure (bounded by ATR), target from
     a reward:risk ratio, trimmed to sit before the next level.

Everything returns plain dicts with human-readable `reason` / `warnings`, so
the dashboard, journal and AI analyst can explain *why* the bot acted.

Pure calculation (no I/O) except `analyze_symbol`, which fetches candles.
None of this is a promise of profit — it is a rule set that must be judged on
results (see the performance memory in bot_engine and the reports).
"""
from __future__ import annotations

from typing import Dict, List, Optional

STRATEGY_NAME = "QUANTIS Adaptive"
SETUPS = ("Trend Pullback", "Breakout Momentum", "Range Fade")
WATCHLIST = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "NAS100", "BTCUSD"]


# ---------------------------------------------------------------------------
# Indicators
# ---------------------------------------------------------------------------
def ema(values: List[float], period: int) -> List[float]:
    out, k, prev = [], 2 / (period + 1), None
    for v in values:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def rsi_series(values: List[float], period: int = 14) -> List[float]:
    """Wilder RSI for every bar (50.0 until there is enough data)."""
    n = len(values)
    out = [50.0] * n
    if n <= period:
        return out
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, n)]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, n)]
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    for i in range(period, n):
        if i > period:
            ag = (ag * (period - 1) + gains[i - 1]) / period
            al = (al * (period - 1) + losses[i - 1]) / period
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def true_ranges(c: List[Dict]) -> List[float]:
    return [max(c[i]["high"] - c[i]["low"], abs(c[i]["high"] - c[i - 1]["close"]),
                abs(c[i]["low"] - c[i - 1]["close"])) for i in range(1, len(c))]


def atr(c: List[Dict], period: int = 14) -> float:
    trs = true_ranges(c)
    if not trs:
        return 0.0
    w = trs[-period:]
    return sum(w) / len(w)


def adx(c: List[Dict], period: int = 14) -> Dict[str, float]:
    """Wilder ADX with +DI/-DI. Returns zeros if there isn't enough data."""
    n = len(c)
    if n < period * 2 + 2:
        return {"adx": 0.0, "plus_di": 0.0, "minus_di": 0.0, "adx_prev": 0.0}
    pdm, mdm, tr = [], [], []
    for i in range(1, n):
        up = c[i]["high"] - c[i - 1]["high"]
        dn = c[i - 1]["low"] - c[i]["low"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(c[i]["high"] - c[i]["low"], abs(c[i]["high"] - c[i - 1]["close"]),
                      abs(c[i]["low"] - c[i - 1]["close"])))
    s_tr, s_p, s_m = sum(tr[:period]), sum(pdm[:period]), sum(mdm[:period])
    dxs = []
    pdi = mdi = 0.0
    for i in range(period, len(tr) + 1):
        if i > period:
            s_tr = s_tr - s_tr / period + tr[i - 1]
            s_p = s_p - s_p / period + pdm[i - 1]
            s_m = s_m - s_m / period + mdm[i - 1]
        pdi = 100 * s_p / s_tr if s_tr else 0.0
        mdi = 100 * s_m / s_tr if s_tr else 0.0
        dxs.append(100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0)
    if len(dxs) < period:
        return {"adx": 0.0, "plus_di": pdi, "minus_di": mdi, "adx_prev": 0.0}
    a = sum(dxs[:period]) / period
    hist = [a]
    for d in dxs[period:]:
        a = (a * (period - 1) + d) / period
        hist.append(a)
    prev = hist[-4] if len(hist) >= 4 else hist[0]
    return {"adx": round(hist[-1], 2), "plus_di": round(pdi, 2), "minus_di": round(mdi, 2), "adx_prev": round(prev, 2)}


def swing_levels(c: List[Dict], lookback: int = 3) -> Dict[str, List[float]]:
    """Pivot highs/lows (a bar higher/lower than `lookback` bars either side)."""
    highs, lows = [], []
    for i in range(lookback, len(c) - lookback):
        h, l = c[i]["high"], c[i]["low"]
        if all(h >= c[j]["high"] for j in range(i - lookback, i + lookback + 1)):
            highs.append(h)
        if all(l <= c[j]["low"] for j in range(i - lookback, i + lookback + 1)):
            lows.append(l)
    return {"highs": highs, "lows": lows}


def nearest_levels(price: float, *candle_sets: List[Dict]) -> Dict[str, Optional[float]]:
    res, sup = [], []
    for cs in candle_sets:
        lv = swing_levels(cs)
        res += [h for h in lv["highs"] if h > price]
        sup += [l for l in lv["lows"] if l < price]
    return {"resistance": min(res) if res else None, "support": max(sup) if sup else None}



# ---------------------------------------------------------------------------
# Fibonacci retracement of the latest swing leg
# ---------------------------------------------------------------------------
FIB_RATIOS = (0.236, 0.382, 0.5, 0.618, 0.786)


def fib_levels(c: List[Dict], direction: Optional[str] = None, window: int = 90, min_leg_atr: float = 2.5) -> Optional[Dict]:
    """Retracement levels of the most recent swing leg.

    direction "BUY" -> up-leg (swing low then swing high), levels are pullback
    zones below the high. "SELL" -> down-leg. None -> whichever leg is latest.
    Returns None when there is no leg big enough to mean anything."""
    w = c[-window:]
    if len(w) < 30:
        return None
    a = atr(w, 14) or 0
    hi_i = max(range(len(w)), key=lambda i: w[i]["high"])
    lo_i = min(range(len(w)), key=lambda i: w[i]["low"])
    hi, lo = w[hi_i]["high"], w[lo_i]["low"]
    up_leg = lo_i < hi_i                                  # low came first -> up-leg
    if direction == "BUY" and not up_leg:
        # use the best up-leg that ends at the highest high AFTER the lowest low before it
        seg = w[:hi_i + 1]
        if len(seg) < 10:
            return None
        lo_i = min(range(len(seg)), key=lambda i: seg[i]["low"]); lo = seg[lo_i]["low"]; up_leg = True
    elif direction == "SELL" and up_leg:
        seg = w[:lo_i + 1]
        if len(seg) < 10:
            return None
        hi_i = max(range(len(seg)), key=lambda i: seg[i]["high"]); hi = seg[hi_i]["high"]; up_leg = False
    leg = hi - lo
    if leg <= 0 or (a and leg < min_leg_atr * a):
        return None
    sign = -1 if up_leg else 1
    start, end = (lo, hi) if up_leg else (hi, lo)
    levels = {str(r): round(end + sign * leg * r, 8) for r in FIB_RATIOS}
    ext = {"1.272": round(end - sign * leg * 0.272, 8), "1.618": round(end - sign * leg * 0.618, 8)}
    return {"direction": "UP" if up_leg else "DOWN", "high": hi, "low": lo, "levels": levels, "extensions": ext}


def fib_position(price: float, fib: Optional[Dict]) -> Optional[float]:
    """How deep price has retraced into the leg (0 = at the extreme, 1 = full retrace)."""
    if not fib:
        return None
    leg = fib["high"] - fib["low"]
    return (fib["high"] - price) / leg if fib["direction"] == "UP" else (price - fib["low"]) / leg

# ---------------------------------------------------------------------------
# Market reading
# ---------------------------------------------------------------------------
def htf_trend(h1: List[Dict]) -> Dict:
    """H1 trend: UPTREND / DOWNTREND / SIDEWAYS with a strength note."""
    if len(h1) < 60:
        return {"label": "SIDEWAYS", "adx": 0.0, "note": "Not enough H1 data", "strength": 0}
    closes = [x["close"] for x in h1]
    e21, e50 = ema(closes, 21), ema(closes, 50)
    ax = adx(h1)
    slope = (e21[-1] - e21[-6]) / e21[-6] * 100 if e21[-6] else 0.0
    price = closes[-1]
    up = e21[-1] > e50[-1] and price > e50[-1] and slope > 0
    dn = e21[-1] < e50[-1] and price < e50[-1] and slope < 0
    strong = ax["adx"] >= 20
    if up and strong:
        label = "UPTREND"
    elif dn and strong:
        label = "DOWNTREND"
    else:
        label = "SIDEWAYS"
    note = (f"H1 {label.lower()}: EMA21 {'above' if e21[-1] > e50[-1] else 'below'} EMA50, ADX {ax['adx']:.0f}"
            + ("" if strong else " (weak trend strength)"))
    e200 = ema(closes, 200)[-1] if len(closes) >= 210 else None
    return {"label": label, "adx": ax["adx"], "note": note, "slope": round(slope, 4), "ema200": e200,
            "strength": 3 if ax["adx"] >= 30 else 2 if ax["adx"] >= 22 else 1}


def regime(m15: List[Dict]) -> Dict:
    ax = adx(m15)
    a = atr(m15)
    base = atr(m15[:-14], 50) if len(m15) > 80 else a
    ratio = a / base if base else 1.0
    if ratio >= 1.9:
        label = "VOLATILE"
    elif ax["adx"] >= 22:
        label = "TRENDING"
    elif ax["adx"] < 17:
        label = "RANGING"
    else:
        label = "TRANSITION"
    return {"label": label, "adx": ax["adx"], "adx_prev": ax["adx_prev"], "plus_di": ax["plus_di"],
            "minus_di": ax["minus_di"], "atr": a, "atr_ratio": round(ratio, 2)}


def _cap(x: int) -> int:
    return max(0, min(95, x))


# ---------------------------------------------------------------------------
# Setups
# ---------------------------------------------------------------------------
def _trend_pullback(d: str, m15, closes, e8, e21, e50, rsis, reg, a, h1t) -> Optional[Dict]:
    last = m15[-1]
    sign = 1 if d == "BUY" else -1
    if sign * (e21[-1] - e50[-1]) <= 0:
        return None                                   # M15 structure must agree with H1
    window = m15[-7:-1]
    if d == "BUY":
        touched = min(x["low"] for x in window) <= e21[-1] + 0.25 * a
        resumed = last["close"] > last["open"] and last["close"] > e8[-1]
        extended = (last["close"] - e21[-1]) > 1.6 * a          # already ran away from the EMA
        rsi_ok = 38 <= rsis[-1] <= 66 and rsis[-1] >= rsis[-3]
    else:
        touched = max(x["high"] for x in window) >= e21[-1] - 0.25 * a
        resumed = last["close"] < last["open"] and last["close"] < e8[-1]
        extended = (e21[-1] - last["close"]) > 1.6 * a
        rsi_ok = 34 <= rsis[-1] <= 62 and rsis[-1] <= rsis[-3]
    if not touched or extended:
        return None
    score, why = 52, []
    why.append(f"Pulled back to the M15 EMA21 inside an H1 {'uptrend' if d == 'BUY' else 'downtrend'}")
    score += 8 * h1t["strength"]
    why.append(h1t["note"])
    if resumed:
        score += 8; why.append("Price has resumed in the trend direction (confirmation candle)")
    else:
        score -= 10
    if rsi_ok:
        score += 6; why.append(f"RSI {rsis[-1]:.0f} is healthy and turning with the trend")
    else:
        score -= 8
    if reg["label"] == "TRENDING":
        score += 6; why.append(f"M15 is trending (ADX {reg['adx']:.0f})")
    elif reg["label"] == "RANGING":
        score -= 12
    fb = fib_levels(m15, d)
    if fb:
        ext_px = min(x["low"] for x in window) if d == "BUY" else max(x["high"] for x in window)
        depth = fib_position(ext_px, fb)
        if depth is not None:
            if 0.35 <= depth <= 0.66:
                score += 7; why.append(f"Fibonacci: the pullback reached the {depth * 100:.0f}% retracement — the classic 38–62% buy/sell zone")
            elif depth > 0.8:
                score -= 12; why.append(f"Fibonacci: the pullback is {depth * 100:.0f}% deep — too deep, the trend may be failing")
            elif depth < 0.2:
                why.append("Fibonacci: very shallow pullback (strong trend, but entry is further from a good stop)")
    return {"setup": "Trend Pullback", "score": score, "why": why}


def _breakout(d: str, m15, closes, e8, e21, e50, rsis, reg, a, h1t) -> Optional[Dict]:
    if len(m15) < 30:
        return None
    last = m15[-1]
    prior = m15[-21:-1]
    rng = last["high"] - last["low"]
    body = abs(last["close"] - last["open"])
    if rng <= 0 or body / rng < 0.55 or body < 0.6 * a:
        return None
    if d == "BUY":
        if last["close"] <= max(x["high"] for x in prior) or last["close"] < last["open"] or rsis[-1] > 76:
            return None
    else:
        if last["close"] >= min(x["low"] for x in prior) or last["close"] > last["open"] or rsis[-1] < 24:
            return None
    if reg["adx"] < 20 or reg["adx"] < reg["adx_prev"] - 1:
        return None                                    # no trend energy behind the break
    score, why = 50, [f"Strong-bodied close through the 20-bar {'high' if d == 'BUY' else 'low'}"]
    score += 8 * h1t["strength"]
    why.append(h1t["note"])
    score += 8 if reg["adx"] >= 25 else 3
    why.append(f"ADX {reg['adx']:.0f} and rising — momentum is real")
    if reg["label"] == "VOLATILE":
        score -= 10
    return {"setup": "Breakout Momentum", "score": score, "why": why}


def _range_fade(m15, closes, rsis, reg, a) -> Optional[Dict]:
    if reg["label"] != "RANGING" or len(m15) < 40:
        return None
    hi, lo = max(x["high"] for x in m15[-40:]), min(x["low"] for x in m15[-40:])
    width = hi - lo
    if width < 2.5 * a or width > 9 * a:
        return None
    last = m15[-1]
    if last["close"] <= lo + 0.15 * width and rsis[-1] <= 32 and last["close"] > last["open"]:
        d = "BUY"
    elif last["close"] >= hi - 0.15 * width and rsis[-1] >= 68 and last["close"] < last["open"]:
        d = "SELL"
    else:
        return None
    return {"setup": "Range Fade", "score": 62, "direction": d,
            "why": [f"Range-bound market (ADX {reg['adx']:.0f}); price at the {'floor' if d == 'BUY' else 'ceiling'} with RSI {rsis[-1]:.0f} and a reversal candle"]}


# ---------------------------------------------------------------------------
# Public: analyse candles -> signal
# ---------------------------------------------------------------------------
def analyze(symbol: str, m15: List[Dict], h1: List[Dict], allow_range: bool = False, h4: Optional[List[Dict]] = None,
            m5: Optional[List[Dict]] = None) -> Dict:
    base = {"symbol": symbol, "direction": "HOLD", "confidence": 0, "risk": "UNKNOWN", "reason": [],
            "warnings": [], "strategy": STRATEGY_NAME, "setup": None, "trend": "NEUTRAL",
            "trend_label": "SIDEWAYS", "regime": "UNKNOWN"}
    if len(m15) < 60:
        base["reason"] = ["Not enough candle data yet"]
        return base

    closes = [x["close"] for x in m15]
    e8, e21, e50 = ema(closes, 8), ema(closes, 21), ema(closes, 50)
    rsis = rsi_series(closes)
    a = atr(m15)
    price = closes[-1]
    reg = regime(m15)
    h1t = htf_trend(h1)
    h4t = htf_trend(h4) if h4 and len(h4) >= 60 else None
    lv = nearest_levels(price, m15[-90:], h1[-120:] if h1 else [])

    base.update({
        "price": price, "rsi": round(rsis[-1], 1), "atr": a, "adx": reg["adx"],
        "regime": reg["label"], "trend_label": h1t["label"],
        "trend": {"UPTREND": "UP", "DOWNTREND": "DOWN"}.get(h1t["label"], "NEUTRAL"),
        "htf_adx": h1t["adx"], "support": lv["support"], "resistance": lv["resistance"],
        "ema8": e8[-1], "ema21": e21[-1], "ema50": e50[-1], "ema200_h1": h1t.get("ema200"),
        "h4_trend": h4t["label"] if h4t else None,
        "fib": fib_levels(m15, {"UPTREND": "BUY", "DOWNTREND": "SELL"}.get(h1t["label"])),
        "risk": "HIGH" if reg["label"] == "VOLATILE" else "MEDIUM" if reg["label"] == "TRENDING" else "LOW",
    })
    if a <= 0:
        base["reason"] = ["No volatility data"]
        return base

    if reg["label"] == "VOLATILE":
        base["reason"] = [f"Volatility spike (ATR {reg['atr_ratio']:.1f}x normal) — standing aside until it calms"]
        return base

    cands = []
    if h1t["label"] in ("UPTREND", "DOWNTREND"):
        d = "BUY" if h1t["label"] == "UPTREND" else "SELL"
        for fn in (_trend_pullback, _breakout):
            r = fn(d, m15, closes, e8, e21, e50, rsis, reg, a, h1t)
            if r:
                r["direction"] = d
                cands.append(r)
    elif allow_range:
        r = _range_fade(m15, closes, rsis, reg, a)
        if r:
            cands.append(r)

    if not cands:
        if h1t["label"] == "SIDEWAYS":
            base["reason"] = ["No clear H1 trend — the bot stands aside instead of guessing", h1t["note"]]
        else:
            base["reason"] = [h1t["note"], "Waiting for a pullback to the M15 EMA21 or a momentum breakout"]
        return base

    best = max(cands, key=lambda x: x["score"])
    d, score, why = best["direction"], best["score"], list(best["why"])

    # Room to the next level in the trade's direction
    target_level = lv["resistance"] if d == "BUY" else lv["support"]
    if target_level is not None:
        room_atr = abs(target_level - price) / a
        base["room_atr"] = round(room_atr, 2)
        if room_atr < 1.5:
            score -= 14
            base["warnings"].append(f"Next {'resistance' if d == 'BUY' else 'support'} is only {room_atr:.1f} ATR away — limited room")
        elif room_atr >= 3:
            score += 4; why.append(f"Clear room ahead ({room_atr:.1f} ATR to the next level)")
    # 4-hour trend: the bigger picture
    base["h4_aligned"] = None
    if h4t:
        want = "UPTREND" if d == "BUY" else "DOWNTREND"
        opp = "DOWNTREND" if d == "BUY" else "UPTREND"
        if h4t["label"] == want:
            base["h4_aligned"] = True
            score += 4; why.append("The 4-hour trend agrees with the trade direction")
        elif h4t["label"] == opp:
            base["h4_aligned"] = False
            score -= 10; base["warnings"].append("The 4-hour trend points the other way — higher-timeframe conflict")
    # 5-minute trigger: is the very short-term momentum turning our way right now?
    base["m5_trigger"] = None
    if m5 and len(m5) >= 40:
        c5 = [x["close"] for x in m5]
        f5, s5 = ema(c5, 8), ema(c5, 21)
        last5 = m5[-1]
        up5 = f5[-1] > s5[-1] and last5["close"] >= f5[-1]
        dn5 = f5[-1] < s5[-1] and last5["close"] <= f5[-1]
        if (d == "BUY" and up5) or (d == "SELL" and dn5):
            base["m5_trigger"] = True
            score += 4; why.append("5-minute momentum is turning with the trade (entry timing)")
        elif (d == "BUY" and dn5) or (d == "SELL" and up5):
            base["m5_trigger"] = False
            score -= 6; base["warnings"].append("5-minute momentum is still against the trade — entry may be early")
    # 200 EMA (H1): the classic long-term bias line
    e200 = h1t.get("ema200")
    base["ema200_aligned"] = None
    if e200:
        aligned = (d == "BUY" and price > e200) or (d == "SELL" and price < e200)
        base["ema200_aligned"] = aligned
        if aligned:
            score += 5; why.append(f"Price is {'above' if d == 'BUY' else 'below'} the H1 200 EMA — with the long-term bias")
        else:
            score -= 12; base["warnings"].append(f"Price is {'below' if d == 'BUY' else 'above'} the H1 200 EMA — trading against the long-term bias")
    # Entering into an opposite-side move on the M15 DI lines
    if (d == "BUY" and reg["minus_di"] > reg["plus_di"] + 5) or (d == "SELL" and reg["plus_di"] > reg["minus_di"] + 5):
        score -= 8; base["warnings"].append("M15 directional pressure is against this trade")

    base.update({"direction": d, "confidence": _cap(int(round(score))), "setup": best["setup"], "reason": why})
    return base


# ---------------------------------------------------------------------------
# Trade plan: stop, target, reward:risk
# ---------------------------------------------------------------------------
def build_plan(sig: Dict, m15: List[Dict], entry: float, cfg: Dict) -> Dict:
    """Return {ok, sl, tp, rr, risk_dist, note} or {ok: False, why}."""
    a = sig.get("atr") or atr(m15)
    if not a or not entry:
        return {"ok": False, "why": "no volatility data"}
    d = sig["direction"]
    mult = float(cfg.get("sl_atr_mult", 1.5))
    rr_target = float(cfg.get("rr_target", 2.0))
    min_rr = float(cfg.get("min_rr", 1.5))

    recent = m15[-8:]
    if d == "BUY":
        structure = entry - (min(x["low"] for x in recent) - 0.15 * a)
    else:
        structure = (max(x["high"] for x in recent) + 0.15 * a) - entry
    sl_dist = max(0.8 * mult * a, min(structure, 1.7 * mult * a))
    # let strong trends run further
    if sig.get("confidence", 0) >= 85 and sig.get("htf_adx", 0) >= 30:
        rr_target += 0.5

    level = sig.get("resistance") if d == "BUY" else sig.get("support")
    tp_dist = rr_target * sl_dist
    note = f"Target {rr_target:g}R"
    if level is not None:
        room = abs(level - entry) - 0.1 * a
        if room < min_rr * sl_dist:
            return {"ok": False, "why": f"next {'resistance' if d == 'BUY' else 'support'} leaves only {max(room, 0) / sl_dist:.1f}R of room (need {min_rr:g}R)"}
        if room < tp_dist:
            tp_dist = room
            note = f"Target trimmed to sit before the next level ({room / sl_dist:.1f}R)"
    sgn = 1 if d == "BUY" else -1
    sl = round(entry - sgn * sl_dist, 5)
    tp = round(entry + sgn * tp_dist, 5)
    return {"ok": True, "sl": sl, "tp": tp, "rr": round(tp_dist / sl_dist, 2), "risk_dist": sl_dist, "note": note}


# ---------------------------------------------------------------------------
# Fetch + analyse
# ---------------------------------------------------------------------------
async def analyze_symbol(symbol: str, allow_range: bool = False) -> Dict:
    from services.mt5_connector import connector   # local import keeps the module testable without the connector
    m15 = await connector.get_rates(symbol, timeframe="M15", count=160)
    if not m15:
        return {"symbol": symbol, "direction": "HOLD", "confidence": 0, "risk": "UNKNOWN",
                "reason": ["No data"], "warnings": [], "strategy": STRATEGY_NAME, "setup": None,
                "trend": "NEUTRAL", "trend_label": "SIDEWAYS", "regime": "UNKNOWN"}
    h1 = await connector.get_rates(symbol, timeframe="H1", count=260) or []
    try:
        h4 = await connector.get_rates(symbol, timeframe="H4", count=120) or []
    except Exception:  # noqa: BLE001
        h4 = []
    try:
        m5 = await connector.get_rates(symbol, timeframe="M5", count=80) or []
    except Exception:  # noqa: BLE001
        m5 = []
    sig = analyze(symbol, m15, h1, allow_range=allow_range, h4=h4, m5=m5)
    sig["_m15"] = m15           # for the plan builder; stripped before leaving the server
    return sig
