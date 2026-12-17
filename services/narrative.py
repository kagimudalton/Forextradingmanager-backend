"""
narrative.py — plain-English market analysis and trade review.

Everything here is built from real numbers: the strategy engine's reading of
the market (H1 trend, M15 regime, setup, key levels, reasons) and the user's
own trade history. Two layers:

  * a deterministic writer (always available, no cost), and
  * an OPTIONAL language-model layer: if GROQ_API_KEY or GEMINI_API_KEY (both free) or ANTHROPIC_API_KEY is set on the
    server, the same facts are handed to Claude to phrase as a natural
    analyst note. It may only use the supplied facts. On any error or timeout
    the deterministic text is returned instead, so the feature never breaks.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request

DISCLAIMER = ("Automated technical analysis for education, not financial advice. "
              "Markets are uncertain; nothing here guarantees any outcome.")
_LLM_CACHE: dict[str, tuple[float, str]] = {}


# ---------------------------------------------------------------------------
# optional language-model phrasing
# ---------------------------------------------------------------------------
_SYSTEM = ("You are the analyst inside a forex trading platform for retail traders in Africa. Write a clear, "
           "friendly note of 120-180 words in plain English. Use ONLY the facts in the JSON the user sends: "
           "never invent prices, levels, news or statistics. Explain the trend, what the bot sees, the main risk, "
           "and what a disciplined trader would wait for. Never promise profit or tell the reader to trade; "
           "say what the data suggests. No headings, no bullet points, no emojis.")


def _post(url: str, headers: dict, payload: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"content-type": "application/json", "user-agent": "quantis/1.0", **headers})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def _providers(user_msg: str, max_tokens: int, system: str | None = None):
    """Configured providers in order of preference. Free ones first."""
    if os.getenv("GROQ_API_KEY"):                       # free tier, no card needed
        def groq():
            d = _post("https://api.groq.com/openai/v1/chat/completions",
                      {"authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
                      {"model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"), "max_tokens": max_tokens, "temperature": 0.4,
                       "messages": [{"role": "system", "content": system or _SYSTEM}, {"role": "user", "content": user_msg}]})
            return d["choices"][0]["message"]["content"]
        yield "groq", groq
    if os.getenv("GEMINI_API_KEY"):                     # free tier from Google AI Studio
        def gemini():
            m = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
            d = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                      {"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                      {"systemInstruction": {"parts": [{"text": system or _SYSTEM}]},
                       "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
                       "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.4}})
            return "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"])
        yield "gemini", gemini
    if os.getenv("ANTHROPIC_API_KEY"):                  # paid, optional
        def claude():
            d = _post("https://api.anthropic.com/v1/messages",
                      {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
                      {"model": os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"), "max_tokens": max_tokens, "system": system or _SYSTEM,
                       "messages": [{"role": "user", "content": user_msg}]})
            return "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
        yield "anthropic", claude


def ai_provider() -> str | None:
    """Name of the first configured provider (for the status line), or None."""
    return next((n for n, _ in _providers("", 1)), None)


def _llm(kind: str, facts: dict, max_tokens: int = 450, system: str | None = None) -> str | None:
    ck = kind + json.dumps(facts, sort_keys=True, default=str)
    hit = _LLM_CACHE.get(ck)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    msg = f"Task: {kind}\nFacts: {json.dumps(facts, default=str)}"
    for name, call in _providers(msg, max_tokens, system):      # first provider that answers wins; any error -> try next
        try:
            text = (call() or "").strip()
            if text:
                _LLM_CACHE[ck] = (time.time(), text)
                return text
        except Exception as e:  # noqa: BLE001
            print(f"[narrative] {name} failed ({e}) — trying next / built-in text")
    return None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def symbol_record(trades: list[dict], symbol: str) -> dict | None:
    """The user's own recent results on one symbol (closed trades with a P/L)."""
    rows = [t for t in trades if t.get("symbol") == symbol and t.get("profit") is not None][:10]
    if len(rows) < 3:
        return None
    wins = sum(1 for t in rows if t["profit"] > 0)
    return {"trades": len(rows), "wins": wins, "losses": len(rows) - wins,
            "net": round(sum(t["profit"] for t in rows), 2)}


