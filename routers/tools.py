from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from services.security import get_current_user
from services.mt5_connector import connector
from services import risk_manager, market_analyzer as ma, narrative, strategy
from db.database import get_db

router = APIRouter(tags=["tools"])


def _auth(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)


class RiskCalcRequest(BaseModel):
    balance: float
    risk_percent: float
    entry_price: float
    stop_loss: float
    symbol: str = "EURUSD"


@router.post("/tools/risk-calculator")
def risk_calculator(payload: RiskCalcRequest, user=Depends(_auth)):
    pip_size = 0.01 if "JPY" in payload.symbol.upper() else 0.0001
    result = risk_manager.calculate_position(
        balance=payload.balance, risk_percent=payload.risk_percent,
        entry_price=payload.entry_price, stop_loss=payload.stop_loss, pip_size=pip_size,
    )
    return {**result, "symbol": payload.symbol}


@router.get("/tools/analyst/{symbol}")
async def market_analyst(symbol: str, user=Depends(_auth)):
    analysis = await ma.analyze_symbol(symbol.upper())
    with get_db() as conn:
        rows = conn.execute("SELECT symbol, profit FROM trades WHERE user_id = ? AND status = 'CLOSED' "
                            "AND profit IS NOT NULL ORDER BY id DESC LIMIT 60", (user["id"],)).fetchall()
    return narrative.market_analyst_narrative(analysis, [dict(r) for r in rows])


@router.get("/tools/explain-trade/{trade_id}")
def explain_trade(trade_id: int, user=Depends(_auth)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE id = ? AND user_id = ?", (trade_id, user["id"])
        ).fetchone()
    if not row:
        raise HTTPException(404, "Trade not found")
    return narrative.explain_trade_narrative(dict(row))


@router.get("/tools/rates")
async def chart_rates(symbol: str, timeframe: str = "M15", count: int = 100, user=Depends(_auth)):
    count = min(count, 500)
    candles = await connector.get_rates(symbol.upper(), timeframe=timeframe, count=count)
    return {"symbol": symbol.upper(), "timeframe": timeframe, "candles": candles}


@router.get("/tools/trend/{symbol}")
async def trend_read(symbol: str, user=Depends(_auth)):
    """What the bot sees right now: H1 trend, M15 regime, setup, levels and the reasons."""
    sig = await strategy.analyze_symbol(symbol.upper())
    sig.pop("_m15", None)
    return sig
