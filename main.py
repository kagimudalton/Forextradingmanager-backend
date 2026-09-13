import asyncio
import os

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from db.database import init_db, get_db
from services.security import hash_password
from services.mt5_connector import connector
import ws_manager

from routers import (
    auth, dashboard, analysis, trading, admin, reports, scanner,
    journal, tools, calendar, backtest, signup, webhooks,
)
from services import bot_engine

app = FastAPI(title="QUANTIS Trading Platform API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://kagimudalton.github.io",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api")
app.include_router(dashboard.router, prefix="/api")
app.include_router(analysis.router, prefix="/api")
app.include_router(trading.router, prefix="/api")
app.include_router(admin.router, prefix="/api")
app.include_router(reports.router, prefix="/api")
app.include_router(scanner.router, prefix="/api")
app.include_router(journal.router, prefix="/api")
app.include_router(tools.router, prefix="/api")
app.include_router(calendar.router, prefix="/api")
app.include_router(backtest.router, prefix="/api")
app.include_router(signup.router, prefix="/api")
app.include_router(webhooks.router, prefix="/api")


@app.get("/")
def health_check():
    return {"status": "ok", "service": "QUANTIS Trading Platform API"}


@app.on_event("startup")
async def startup():
    init_db()
    await connector.initialize()
    _seed_admin()
    asyncio.create_task(_price_ticker())
    asyncio.create_task(bot_engine.bot_loop())


def _seed_admin():
    admin_user = os.getenv("SEED_ADMIN_USER", "admin")
    admin_pass = os.getenv("SEED_ADMIN_PASS", "ChangeMe123!")
    with get_db() as conn:
        if conn.execute("SELECT id FROM users").fetchone():
            return
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'ADMIN')",
            (admin_user, hash_password(admin_pass)),
        )
        conn.execute(
            "INSERT INTO settings (user_id, risk_percent, max_trades) VALUES (?, 1.0, 5)",
            (cur.lastrowid,),
        )
    print(f"[seed] Created default admin '{admin_user}' — change the password after first login.")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)


async def _price_ticker():
    symbols = ["XAUUSD", "EURUSD", "NAS100"]
    while True:
        await asyncio.sleep(5)
        if not ws_manager.active_connections:
            continue
        for s in symbols:
            candle = await connector.get_rates(s, count=1)
            if candle:
                await ws_manager.broadcast({
                    "event": "price_update",
                    "data": {"symbol": s, "price": candle[-1]["close"]},
                })