def market_analyst_narrative(analysis: dict, history: list[dict] | None = None) -> dict:
    symbol = analysis["symbol"]
    direction = analysis.get("direction", "HOLD")
    label = analysis.get("trend_label") or {"UP": "UPTREND", "DOWN": "DOWNTREND"}.get(analysis.get("trend"), "SIDEWAYS")
    regime = analysis.get("regime", "UNKNOWN")
    r = analysis.get("rsi", 50)
    support, resistance, price = analysis.get("support"), analysis.get("resistance"), analysis.get("price")
    risk, confidence, setup = analysis.get("risk", "MEDIUM"), analysis.get("confidence", 0), analysis.get("setup")
    reasons, warnings = analysis.get("reason", []), analysis.get("warnings", [])
    adx = analysis.get("adx")

    trend_text = {
        "UPTREND": f"{symbol} is in an UPTREND on the 1-hour chart: the 21-period average is above the 50 and price is holding above both.",
        "DOWNTREND": f"{symbol} is in a DOWNTREND on the 1-hour chart: the 21-period average is below the 50 and price is holding below both.",
        "SIDEWAYS": f"{symbol} has no clean trend on the 1-hour chart — it is moving sideways, which is where most beginner losses come from.",
    }[label]
    regime_text = {
        "TRENDING": f"On the 15-minute chart the market is trending (ADX {adx:.0f}), so pullbacks and breakouts tend to follow through." if adx else "The 15-minute chart is trending.",
        "RANGING": f"The 15-minute chart is ranging (ADX {adx:.0f}) — price is bouncing in a box, and trend-following entries get chopped up." if adx else "The 15-minute chart is ranging.",
        "TRANSITION": "The 15-minute chart is in transition: a trend may be forming but is not confirmed.",
        "VOLATILE": "Volatility has spiked well above normal — the bot stands aside until things calm, and so should a careful trader.",
        "UNKNOWN": "",
    }.get(regime, "")
    if r >= 70:
        momentum = f"RSI is {r}: overbought, so buying here chases the move."
    elif r <= 30:
        momentum = f"RSI is {r}: oversold, so selling here chases the move."
    else:
        momentum = f"RSI is {r}: no extreme momentum."
    levels = ""
    if support and resistance and price:
        levels = f"Nearest support is {support:g} and resistance {resistance:g}; price is {price:g}."
    elif price:
        levels = f"Price is {price:g}."

    fib = analysis.get("fib")
    fib_text = ""
    if fib and price:
        lv = fib["levels"]
        leg = "up-move" if fib["direction"] == "UP" else "down-move"
        depth = (fib["high"] - price) / (fib["high"] - fib["low"]) if fib["direction"] == "UP" else (price - fib["low"]) / (fib["high"] - fib["low"])
        zone = ("inside the 38-62% 'golden' zone where trend pullbacks often turn" if 0.35 <= depth <= 0.66
                else "deeper than 78%, which weakens the trend" if depth > 0.78 else "shallow so far" if depth < 0.3 else "between the key zones")
        fib_text = (f" Fibonacci: the latest {leg} ran {fib['low']:g} to {fib['high']:g}; price has retraced {max(depth, 0) * 100:.0f}% of it — {zone}. "
                    f"Key levels: 38.2% {lv['0.382']:g}, 50% {lv['0.5']:g}, 61.8% {lv['0.618']:g}.")

    if direction in ("BUY", "SELL"):
        scenario = (f"The bot's read is a {direction} using the '{setup}' setup at {confidence}% confidence. "
                    + ("It would aim to exit before the next resistance." if direction == "BUY" else "It would aim to exit before the next support."))
    else:
        scenario = ("No setup meets the bar right now. " + (reasons[0] if reasons else "Waiting is a position too."))
    caution = (" Cautions: " + "; ".join(warnings) + ".") if warnings else ""
    mine = symbol_record(history or [], symbol)
    record = (f" Your own last {mine['trades']} {symbol} trades: {mine['wins']} won, {mine['losses']} lost, net {mine['net']:+.2f}."
              if mine else "")

    facts = {"symbol": symbol, "h1_trend": label, "m15_regime": regime, "adx": adx, "rsi": r, "price": price,
             "support": support, "resistance": resistance, "bot_direction": direction, "setup": setup,
             "confidence": confidence, "volatility": risk, "reasons": reasons, "warnings": warnings,
             "user_record_on_symbol": mine, "fibonacci": fib}
    llm = _llm("market analyst note", facts)
    summary = llm or f"{trend_text} {regime_text} {momentum} {levels}{fib_text} {scenario}{caution}{record}".replace("  ", " ").strip()

    return {
        "symbol": symbol, "summary": summary, "ai_written": bool(llm),
        "trend": analysis.get("trend", "NEUTRAL"), "trend_label": label, "regime": regime, "rsi": r,
        "support": support, "resistance": resistance, "risk": risk, "confidence": confidence,
        "direction": direction, "setup": setup, "reasons": reasons, "warnings": warnings,
        "fib": fib, "ai_source": ai_provider() if llm else None,
        "your_record": mine, "disclaimer": DISCLAIMER,
    }


