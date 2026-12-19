"""
mt5_connector.py

All public methods are `async def` so the same code path works whether the
underlying data source is instant (mock) or a real network round-trip
(MetaApi.cloud). Mode is chosen automatically at startup:

  1. METAAPI_TOKEN + METAAPI_ACCOUNT_ID set  -> real MT5 data via MetaApi.cloud
  2. BRIDGE_SECRET set -> real MT5 data/orders through the QUANTIS Bridge
     program running next to an MT5 terminal on a Windows PC/VPS
     (see /bridge/README.md; works from Render, no MetaApi needed)
  3. MT5_LOGIN set AND the native `MetaTrader5` package is importable
     -> native MT5 (Windows only)
  4. Otherwise -> mock mode: deterministic simulated data.
"""
from __future__ import annotations

import os
import random
import time
from datetime import datetime, timedelta
from typing import Optional

from services.bridge_hub import hubs, BridgeOffline, BridgeError
from services import user_ctx

try:
    import MetaTrader5 as mt5_native  # type: ignore
    NATIVE_MT5_AVAILABLE = True
except ImportError:
    mt5_native = None
    NATIVE_MT5_AVAILABLE = False

try:
    from metaapi_cloud_sdk import MetaApi
    METAAPI_SDK_AVAILABLE = True
except ImportError:
    MetaApi = None
    METAAPI_SDK_AVAILABLE = False

TIMEFRAME_MAP_METAAPI = {
    "M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m",
    "H1": "1h", "H4": "4h", "D1": "1d",
}


