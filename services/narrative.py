"""
narrative.py

Turns structured analysis/trade data into plain-English paragraphs for two
features: AI Market Analyst and Explain My Trade. Template-driven text
generation over real computed numbers — not a call to an external LLM.
"""
from __future__ import annotations


def market_analyst_narrative(analysis: dict) -> dict:
    symbol = analysis["symbol"]
    direction = analysis["direction"]
    trend = analysis.get("trend", "NEUTRAL")
    r = analysis.get("rsi", 50)
    support = analysis.get("support")
    resistance = analysis.get("resistance")
    price = analysis.get("price")
    risk = analysis.get("risk", "MEDIUM")
    confidence = analysis.get("confidence", 0)

    trend_text = {
        "UP": f"{symbol} is in a short-term uptrend — the fast moving average sits above the slower one.",
        "DOWN": f"{symbol} is in a short-term downtrend — the fast moving average sits below the slower one.",
        "NEUTRAL": f"{symbol} has no clear short-term trend right now; price is chopping between the moving averages.",
    }[trend]

    if r >= 70:
        momentum_text = f"RSI is at {r}, in overbought territory — momentum has been strongly to the upside and could be due for a pause or pullback."
    elif r <= 30:
        momentum_text = f"RSI is at {r}, in oversold territory — momentum has been strongly to the downside and could be due for a bounce."
    else:
        momentum_text = f"RSI is at {r}, a neutral reading with no extreme momentum in either direction."

    vol_text = {
        "LOW": "Volatility is currently low, meaning price moves have been small and tight.",
        "MEDIUM": "Volatility is at a healthy, tradable level right now.",
        "HIGH": "Volatility is elevated — moves are larger and less predictable than usual, so position sizing and stops matter more here.",
    }.get(risk, "")

    levels_text = ""
    if support and resistance:
        levels_text = (
            f"Over the recent range, support has held near {support} and resistance near {resistance}. "
            f"Price is currently at {price}."
        )

    if direction == "BUY":
        scenario = (
            f"Bullish scenario: a break and hold above {resistance} would confirm continuation, "
            f"with {support} as the level that would invalidate this view if lost."
        ) if resistance and support else "The current setup leans bullish, but has not fully confirmed."
    elif direction == "SELL":
        scenario = (
            f"Bearish scenario: a break and hold below {support} would confirm continuation, "
            f"with {resistance} as the level that would invalidate this view if reclaimed."
        ) if resistance and support else "The current setup leans bearish, but has not fully confirmed."
    else:
        scenario = "No high-confidence directional scenario right now — this often means waiting for a clearer signal is the more disciplined choice."

    summary = f"{trend_text} {momentum_text} {vol_text} {levels_text} {scenario} Overall confidence score: {confidence}%."

    return {
        "symbol": symbol, "summary": summary.strip(), "trend": trend, "rsi": r,
        "support": support, "resistance": resistance, "risk": risk, "confidence": confidence,
        "disclaimer": "This is automated technical analysis for educational purposes, not financial advice. Markets are uncertain and this is not a guarantee of any outcome.",
    }


def explain_trade_narrative(trade: dict) -> dict:
    symbol = trade["symbol"]
    direction = trade["type"]
    open_price = trade.get("open_price")
    close_price = trade.get("close_price")
    sl = trade.get("sl")
    tp = trade.get("tp")
    profit = trade.get("profit")
    status = trade.get("status")
    strategy = trade.get("strategy")

    lines = [f"You went {direction} on {symbol}" + (f" at {open_price}" if open_price else "") + "."]

    rr = None
    if sl and tp and open_price:
        risk_dist = abs(open_price - sl)
        reward_dist = abs(tp - open_price)
        if risk_dist > 0:
            rr = round(reward_dist / risk_dist, 2)
            lines.append(f"Your planned risk:reward was about 1:{rr} (risking to {sl}, targeting {tp}).")

    if status == "OPEN":
        lines.append("This trade is still open, so the outcome isn't final yet.")
    elif status == "CLOSED" and profit is not None:
        if profit > 0:
            lines.append(f"It closed at {close_price} for a gain of {profit:.2f} — a win.")
        elif profit < 0:
            lines.append(f"It closed at {close_price} for a loss of {abs(profit):.2f}.")
        else:
            lines.append("It closed roughly breakeven.")

        if rr is not None:
            if profit > 0:
                lines.append("The trade played out in your favor relative to your plan.")
            else:
                lines.append(
                    "The trade didn't work out this time — that's normal and doesn't necessarily mean the "
                    "setup or strategy was wrong; a single loss is one data point, not a verdict."
                )

    if strategy:
        lines.append(f"Logged strategy: \"{strategy}\".")
    else:
        lines.append("No strategy was logged for this trade — writing one down next time makes patterns easier to spot later.")

    study_note = (
        "Worth reviewing: did the trade match your stated strategy and risk plan, or was it impulsive? "
        "Comparing wins vs losses by strategy tag over time (see Reports) is more useful than judging any single trade."
    )

    return {
        "trade_id": trade.get("id"), "narrative": " ".join(lines), "planned_rr": rr, "study_note": study_note,
        "disclaimer": "This is an automated summary of your own trade data for reflection, not financial advice.",
    }
