import asyncio
import os

from routers import alerts as alerts_router
from services.security import user_id_from_token
from services import user_ctx
from fastapi import Cookie, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from db.database import init_db, get_db
from services.security import hash_password
from services.mt5_connector import connector
from services import pesapal
import ws_manager

from routers import (
    auth, dashboard, analysis, trading, admin, reports, scanner,
    journal, tools, calendar, backtest, signup, webhooks, bridge,
)
from services import bot_engine

class UserContextMiddleware:
    """Tell the rest of the code which user each request belongs to, so account
    actions always use THAT user's own MT5 bridge."""

    _cache: dict = {}

    def __init__(self, app):
        self.app = app

    def _resolve(self, token):
        import time
        hit = self._cache.get(token)
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        uid = user_id_from_token(token)
        if len(self._cache) > 500:
            self._cache.clear()
        self._cache[token] = (time.time(), uid)
        return uid

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        token = None
        for k, v in scope.get("headers") or []:
            if k == b"cookie":
                for part in v.decode("latin-1").split(";"):
                    name, _, val = part.strip().partition("=")
                    if name == "session_token":
                        token = val
        tok = user_ctx.set_for_request(self._resolve(token) if token else None)
        try:
            await self.app(scope, receive, send)
        finally:
            user_ctx.reset(tok)


app = FastAPI(title="QUANTIS Trading Platform API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://kagimudalton.github.io",
        *[o.strip().rstrip("/") for o in os.getenv("EXTRA_ORIGINS", "").split(",") if o.strip()],
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(UserContextMiddleware)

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
app.include_router(bridge.router, prefix="/api")
app.include_router(alerts_router.router, prefix="/api")


@app.get("/")
def health_check():
    return {"status": "ok", "service": "QUANTIS Trading Platform API"}


@app.on_event("startup")
async def startup():
    init_db()
    await connector.initialize()
    _seed_admin()
    _register_pesapal_ipn()
    asyncio.create_task(_price_ticker())
    asyncio.create_task(bot_engine.bot_loop())


def _register_pesapal_ipn():
    """Registers this backend's IPN endpoint with Pesapal so payment
    confirmations can reach us. Non-fatal on failure — the rest of the app
    (trading, dashboard, etc.) must still start even if payments aren't
    configured yet (e.g. PESAPAL_CONSUMER_KEY not set during early setup)."""
    backend_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("BACKEND_PUBLIC_URL")
    if not backend_url:
        print("[pesapal] No RENDER_EXTERNAL_URL or BACKEND_PUBLIC_URL set — skipping IPN registration "
              "(signup payments won't work until this is configured)")
        return
    try:
        ipn_id = pesapal.ensure_ipn_registered(backend_url)
        print(f"[pesapal] IPN registered successfully (ipn_id={ipn_id}, env={pesapal.PESAPAL_ENVIRONMENT})")
    except Exception as e:  # noqa: BLE001
        print(f"[pesapal] IPN registration failed — signup payments will not work until this is fixed: {e}")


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
async def websocket_endpoint(websocket: WebSocket, session_token: str | None = Cookie(default=None)):
    await ws_manager.connect(websocket, user_id_from_token(session_token))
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