def explain_trade_narrative(trade: dict) -> dict:
    """Review of one trade from its saved plan, what the bot saw at entry, and how it ended."""
    symbol, direction = trade["symbol"], trade["type"]
    open_price, close_price = trade.get("open_price"), trade.get("close_price")
    sl, tp, profit, status = trade.get("sl"), trade.get("tp"), trade.get("profit"), trade.get("status")
    strat = trade.get("strategy")
    try:
        meta = json.loads(trade.get("meta") or "{}")
    except ValueError:
        meta = {}

    lines = [f"{direction} {symbol}" + (f" at {open_price}" if open_price else "") + "."]
    if meta.get("setup"):
        bits = []
        if meta.get("confidence") is not None:
            bits.append(f"{meta['confidence']}% confidence")
        if meta.get("trend"):
            bits.append(f"1-hour trend {str(meta['trend']).lower()}")
        if meta.get("regime"):
            bits.append(f"15-minute market {str(meta['regime']).lower()}")
        lines.append(f"The bot entered on its '{meta['setup']}' setup" + (" — " + ", ".join(bits) if bits else "") + ".")
    for why in (meta.get("reasons") or [])[:3]:
        lines.append(f"• {why}")
    rr = meta.get("rr")
    if not rr and sl and tp and open_price and abs(open_price - sl) > 0:
        rr = round(abs(tp - open_price) / abs(open_price - sl), 2)
    if rr:
        lines.append(f"Planned reward:risk was 1:{rr}.")
    if meta.get("be_done"):
        lines.append("Once the trade moved in your favour the stop was moved to break-even, so it could no longer turn into a full loss.")
    if meta.get("trailing"):
        lines.append("The stop was then trailed behind price to lock in gains.")

    exit_text = {"SL": "stopped out at the stop-loss", "TP": "reached its take-profit",
                 "MANUAL": "closed by hand"}.get(meta.get("exit_reason"))
    if exit_text is None and meta.get("exit_reason"):
        exit_text = f"closed by the bot ({meta['exit_reason']})"
    lessons = []
    if status == "OPEN":
        lines.append("It is still open, so the outcome isn't final.")
    elif status == "CLOSED" and profit is not None:
        word = "gain" if profit > 0 else "loss" if profit < 0 else "break-even result"
        amt = f" of {abs(profit):.2f}" if profit else ""
        lines.append(f"It was {exit_text or 'closed'}" + (f" at {close_price}" if close_price else "") + f" for a {word}{amt}.")
        r_mult = meta.get("r_multiple")
        if r_mult is not None:
            lines.append(f"That is {r_mult:+.1f}R (R = the amount you risked).")
        if profit < 0:
            if meta.get("exit_reason") == "SL":
                lessons.append("A stop-loss doing its job is not a mistake: the loss was capped at the planned amount.")
            if (meta.get("warnings") or []):
                lessons.append("The bot flagged a caution at entry (" + "; ".join(meta["warnings"]) + ") — review whether trades with warnings deserve a higher bar.")
            if str(meta.get("regime", "")).upper() in ("TRANSITION", "RANGING"):
                lessons.append("The market was not clearly trending at entry; consider only taking 'TRENDING' regimes.")
        elif profit > 0 and meta.get("exit_reason") == "TP":
            lessons.append("The plan worked as designed: entry, stop and target were all respected.")
    if strat:
        lines.append(f"Strategy: {strat}.")
    study = (" ".join(lessons) if lessons else
             "One trade is one data point. Judge the strategy on 30+ trades in Reports, not on any single result.")
    narrative = " ".join(lines)
    llm = _llm("trade review", {"trade": {k: trade.get(k) for k in ("symbol", "type", "open_price", "close_price", "sl", "tp", "profit", "status", "strategy")},
                                "bot_meta": meta, "lessons": lessons}, 380) if status == "CLOSED" else None
    return {"trade_id": trade.get("id"), "narrative": llm or narrative, "ai_written": bool(llm), "planned_rr": rr,
            "r_multiple": meta.get("r_multiple"), "reasons": meta.get("reasons") or [], "study_note": study, "disclaimer": DISCLAIMER}


_REVIEW_SYSTEM = ("You are the trading coach inside a forex platform for retail traders in Africa. Write a candid, kind review of "
                  "130-200 words in plain English from ONLY the JSON facts. Say what worked, what hurt, and one or two things to "
                  "watch. Do not invent numbers. Do not promise profit or tell the reader to trade. Remind them that short periods are "
                  "mostly noise when the sample is small. No headings, bullets or emojis.")


def review_narrative(facts: dict, fallback: str) -> dict:
    llm = _llm("trading review", facts, 520, _REVIEW_SYSTEM) if facts.get("trades") else None
    return {"text": llm or fallback, "ai_written": bool(llm), "ai_source": ai_provider() if llm else None}
