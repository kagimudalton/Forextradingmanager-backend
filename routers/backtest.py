from fastapi import APIRouter, Cookie, Depends
from pydantic import BaseModel

from services.security import get_current_user
from services import backtester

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
