from fastapi import APIRouter, Cookie, Depends
from pydantic import BaseModel

from services.security import get_current_user
import asyncio

from fastapi import HTTPException

from services import backtester, bot_config, strategy_backtest
from services.mt5_connector import connector

router = APIRouter(tags=["backtest"])


def _auth(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)


class BacktestRequest(BaseModel):
    symbol: str = "EURUSD"
    timeframe: str = "H1"
    fast_period: int = 8
    slow_period: int = 21
    use_rsi_filter: bool = True
    sl_pips: float = 30
    tp_pips: float = 60
    volume: float = 0.1
    count: int = 300
    starting_balance: float = 10000


@router.post("/backtest")
async def run_backtest(payload: BacktestRequest, user=Depends(_auth)):
    return await backtester.run_backtest(
        symbol=payload.symbol.upper(), timeframe=payload.timeframe,
        fast_period=payload.fast_period, slow_period=payload.slow_period,
        use_rsi_filter=payload.use_rsi_filter, sl_pips=payload.sl_pips, tp_pips=payload.tp_pips,
        volume=payload.volume, count=min(payload.count, 1000), starting_balance=payload.starting_balance,
    )


class AdaptiveBacktest(BaseModel):
    symbol: str = "EURUSD"
    days: int = 30
    balance: float = 1000
    risk_pct: float = 1.0
    use_my_settings: bool = True


@router.post("/backtest/adaptive")
async def backtest_adaptive(payload: AdaptiveBacktest, user=Depends(_auth)):
    """Replay the live QUANTIS Adaptive strategy on real historical candles for one symbol."""
    if connector.mode == "mock":
        raise HTTPException(400, "No MT5 connection — a backtest on simulated candles would be meaningless. Link the bridge first.")
    sym = payload.symbol.upper().strip()
    days = min(max(payload.days, 7), 60)
    risk = min(max(payload.risk_pct, 0.1), 5.0)
    m15 = await connector.get_long_rates(sym, "M15", days * 96 + 200)
    if not m15:
        raise HTTPException(502, f"Could not load {sym} history from MT5 (is the bridge online and the symbol available?)")
    h1 = await connector.get_long_rates(sym, "H1", days * 24 + 300)
    h4 = await connector.get_long_rates(sym, "H4", days * 6 + 140)
    m5 = await connector.get_long_rates(sym, "M5", min(days * 288 + 100, 9000))
    cfg = bot_config.load(user["id"]) if payload.use_my_settings else dict(bot_config.DEFAULTS)
    result = await asyncio.to_thread(strategy_backtest.simulate, sym, m15, h1, h4, cfg, max(payload.balance, 10), risk, None, m5)
    if "error" in result:
        raise HTTPException(400, result["error"])
    result["settings_used"] = "your Bot settings" if payload.use_my_settings else "safe defaults"
    return result


class CompareBacktest(BaseModel):
    symbol: str = "EURUSD"
    days: int = 30
    balance: float = 1000
    risk_pct: float = 1.0


# Same data, a few rule variations. Shows what each strict filter actually costs or saves.
COMPARE_VARIANTS = [
    ("Safe defaults", {}),
    ("200 EMA filter off", {"ema200_filter": False}),
    ("H4 filter off", {"h4_filter": False}),
    ("Both filters off", {"ema200_filter": False, "h4_filter": False}),
    ("Confidence 68", {"min_confidence": 68}),
    ("Both off + confidence 68", {"ema200_filter": False, "h4_filter": False, "min_confidence": 68}),
]


@router.post("/backtest/compare")
async def backtest_compare(payload: CompareBacktest, user=Depends(_auth)):
    """Run one symbol through several rule variations on the same history."""
    if connector.mode == "mock":
        raise HTTPException(400, "No MT5 connection — a backtest on simulated candles would be meaningless. Link the bridge first.")
    sym = payload.symbol.upper().strip()
    days = min(max(payload.days, 7), 60)
    risk = min(max(payload.risk_pct, 0.1), 5.0)
    m15 = await connector.get_long_rates(sym, "M15", days * 96 + 200)
    if not m15:
        raise HTTPException(502, f"Could not load {sym} history from MT5 (is the bridge online and the symbol available?)")
    h1 = await connector.get_long_rates(sym, "H1", days * 24 + 300)
    h4 = await connector.get_long_rates(sym, "H4", days * 6 + 140)
    m5 = await connector.get_long_rates(sym, "M5", min(days * 288 + 100, 9000))
    base = dict(bot_config.DEFAULTS)
    out = []
    for name, change in COMPARE_VARIANTS:
        cfg = {**base, **change}
        r = await asyncio.to_thread(strategy_backtest.simulate, sym, m15, h1, h4, cfg, max(payload.balance, 10), risk, None, m5)
        if "error" in r:
            raise HTTPException(400, r["error"])
        out.append({"name": name, "symbol": sym, "trades": r["trades"], "wins": r["wins"], "total_r": r["total_r"],
                    "avg_r": r["avg_r"], "win_rate": r["win_rate"], "max_drawdown_money": r["max_drawdown_money"]})
    return {"symbol": sym, "days": days, "variants": out}
