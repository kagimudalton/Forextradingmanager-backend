"""
bot_config.py — every knob the auto-bot exposes, with safe bounds.

Stored per user as a JSON blob of overrides (table `bot_config`). Anything not
overridden uses DEFAULTS. Values are validated and clamped on save, so a bad
request can never put the bot outside these limits.
"""
from __future__ import annotations

import json

from db.database import get_db

# key: (default, min, max, type, label)
SPEC: dict[str, tuple] = {
    # --- entry quality
    "min_confidence":   (72,   55,  95,  int,   "Minimum signal confidence (%)"),
    "sessions_only":    (True, None, None, bool, "Trade only London/New York hours"),
    "avoid_news":       (True, None, None, bool, "Pause 30 min either side of high-impact news"),
    "ema200_filter":    (True, None, None, bool, "Only trade with the H1 200 EMA (buy above it, sell below it)"),
    "h4_filter":        (True, None, None, bool, "Skip trades that fight the 4-hour trend"),
    "trade_ranges":     (False, None, None, bool, "Also trade sideways markets (Range Fade) — riskier"),
    # --- which pairs may trade
    "trade_xauusd":     (True, None, None, bool, "Trade XAUUSD (gold)"),
    "trade_eurusd":     (True, None, None, bool, "Trade EURUSD"),
    "trade_gbpusd":     (True, None, None, bool, "Trade GBPUSD"),
    "trade_usdjpy":     (True, None, None, bool, "Trade USDJPY"),
    "trade_nas100":     (True, None, None, bool, "Trade NAS100"),
    "trade_btcusd":     (True, None, None, bool, "Trade BTCUSD (Bitcoin)"),
    # --- reward : risk
    "rr_target":        (2.0,  1.2,  4.0, float, "Target reward : risk (R)"),
    "min_rr":           (1.5,  1.0,  3.0, float, "Skip trades with less than this R of room"),
    "sl_atr_mult":      (1.5,  0.8,  3.0, float, "Stop-loss width (x ATR)"),
    # --- protecting profit
    "breakeven":        (True, None, None, bool, "Move stop to break-even after a gain"),
    "breakeven_at_r":   (1.0,  0.5,  2.0, float, "…once profit reaches (R)"),
    "trailing":         (True, None, None, bool, "Trail the stop behind price"),
    "trail_start_r":    (1.5,  0.8,  4.0, float, "…starting at profit (R)"),
    "trail_atr_mult":   (1.2,  0.6,  3.0, float, "…keeping this distance (x ATR)"),
    # --- duration
    "max_hours":        (6.0,  1.0,  24.0, float, "Close any bot trade after (hours)"),
    "stale_hours":      (2.5,  0.5,  12.0, float, "Close a trade going nowhere after (hours)"),
    # --- safety net
    "daily_loss_pct":   (3.0,  0.5,  10.0, float, "Stop for the day after losing (% of balance)"),
    "max_trades_day":   (6,    1,    30,  int,   "Max new trades per day"),
    "max_open":         (2,    1,    10,  int,   "Max trades open at once"),
    "loss_streak_pause": (2,   1,    6,   int,   "Pause after this many losses in a row"),
    "pause_minutes":    (120,  15,   1440, int,  "…for how long (minutes)"),
    "symbol_cooldown_h": (3.0, 0.0,  24.0, float, "Wait this long before re-entering a symbol that just lost (hours)"),
    "recovery_risk":    (0.5,  0.25, 1.0, float, "Risk multiplier after a loss today (1 = no reduction)"),
}

DEFAULTS = {k: v[0] for k, v in SPEC.items()}


def _coerce(key: str, value):
    default, lo, hi, typ, _ = SPEC[key]
    if typ is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    try:
        v = typ(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def load(user_id: int) -> dict:
    cfg = dict(DEFAULTS)
    try:
        with get_db() as conn:
            row = conn.execute("SELECT cfg FROM bot_config WHERE user_id = ?", (user_id,)).fetchone()
        if row and row["cfg"]:
            for k, v in json.loads(row["cfg"]).items():
                if k in SPEC:
                    cfg[k] = _coerce(k, v)
    except Exception as e:  # noqa: BLE001 — never let a bad row stop the bot
        print(f"[bot_config] load failed for user {user_id}: {e}")
    return cfg


def save(user_id: int, updates: dict) -> dict:
    cfg = load(user_id)
    for k, v in (updates or {}).items():
        if k in SPEC:
            cfg[k] = _coerce(k, v)
    overrides = {k: v for k, v in cfg.items() if v != DEFAULTS[k]}
    with get_db() as conn:
        conn.execute(
            "INSERT INTO bot_config (user_id, cfg, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET cfg = excluded.cfg, updated_at = excluded.updated_at",
            (user_id, json.dumps(overrides)),
        )
    return cfg


def reset(user_id: int) -> dict:
    with get_db() as conn:
        conn.execute("DELETE FROM bot_config WHERE user_id = ?", (user_id,))
    return dict(DEFAULTS)


def describe() -> list[dict]:
    """Field metadata for the dashboard form."""
    out = []
    for k, (default, lo, hi, typ, label) in SPEC.items():
        out.append({"key": k, "label": label, "default": default, "min": lo, "max": hi,
                    "type": "bool" if typ is bool else "int" if typ is int else "float"})
    return out