class MT5Connector:
    @property
    def connected(self) -> bool:
        # In bridge mode "connected" means the bridge is actually polling us.
        if getattr(self, "mode", "mock") == "bridge":
            return hubs.is_online(user_ctx.get())
        return self._connected

    @connected.setter
    def connected(self, value: bool):
        self._connected = value

    def __init__(self):
        self._connected = False
        self.mode = "mock"
        self._cache: dict = {}
        self.server = "Mock"

        self.metaapi_token = os.getenv("METAAPI_TOKEN")
        self.metaapi_account_id = os.getenv("METAAPI_ACCOUNT_ID")
        self.mt5_login = os.getenv("MT5_LOGIN")
        self.mt5_password = os.getenv("MT5_PASSWORD")
        self.mt5_server = os.getenv("MT5_SERVER")

        self._metaapi_connection = None

        if self.metaapi_token and self.metaapi_account_id and METAAPI_SDK_AVAILABLE:
            self.mode = "metaapi"
        elif os.getenv("BRIDGE_SECRET") or os.getenv("BRIDGE_ENABLED"):
            self.mode = "bridge"
        elif self.mt5_login and NATIVE_MT5_AVAILABLE:
            self.mode = "native"
        else:
            self.mode = "mock"

        self.mock_mode = self.mode == "mock"

    async def initialize(self) -> bool:
        try:
            if self.mode == "metaapi":
                api = MetaApi(token=self.metaapi_token)
                account = await api.metatrader_account_api.get_account(account_id=self.metaapi_account_id)
                connection = account.get_rpc_connection()
                await connection.connect()
                await connection.wait_synchronized()
                self._metaapi_connection = connection
                self._metaapi_account = account
                self.server = getattr(account, "server", "MetaApi")
                self.connected = True
                return True

            if self.mode == "bridge":
                # Nothing to connect to yet: the bridge connects to US.
                self.server = "Bridge (waiting for MT5 bridge…)"
                print("[mt5_connector] bridge mode — waiting for the QUANTIS Bridge to connect")
                return True

            if self.mode == "native":
                ok = mt5_native.initialize()
                if ok and self.mt5_password and self.mt5_server:
                    ok = mt5_native.login(int(self.mt5_login), password=self.mt5_password, server=self.mt5_server)
                self.connected = bool(ok)
                self.server = self.mt5_server or "MT5"
                return self.connected

            self.connected = True
            self.server = "MockBroker-Demo"
            return True

        except Exception as e:  # noqa: BLE001
            print(f"[mt5_connector] initialize() failed in mode={self.mode}: {e} — falling back to mock")
            self.mode = "mock"
            self.mock_mode = True
            self.connected = True
            self.server = "MockBroker-Demo"
            return True

    # ------------------------------------------------------------------
    # Bridge mode helpers
    # ------------------------------------------------------------------
    _STALE_MAX = 90.0   # seconds a cached answer may be reused when the bridge is offline
    _TTL = {"account": 2.0, "positions": 2.0, "history": 30.0, "rates": 15.0}

    @staticmethod
    def _uid():
        return user_ctx.get()

    async def _acct_call(self, op, args=None, timeout=None):
        """An ACCOUNT operation: always goes to the current user's own bridge.
        With no user known it fails (never falls back to somebody else's account)."""
        uid = user_ctx.get()
        if uid is None:
            raise BridgeOffline("No user selected for this MT5 action")
        kw = {} if timeout is None else {"timeout": timeout}
        return await hubs.get(uid).call(op, args, **kw)

    async def _mkt_call(self, op, args=None, timeout=None):
        """MARKET DATA (candles): the user's own bridge if online, else any online bridge."""
        h = hubs.pick(user_ctx.get())
        if h is None:
            raise BridgeOffline("MT5 bridge is offline")
        kw = {} if timeout is None else {"timeout": timeout}
        return await h.call(op, args, **kw)

    def _bridge_label(self):
        uid = user_ctx.get()
        info = hubs.info(uid)
        if hubs.is_online(uid):
            kind = info.get("account_type") or "MT5"
            self.server = f"{info.get('server') or 'MT5'} ({kind})"
        else:
            self.server = "Bridge offline — start the MT5 bridge"

    async def _bridge_cached(self, key, kind, op, args, default):
        """Reads go through a short cache so the dashboard/scanner don't
        hammer the bridge. If the bridge is offline we return safe empty
        values (never mock data — mixing fake numbers into a live-looking
        dashboard would be dangerous)."""
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self._TTL[kind]:
            return hit[1]
        try:
            data = await self._acct_call(op, args)
        except (BridgeOffline, BridgeError) as e:
            self._bridge_label()
            if hit and now - hit[0] < self._STALE_MAX:   # briefly stale is OK; old data is not
                return hit[1]
            print(f"[mt5_connector] bridge {op} failed: {e}")
            return default
        self._cache[key] = (now, data)
        self._bridge_label()
        return data

    async def _bridge_rates(self, symbol, timeframe, count):
        key = ("rates", symbol, timeframe)
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < self._TTL["rates"] and len(hit[1]) >= count:
            return hit[1][-count:]
        try:
            data = await self._mkt_call("rates", {"symbol": symbol, "timeframe": timeframe, "count": count})
        except (BridgeOffline, BridgeError) as e:
            self._bridge_label()
            if hit and now - hit[0] < self._STALE_MAX:
                return hit[1][-count:]
            print(f"[mt5_connector] bridge rates failed: {e}")
            return []
        self._cache[key] = (now, data)
        return data

    def data_available(self) -> bool:
        """False when live data can't be trusted right now (bridge offline)."""
        if self.mode == "bridge":
            return hubs.is_online(user_ctx.get())
        return True

    def market_available(self) -> bool:
        """Is ANY bridge online (enough to read candles for scanning)?"""
        if self.mode == "bridge":
            return hubs.any_online()
        return True

    async def get_positions_strict(self) -> list[dict]:
        """Like get_positions() but raises instead of returning an empty
        list when the bridge can't answer. Used where 'no positions' would
        otherwise be misread as 'everything closed'."""
        if self.mode == "bridge":
            data = await self._acct_call("positions", {})
            self._cache[("positions", self._uid())] = (time.time(), data)
            return data
        return await self.get_positions()

    async def get_symbol_specs(self, symbol: str):
        """Contract specs used for risk-based lot sizing (bridge mode only).
        Returns None when unavailable, so callers fall back."""
        if self.mode != "bridge":
            return None
        key = ("specs", symbol, self._uid())
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        try:
            data = await self._acct_call("symbol_specs", {"symbol": symbol})
        except (BridgeOffline, BridgeError):
            return None
        self._cache[key] = (time.time(), data)
        return data

    async def shutdown(self):
        if self.mode == "native" and NATIVE_MT5_AVAILABLE:
            mt5_native.shutdown()
        self.connected = False

    async def get_account(self) -> dict:
        if self.mode == "bridge":
            data = await self._bridge_cached(
                ("account", self._uid()), "account", "account", {},
                {"balance": 0, "equity": 0, "margin": 0, "free_margin": 0, "margin_level": 0,
                 "currency": "USD", "leverage": 0, "server": "Bridge offline", "mock": False,
                 "bridge_offline": True},
            )
            return data
        if self.mode == "metaapi":
            info = await self._metaapi_connection.get_account_information()
            return {
                "balance": info["balance"], "equity": info["equity"],
                "margin": info.get("margin", 0), "free_margin": info.get("freeMargin", 0),
                "margin_level": info.get("marginLevel", 0), "currency": info.get("currency", "USD"),
                "leverage": info.get("leverage", 0), "server": self.server, "mock": False,
            }
        if self.mode == "native":
            info = mt5_native.account_info()
            if info is None:
                raise RuntimeError("MT5 account_info() returned None - not connected")
            return {
                "balance": info.balance, "equity": info.equity, "margin": info.margin,
                "free_margin": info.margin_free, "margin_level": info.margin_level,
                "currency": info.currency, "leverage": info.leverage, "server": info.server, "mock": False,
            }
        return {
            "balance": 10432.55, "equity": 10611.20, "margin": 210.00,
            "free_margin": 10401.20, "margin_level": 5053.9, "currency": "USD",
            "leverage": 100, "server": "MockBroker-Demo", "mock": True,
        }

    async def get_positions(self) -> list[dict]:
        if self.mode == "bridge":
            return await self._bridge_cached(("positions", self._uid()), "positions", "positions", {}, [])
        if self.mode == "metaapi":
            positions = await self._metaapi_connection.get_positions()
            return [{
                "ticket": p["id"], "symbol": p["symbol"],
                "type": "BUY" if p["type"] == "POSITION_TYPE_BUY" else "SELL",
                "volume": p["volume"], "open_price": p["openPrice"],
                "current_price": p["currentPrice"], "profit": p["profit"],
            } for p in positions]
        if self.mode == "native":
            positions = mt5_native.positions_get()
            if positions is None:
                return []
            return [{
                "ticket": p.ticket, "symbol": p.symbol, "type": "BUY" if p.type == 0 else "SELL",
                "volume": p.volume, "open_price": p.price_open, "current_price": p.price_current,
                "profit": p.profit,
            } for p in positions]
        return [
            {"ticket": 1001, "symbol": "XAUUSD", "type": "BUY", "volume": 0.10,
             "open_price": 2385.20, "current_price": 2391.75, "profit": 65.50},
            {"ticket": 1002, "symbol": "EURUSD", "type": "SELL", "volume": 0.25,
             "open_price": 1.0862, "current_price": 1.0849, "profit": 32.50},
        ]

    async def get_history(self, days: int = 30) -> list[dict]:
        if self.mode == "bridge":
            return await self._bridge_cached(("history", days, self._uid()), "history", "history", {"days": days}, [])
        if self.mode == "metaapi":
            start_time = datetime.utcnow() - timedelta(days=days)
            deals = await self._metaapi_connection.get_deals_by_time_range(start_time, datetime.utcnow())
            return [{
                "ticket": d.get("id"), "symbol": d.get("symbol", ""),
                "type": "BUY" if d.get("type") == "DEAL_TYPE_BUY" else "SELL",
                "volume": d.get("volume", 0), "profit": d.get("profit", 0),
                "closed_at": str(d.get("time", "")),
            } for d in deals if d.get("symbol")]
        if self.mode == "native":
            date_from = datetime.now() - timedelta(days=days)
            deals = mt5_native.history_deals_get(date_from, datetime.now())
            if deals is None:
                return []
            return [{
                "ticket": d.ticket, "symbol": d.symbol, "type": "BUY" if d.type == 0 else "SELL",
                "volume": d.volume, "profit": d.profit, "closed_at": datetime.fromtimestamp(d.time).isoformat(),
                "position": getattr(d, "position_id", None),
            } for d in deals]
        base = datetime.utcnow()
        return [{
            "ticket": 900 + i, "symbol": random.choice(["XAUUSD", "EURUSD", "NAS100"]),
            "type": random.choice(["BUY", "SELL"]), "volume": round(random.uniform(0.05, 0.5), 2),
            "profit": round(random.uniform(-40, 90), 2), "closed_at": (base - timedelta(days=i)).isoformat(),
        } for i in range(10)]

    async def get_rates(self, symbol: str, timeframe: str = "M15", count: int = 100) -> list[dict]:
        if self.mode == "bridge":
            return await self._bridge_rates(symbol, timeframe, count)
        if self.mode == "metaapi":
            tf = TIMEFRAME_MAP_METAAPI.get(timeframe, "15m")
            raw = await self._metaapi_account.get_historical_candles(symbol=symbol, timeframe=tf, limit=count)
            return [{
                "time": int(c["time"].timestamp()) if hasattr(c["time"], "timestamp") else c["time"],
                "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"],
                "volume": c.get("tickVolume", 0),
            } for c in raw]
        if self.mode == "native":
            tf_map = {
                "M1": mt5_native.TIMEFRAME_M1, "M5": mt5_native.TIMEFRAME_M5, "M15": mt5_native.TIMEFRAME_M15,
                "M30": mt5_native.TIMEFRAME_M30, "H1": mt5_native.TIMEFRAME_H1, "H4": mt5_native.TIMEFRAME_H4,
                "D1": mt5_native.TIMEFRAME_D1,
            }
            rates = mt5_native.copy_rates_from_pos(symbol, tf_map.get(timeframe, mt5_native.TIMEFRAME_M15), 0, count)
            if rates is None:
                return []
            return [{
                "time": int(r["time"]), "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"]), "volume": int(r["tick_volume"]),
            } for r in rates]
        return self._mock_rates(symbol, count)

    async def get_long_rates(self, symbol: str, timeframe: str, count: int) -> list[dict]:
        """Long candle history for backtests. Bypasses the short live-data cache
        (so it never replaces what the bot is using) and allows a slow answer."""
        if self.mode == "bridge":
            try:
                return await self._mkt_call("rates", {"symbol": symbol, "timeframe": timeframe, "count": int(count)}, timeout=60)
            except (BridgeOffline, BridgeError) as e:
                print(f"[mt5_connector] bridge history failed: {e}")
                return []
        return await self.get_rates(symbol, timeframe=timeframe, count=count)

    def _mock_rates(self, symbol: str, count: int) -> list[dict]:
        seed = sum(ord(c) for c in symbol)
        rng = random.Random(seed + int(time.time() // 3600))
        base_prices = {"XAUUSD": 2390.0, "EURUSD": 1.086, "NAS100": 19800.0, "GBPUSD": 1.271,
                        "USDJPY": 155.2, "USDCHF": 0.905, "AUDUSD": 0.658, "NZDUSD": 0.605,
                        "USDCAD": 1.365, "US30": 39500.0, "SPX500": 5450.0, "XAGUSD": 29.4,
                        "BTCUSD": 63500.0, "ETHUSD": 3400.0}
        price = base_prices.get(symbol, 100.0)
        candles = []
        now = int(time.time())
        for i in range(count):
            change = rng.uniform(-0.4, 0.45) * (price * 0.0015)
            open_p = price
            close_p = price + change
            high_p = max(open_p, close_p) + abs(change) * rng.uniform(0.1, 0.5)
            low_p = min(open_p, close_p) - abs(change) * rng.uniform(0.1, 0.5)
            candles.append({
                "time": now - (count - i) * 900,
                "open": round(open_p, 4), "high": round(high_p, 4),
                "low": round(low_p, 4), "close": round(close_p, 4),
                "volume": rng.randint(50, 500),
            })
            price = close_p
        return candles

    async def open_trade(self, symbol: str, direction: str, volume: float,
                          sl: Optional[float] = None, tp: Optional[float] = None) -> dict:
        if self.mode == "bridge":
            # Orders are sent exactly once and never retried. If the answer is
            # lost we say so plainly instead of guessing.
            try:
                res = await self._acct_call("open", {
                    "symbol": symbol, "direction": direction, "volume": volume, "sl": sl, "tp": tp})
                self._cache.pop(("positions", self._uid()), None)
                self._cache.pop(("account", self._uid()), None)
                return res
            except BridgeOffline:
                return {"success": False, "error": "MT5 bridge is offline — order NOT sent"}
            except BridgeError as e:
                return {"success": False, "error": f"{e}. Check MT5 to see whether the order went through."}
        if self.mode == "metaapi":
            try:
                if direction == "BUY":
                    result = await self._metaapi_connection.create_market_buy_order(
                        symbol=symbol, volume=volume, stop_loss=sl, take_profit=tp,
                        options={"comment": "QUANTIS order"},
                    )
                else:
                    result = await self._metaapi_connection.create_market_sell_order(
                        symbol=symbol, volume=volume, stop_loss=sl, take_profit=tp,
                        options={"comment": "QUANTIS order"},
                    )
                return {
                    "success": True, "ticket": result.get("orderId") or result.get("positionId"),
                    "symbol": symbol, "type": direction, "volume": volume,
                    "price": result.get("price"), "sl": sl, "tp": tp, "mock": False,
                }
            except Exception as e:  # noqa: BLE001
                return {"success": False, "error": str(e)}

        if self.mode == "native":
            order_type = mt5_native.ORDER_TYPE_BUY if direction == "BUY" else mt5_native.ORDER_TYPE_SELL
            tick = mt5_native.symbol_info_tick(symbol)
            price = tick.ask if direction == "BUY" else tick.bid
            request = {
                "action": mt5_native.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
                "type": order_type, "price": price, "sl": sl or 0.0, "tp": tp or 0.0,
                "deviation": 20, "magic": 20260101, "comment": "QUANTIS order",
                "type_time": mt5_native.ORDER_TIME_GTC, "type_filling": mt5_native.ORDER_FILLING_IOC,
            }
            result = mt5_native.order_send(request)
            return {
                "success": result.retcode == mt5_native.TRADE_RETCODE_DONE, "ticket": result.order,
                "symbol": symbol, "type": direction, "volume": volume, "price": price,
                "sl": sl, "tp": tp, "retcode": result.retcode, "mock": False,
            }

        price = self._mock_rates(symbol, 1)[0]["close"]
        return {
            "success": True, "ticket": random.randint(100000, 999999),
            "symbol": symbol, "type": direction, "volume": volume,
            "price": price, "sl": sl, "tp": tp, "mock": True,
        }

    async def close_trade(self, ticket) -> dict:
        if self.mode == "bridge":
            try:
                res = await self._acct_call("close", {"ticket": int(ticket)})
                self._cache.pop(("positions", self._uid()), None)
                self._cache.pop(("account", self._uid()), None)
                return res
            except BridgeOffline:
                return {"success": False, "error": "MT5 bridge is offline — close NOT sent"}
            except BridgeError as e:
                return {"success": False, "error": f"{e}. Check MT5 to see whether the position closed."}
        if self.mode == "metaapi":
            try:
                await self._metaapi_connection.close_position(position_id=str(ticket))
                return {"success": True, "ticket": ticket, "mock": False}
            except Exception as e:  # noqa: BLE001
                return {"success": False, "error": str(e)}
        if self.mode == "native":
            positions = mt5_native.positions_get(ticket=ticket)
            if not positions:
                return {"success": False, "error": "Position not found"}
            pos = positions[0]
            close_type = mt5_native.ORDER_TYPE_SELL if pos.type == 0 else mt5_native.ORDER_TYPE_BUY
            tick = mt5_native.symbol_info_tick(pos.symbol)
            price = tick.bid if pos.type == 0 else tick.ask
            request = {
                "action": mt5_native.TRADE_ACTION_DEAL, "symbol": pos.symbol, "volume": pos.volume,
                "type": close_type, "position": ticket, "price": price, "deviation": 20,
                "magic": 20260101, "comment": "QUANTIS close",
                "type_time": mt5_native.ORDER_TIME_GTC, "type_filling": mt5_native.ORDER_FILLING_IOC,
            }
            result = mt5_native.order_send(request)
            return {"success": result.retcode == mt5_native.TRADE_RETCODE_DONE, "ticket": ticket, "retcode": result.retcode}
        return {"success": True, "ticket": ticket, "mock": True}


    async def modify_trade(self, ticket, sl=None, tp=None) -> dict:
        """Move SL and/or TP of an open position. Never retried automatically."""
        if self.mode == "bridge":
            try:
                res = await self._acct_call("modify", {"ticket": int(ticket), "sl": sl, "tp": tp})
                self._cache.pop(("positions", self._uid()), None)
                return res
            except BridgeOffline:
                return {"success": False, "error": "MT5 bridge is offline — change NOT sent"}
            except BridgeError as e:
                msg = str(e)
                if "Unknown operation" in msg:
                    return {"success": False, "error": "Your MT5 bridge is out of date (needs v1.2). Update it to move stops.", "needs_bridge_update": True}
                return {"success": False, "error": msg}
        if self.mode == "metaapi":
            try:
                await self._metaapi_connection.modify_position(position_id=str(ticket), stop_loss=sl, take_profit=tp)
                return {"success": True, "ticket": ticket, "sl": sl, "tp": tp}
            except Exception as e:  # noqa: BLE001
                return {"success": False, "error": str(e)}
        if self.mode == "native":
            pos = mt5_native.positions_get(ticket=ticket)
            if not pos:
                return {"success": False, "error": "Position not found"}
            p = pos[0]
            request = {"action": mt5_native.TRADE_ACTION_SLTP, "symbol": p.symbol, "position": ticket,
                       "sl": sl if sl is not None else p.sl, "tp": tp if tp is not None else p.tp, "magic": 20260101}
            result = mt5_native.order_send(request)
            return {"success": result.retcode == mt5_native.TRADE_RETCODE_DONE, "ticket": ticket, "sl": sl, "tp": tp}
        return {"success": True, "ticket": ticket, "sl": sl, "tp": tp, "mock": True}


connector = MT5Connector()
