"""
QUANTIS Bridge — runs on a WINDOWS machine next to your MetaTrader 5 terminal.

It connects OUT to your QUANTIS backend (on Render). Nothing on your PC is
exposed to the internet. The backend asks, the bridge answers:
account info, positions, history, candles, open order, close order.

Requirements: Windows, MetaTrader 5 terminal installed and logged in,
Python 3.9+ and `pip install MetaTrader5`. See README.md.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

VERSION = "1.3"

# --------------------------------------------------------------------------
# Config: environment variables, or a `.env` file next to this script
# --------------------------------------------------------------------------
def _load_env_file():
    # ENV_FILE lets one copy of this script serve many customers on a VPS
    path = os.getenv("ENV_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file()

BACKEND_URL = os.getenv("BACKEND_URL", "").rstrip("/")
BRIDGE_KEY = os.getenv("BRIDGE_KEY", "")
SYMBOL_SUFFIX = os.getenv("SYMBOL_SUFFIX", "")            # e.g. "m" for Exness Standard (XAUUSDm)
SYMBOL_MAP = json.loads(os.getenv("SYMBOL_MAP", "{}") or "{}")  # e.g. {"NAS100": "USTEC"}
MAX_LOT = float(os.getenv("MAX_LOT", "1.0"))               # hard cap per order
ALLOW_LIVE = os.getenv("ALLOW_LIVE", "0") == "1"           # must be explicitly enabled for real money
ALLOW_TRADING = os.getenv("ALLOW_TRADING", "1") == "1"     # set 0 for read-only
MT5_PATH = os.getenv("MT5_PATH", "")                       # optional path to terminal64.exe
MT5_LOGIN = os.getenv("MT5_LOGIN", "")                     # optional: let the bridge log the terminal in itself (VPS)
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")
MT5_PORTABLE = os.getenv("MT5_PORTABLE", "0") == "1"       # keep this terminal's data in its own folder
MAGIC = 20260101

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover
    mt5 = None


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------
# Symbol helpers
# --------------------------------------------------------------------------
def to_broker(sym: str) -> str:
    sym = sym.upper()
    if sym in SYMBOL_MAP:
        return SYMBOL_MAP[sym]
    return sym + SYMBOL_SUFFIX


def from_broker(sym: str) -> str:
    for k, v in SYMBOL_MAP.items():
        if v == sym:
            return k
    if SYMBOL_SUFFIX and sym.endswith(SYMBOL_SUFFIX):
        return sym[: -len(SYMBOL_SUFFIX)]
    return sym


def ensure_symbol(broker_sym: str):
    info = mt5.symbol_info(broker_sym)
    if info is None:
        raise RuntimeError(f"Symbol '{broker_sym}' not found in MT5. Check SYMBOL_SUFFIX / SYMBOL_MAP.")
    if not info.visible and not mt5.symbol_select(broker_sym, True):
        raise RuntimeError(f"Could not enable symbol '{broker_sym}' in Market Watch")
    return info


def fill_mode(info):
    """Pick a filling mode the broker supports for this symbol."""
    modes = info.filling_mode
    if modes & 2:
        return mt5.ORDER_FILLING_IOC
    if modes & 1:
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN


def account_kind() -> str:
    acc = mt5.account_info()
    if acc is None:
        return "unknown"
    return {mt5.ACCOUNT_TRADE_MODE_DEMO: "demo", mt5.ACCOUNT_TRADE_MODE_CONTEST: "contest",
            mt5.ACCOUNT_TRADE_MODE_REAL: "real"}.get(acc.trade_mode, "unknown")


def trading_allowed() -> tuple[bool, str]:
    if not ALLOW_TRADING:
        return False, "Trading is disabled in the bridge (ALLOW_TRADING=0)"
    if account_kind() == "real" and not ALLOW_LIVE:
        return False, "This is a REAL account and ALLOW_LIVE=1 is not set in the bridge"
    return True, ""


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
TF = {}


def _tf(name):
    if not TF:
        TF.update({"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
                   "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
                   "D1": mt5.TIMEFRAME_D1})
    return TF.get(name, mt5.TIMEFRAME_M15)


def op_account(_a):
    i = mt5.account_info()
    if i is None:
        raise RuntimeError("MT5 account_info() is empty — is the terminal logged in?")
    return {"balance": i.balance, "equity": i.equity, "margin": i.margin, "free_margin": i.margin_free,
            "margin_level": i.margin_level, "currency": i.currency, "leverage": i.leverage,
            "server": i.server, "mock": False}


def op_positions(_a):
    out = []
    for p in (mt5.positions_get() or []):
        out.append({"ticket": p.ticket, "symbol": from_broker(p.symbol),
                    "type": "BUY" if p.type == 0 else "SELL", "volume": p.volume,
                    "open_price": p.price_open, "current_price": p.price_current, "profit": p.profit,
                    "sl": p.sl, "tp": p.tp, "swap": p.swap, "opened_ts": int(p.time)})
    return out


def _deal_reason(d):
    r = getattr(d, "reason", None)
    if r == getattr(mt5, "DEAL_REASON_SL", -1):
        return "SL"
    if r == getattr(mt5, "DEAL_REASON_TP", -1):
        return "TP"
    if r in (getattr(mt5, "DEAL_REASON_CLIENT", -2), getattr(mt5, "DEAL_REASON_MOBILE", -3), getattr(mt5, "DEAL_REASON_WEB", -4)):
        return "MANUAL"
    return "OTHER"


def op_history(a):
    days = int(a.get("days", 30))
    deals = mt5.history_deals_get(datetime.now() - timedelta(days=days), datetime.now() + timedelta(days=1)) or []
    out = []
    for d in deals:
        if not d.symbol or d.entry != mt5.DEAL_ENTRY_OUT:   # closed-trade results only
            continue
        # A closing deal runs opposite to the position, so flip to get the trade direction.
        out.append({"ticket": d.ticket, "symbol": from_broker(d.symbol),
                    "type": "SELL" if d.type == 0 else "BUY", "volume": d.volume,
                    "profit": d.profit + d.commission + d.swap,
                    "position": d.position_id, "price": d.price, "reason": _deal_reason(d),
                    "closed_at": datetime.fromtimestamp(d.time).isoformat()})
    return out


def op_rates(a):
    sym = to_broker(a["symbol"])
    ensure_symbol(sym)
    rates = mt5.copy_rates_from_pos(sym, _tf(a.get("timeframe", "M15")), 0, int(a.get("count", 100)))
    if rates is None:
        return []
    return [{"time": int(r["time"]), "open": float(r["open"]), "high": float(r["high"]),
             "low": float(r["low"]), "close": float(r["close"]), "volume": int(r["tick_volume"])}
            for r in rates]


def op_symbol_specs(a):
    info = ensure_symbol(to_broker(a["symbol"]))
    tick_value = info.trade_tick_value_loss or info.trade_tick_value
    return {"tick_size": info.trade_tick_size, "tick_value": tick_value,
            "volume_min": info.volume_min, "volume_step": info.volume_step,
            "volume_max": info.volume_max, "digits": info.digits}


def _norm_volume(info, vol):
    step = info.volume_step or 0.01
    vol = round(round(vol / step) * step, 8)
    return max(info.volume_min, min(vol, info.volume_max))


def op_open(a):
    ok, why = trading_allowed()
    if not ok:
        return {"success": False, "error": why}
    sym = to_broker(a["symbol"])
    info = ensure_symbol(sym)
    direction = a["direction"].upper()
    if direction not in ("BUY", "SELL"):
        return {"success": False, "error": f"Bad direction '{direction}'"}
    vol = float(a["volume"])
    if vol <= 0:
        return {"success": False, "error": "Volume must be above 0"}
    if vol > MAX_LOT:
        return {"success": False, "error": f"Volume {vol} is above the bridge limit MAX_LOT={MAX_LOT}"}
    vol = _norm_volume(info, vol)
    tick = mt5.symbol_info_tick(sym)
    if tick is None:
        return {"success": False, "error": "No price available right now (market closed?)"}
    price = tick.ask if direction == "BUY" else tick.bid
    digits = info.digits
    req = {
        "action": mt5.TRADE_ACTION_DEAL, "symbol": sym, "volume": vol,
        "type": mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL,
        "price": price, "deviation": 20, "magic": MAGIC, "comment": "QUANTIS",
        "type_time": mt5.ORDER_TIME_GTC, "type_filling": fill_mode(info),
    }
    if a.get("sl"):
        req["sl"] = round(float(a["sl"]), digits)
    if a.get("tp"):
        req["tp"] = round(float(a["tp"]), digits)
    res = mt5.order_send(req)
    if res is None:
        return {"success": False, "error": f"order_send failed: {mt5.last_error()}"}
    done = res.retcode == mt5.TRADE_RETCODE_DONE
    out = {"success": done, "ticket": res.order, "symbol": a["symbol"].upper(), "type": direction,
           "volume": vol, "price": res.price or price, "sl": a.get("sl"), "tp": a.get("tp"),
           "retcode": res.retcode, "mock": False}
    if not done:
        out["error"] = f"MT5 rejected the order: {res.comment} (code {res.retcode})"
    return out


def op_close(a):
    ok, why = trading_allowed()
    if not ok:
        return {"success": False, "error": why}
    ticket = int(a["ticket"])
    pos = mt5.positions_get(ticket=ticket)
    if not pos:
        return {"success": False, "error": "Position not found (already closed?)"}
    p = pos[0]
    info = ensure_symbol(p.symbol)
    tick = mt5.symbol_info_tick(p.symbol)
    if tick is None:
        return {"success": False, "error": "No price available right now"}
    is_buy = p.type == 0
    req = {
        "action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume,
        "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY, "position": ticket,
        "price": tick.bid if is_buy else tick.ask, "deviation": 20, "magic": MAGIC,
        "comment": "QUANTIS close", "type_time": mt5.ORDER_TIME_GTC, "type_filling": fill_mode(info),
    }
    res = mt5.order_send(req)
    if res is None:
        return {"success": False, "error": f"order_send failed: {mt5.last_error()}"}
    done = res.retcode == mt5.TRADE_RETCODE_DONE
    out = {"success": done, "ticket": ticket, "retcode": res.retcode, "mock": False}
    if not done:
        out["error"] = f"MT5 rejected the close: {res.comment} (code {res.retcode})"
    return out


def op_modify(a):
    """Move the stop-loss and/or take-profit of an open position."""
    ok, why = trading_allowed()
    if not ok:
        return {"success": False, "error": why}
    ticket = int(a["ticket"])
    pos = mt5.positions_get(ticket=ticket)
    if not pos:
        return {"success": False, "error": "Position not found (already closed?)"}
    p = pos[0]
    info = ensure_symbol(p.symbol)
    sl = float(a["sl"]) if a.get("sl") not in (None, "") else p.sl
    tp = float(a["tp"]) if a.get("tp") not in (None, "") else p.tp
    sl, tp = round(sl, info.digits), round(tp, info.digits)
    req = {"action": mt5.TRADE_ACTION_SLTP, "symbol": p.symbol, "position": ticket,
           "sl": sl, "tp": tp, "magic": MAGIC}
    res = mt5.order_send(req)
    if res is None:
        return {"success": False, "error": f"order_send failed: {mt5.last_error()}"}
    done = res.retcode == mt5.TRADE_RETCODE_DONE
    out = {"success": done, "ticket": ticket, "sl": sl, "tp": tp, "retcode": res.retcode}
    if not done:
        out["error"] = f"MT5 rejected the change: {res.comment} (code {res.retcode})"
    return out


OPS = {"account": op_account, "positions": op_positions, "history": op_history,
       "rates": op_rates, "symbol_specs": op_symbol_specs, "open": op_open, "close": op_close, "modify": op_modify, "ping": lambda a: {"pong": True}}


def handle(cmd: dict) -> dict:
    """Run one command; always returns a result envelope (never raises)."""
    cid = cmd.get("id")
    op = cmd.get("op")
    try:
        if op in ("open", "close", "modify") and cmd.get("ttl", 1) <= 0:
            return {"id": cid, "ok": False, "error": "Command expired before it could run — NOT executed"}
        fn = OPS.get(op)
        if fn is None:
            return {"id": cid, "ok": False, "error": f"Unknown operation '{op}'"}
        return {"id": cid, "ok": True, "data": fn(cmd.get("args") or {})}
    except Exception as e:  # noqa: BLE001
        return {"id": cid, "ok": False, "error": f"{type(e).__name__}: {e}"}


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------
def http(method, path, body=None, timeout=35):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{BACKEND_URL}/api/bridge{path}", data=data, method=method,
        headers={"X-Bridge-Key": BRIDGE_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def post_result(envelope):
    for attempt in range(3):
        try:
            http("POST", "/result", envelope, timeout=20)
            return
        except Exception as e:  # noqa: BLE001
            log(f"could not send result (try {attempt + 1}/3): {e}")
            time.sleep(1)


def hello():
    acc = mt5.account_info()
    ok, _ = trading_allowed()
    http("POST", "/hello", {"server": acc.server if acc else None, "login": acc.login if acc else None,
                            "account_type": account_kind(), "trading_enabled": ok, "version": VERSION})


def main():
    if mt5 is None:
        sys.exit("MetaTrader5 package missing. Run: pip install MetaTrader5  (Windows only)")
    if not BACKEND_URL or not BRIDGE_KEY:
        sys.exit("Set BACKEND_URL and BRIDGE_KEY (in .env or environment). See README.md")

    kw = {}
    if MT5_PATH: kw["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        kw.update(login=int(MT5_LOGIN), password=MT5_PASSWORD, server=MT5_SERVER)
    if MT5_PORTABLE: kw["portable"] = True
    ok = mt5.initialize(**kw)
    if not ok:
        sys.exit(f"Could not start/attach to MT5: {mt5.last_error()}. Check the MT5 login/server, or open the terminal and log in first.")
    acc = mt5.account_info()
    kind = account_kind()
    log(f"MT5 connected: login={acc.login if acc else '?'} server={acc.server if acc else '?'} type={kind}")
    allowed, why = trading_allowed()
    log("Trading ENABLED" if allowed else f"Trading DISABLED — {why}")
    log(f"Backend: {BACKEND_URL}   MAX_LOT={MAX_LOT}   suffix='{SYMBOL_SUFFIX}'")

    backoff = 2
    last_hello = 0.0
    while True:
        try:
            if time.time() - last_hello > 300:
                hello()
                last_hello = time.time()
            resp = http("GET", "/poll?wait=20", timeout=35)
            backoff = 2
            for cmd in resp.get("commands", []):
                envelope = handle(cmd)
                # Reply on a side thread so we can immediately long-poll again.
                threading.Thread(target=post_result, args=(envelope,), daemon=True).start()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("Backend rejected BRIDGE_KEY (401). It must equal BRIDGE_SECRET on Render.")
            log(f"backend error {e.code}; retrying in {backoff}s")
            time.sleep(backoff); backoff = min(backoff * 2, 30)
        except KeyboardInterrupt:
            log("stopping"); break
        except Exception as e:  # noqa: BLE001
            log(f"connection problem: {e}; retrying in {backoff}s")
            time.sleep(backoff); backoff = min(backoff * 2, 30)
    mt5.shutdown()


if __name__ == "__main__":
    main()
