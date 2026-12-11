"""
risk_manager.py — position sizing, exposure, drawdown guardrails. Pure
calculation module — no I/O.
"""
from __future__ import annotations

from typing import Optional


def position_size(balance: float, risk_percent: float, stop_loss_pips: float,
                   pip_value: float = 10.0) -> float:
    if stop_loss_pips <= 0 or pip_value <= 0:
        return 0.0
    risk_amount = balance * (risk_percent / 100)
    lots = risk_amount / (stop_loss_pips * pip_value)
    return round(max(lots, 0.01), 2)


def position_size_from_stop(balance: float, risk_percent: float, entry: float, sl: float, specs: dict):
    """Lots such that hitting the stop loses about `risk_percent` of balance,
    using the broker's real contract specs. Returns (lots, actual_risk_amount)
    or None if the specs are unusable."""
    try:
        tick_size = float(specs["tick_size"])
        tick_value = float(specs["tick_value"])
        vmin, vstep, vmax = float(specs["volume_min"]), float(specs["volume_step"]), float(specs["volume_max"])
    except (KeyError, TypeError, ValueError):
        return None
    if tick_size <= 0 or tick_value <= 0 or vstep <= 0:
        return None
    loss_per_lot = abs(entry - sl) / tick_size * tick_value
    if loss_per_lot <= 0:
        return None
    risk_amount = balance * (risk_percent / 100)
    lots = int((risk_amount / loss_per_lot) / vstep) * vstep      # round DOWN to the step
    lots = round(max(vmin, min(lots, vmax)), 8)
    return lots, lots * loss_per_lot


def calculate_stop_loss(entry_price: float, direction: str, atr_value: float, multiplier: float = 1.5) -> float:
    offset = atr_value * multiplier
    return round(entry_price - offset, 5) if direction == "BUY" else round(entry_price + offset, 5)


def calculate_take_profit(entry_price: float, direction: str, atr_value: float,
                           reward_ratio: float = 2.0, multiplier: float = 1.5) -> float:
    offset = atr_value * multiplier * reward_ratio
    return round(entry_price + offset, 5) if direction == "BUY" else round(entry_price - offset, 5)


def exposure_level(open_trades: int, max_trades: int) -> str:
    if max_trades <= 0:
        return "UNKNOWN"
    ratio = open_trades / max_trades
    if ratio < 0.34:
        return "LOW"
    if ratio < 0.75:
        return "MEDIUM"
    return "HIGH"


def drawdown_percent(balance: float, equity: float) -> float:
    if balance <= 0:
        return 0.0
    return round(max((balance - equity) / balance * 100, 0.0), 2)


def daily_risk_used(today_loss: float, balance: float) -> float:
    if balance <= 0:
        return 0.0
    return round(abs(min(today_loss, 0)) / balance * 100, 2)


def check_trade_allowed(open_trades: int, max_trades: int, daily_loss_percent: float,
                         max_daily_loss_percent: float) -> tuple[bool, Optional[str]]:
    if open_trades >= max_trades:
        return False, f"Max open trades reached ({max_trades})"
    if daily_loss_percent >= max_daily_loss_percent:
        return False, f"Daily loss limit reached ({max_daily_loss_percent}%)"
    return True, None


def risk_status(balance: float, equity: float, open_trades: int, max_trades: int,
                 risk_percent: float, today_loss: float = 0.0,
                 max_daily_loss_percent: float = 5.0) -> dict:
    return {
        "daily_risk_percent": risk_percent,
        "daily_risk_used_percent": daily_risk_used(today_loss, balance),
        "exposure": exposure_level(open_trades, max_trades),
        "open_trades": open_trades, "max_trades": max_trades,
        "drawdown_percent": drawdown_percent(balance, equity),
        "max_daily_loss_percent": max_daily_loss_percent,
    }


def calculate_position(balance: float, risk_percent: float, entry_price: float,
                        stop_loss: float, pip_size: float = 0.0001, pip_value: float = 10.0) -> dict:
    stop_distance = abs(entry_price - stop_loss)
    stop_pips = round(stop_distance / pip_size, 1) if pip_size else 0
    lots = position_size(balance, risk_percent, stop_pips, pip_value) if stop_pips else 0.0
    risk_amount = round(balance * (risk_percent / 100), 2)
    return {
        "position_size_lots": lots, "stop_loss_pips": stop_pips,
        "risk_amount": risk_amount, "stop_distance_price": round(stop_distance, 5),
    }
