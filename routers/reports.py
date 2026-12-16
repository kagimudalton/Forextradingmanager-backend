from fastapi import APIRouter, Cookie, Depends

from services.security import get_current_user
from db.database import get_db
from services import performance

router = APIRouter(tags=["reports"])


def _auth(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)


@router.get("/reports/summary")
def reports_summary(user=Depends(_auth)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, symbol, type, volume, profit, status, strategy, meta, opened_at, closed_at FROM trades "
            "WHERE user_id = ? ORDER BY opened_at DESC",
            (user["id"],),
        ).fetchall()
    trades = [dict(r) for r in rows]
    perf = performance.compute(trades)
    closed_n = perf["closed_trades"]
    # keep the original keys the dashboard already uses, add the richer ones
    return {
        "total_trades": len(trades), "closed_trades": closed_n, "open_trades": sum(1 for t in trades if t["status"] == "OPEN"),
        "win_rate": perf["win_rate"], "total_pnl": perf["total_pnl"],
        "avg_win": perf.get("avg_win", 0.0), "avg_loss": perf.get("avg_loss", 0.0),
        "profit_factor": perf.get("profit_factor", 0.0),
        "best_trade": perf.get("best_trade", 0.0), "worst_trade": perf.get("worst_trade", 0.0),
        "by_symbol": perf["by_symbol"],
        "expectancy": perf["expectancy"], "payoff_ratio": perf["payoff_ratio"], "max_drawdown": perf["max_drawdown"],
        "avg_r": perf["avg_r"], "longest_win_streak": perf["longest_win_streak"], "longest_loss_streak": perf["longest_loss_streak"],
        "equity_curve": perf["equity_curve"], "by_strategy": perf["by_strategy"], "by_setup": perf["by_setup"],
        "by_hour": perf["by_hour"], "by_weekday": perf["by_weekday"], "exit_reasons": perf["exit_reasons"],
        "periods": perf["periods"], "insights": perf["insights"],
    }


@router.get("/reports/trades")
def reports_trades(limit: int = 50, user=Depends(_auth)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, symbol, type, volume, open_price, close_price, sl, tp, profit, status, "
            "strategy, notes, emotion, meta, opened_at, closed_at FROM trades WHERE user_id = ? "
            "ORDER BY opened_at DESC LIMIT ?",
            (user["id"], limit),
        ).fetchall()
    return [dict(r) for r in rows]
