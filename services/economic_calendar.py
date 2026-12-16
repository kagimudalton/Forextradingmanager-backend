"""
economic_calendar.py

Upcoming macro events, in this order:
  1. A free weekly calendar feed (no key needed), cached 30 minutes. Currency
     codes (USD, EUR ...) match the symbols the bot trades.
  2. Finnhub, if FINNHUB_API_KEY is set — note Finnhub's economic calendar is a
     paid product, so a free key will not work and this falls through.
  3. Realistic MOCK events so the Calendar page is never empty. Mock events are
     flagged (source="sample") and the bot never acts on them.
"""
from __future__ import annotations

import os
import urllib.request
import urllib.error
import json
from datetime import datetime, timedelta

FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY")
FINNHUB_URL = "https://finnhub.io/api/v1/calendar/economic"


FREE_FEED_URL = os.getenv("CALENDAR_FEED_URL", "https://nfs.faireconomy.media/ff_calendar_thisweek.json")
_FEED = {"at": 0.0, "events": None}


def _fetch_free_feed() -> list[dict] | None:
    """This week's events from the free feed; None when it can't be reached."""
    import time
    if _FEED["events"] is not None and time.time() - _FEED["at"] < 1800:
        return _FEED["events"]
    try:
        req = urllib.request.Request(FREE_FEED_URL, headers={"user-agent": "Mozilla/5.0 quantis/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = json.loads(resp.read().decode())
        out = []
        for e in raw:
            try:
                dt = datetime.fromisoformat(e["date"])
                if dt.tzinfo:
                    from datetime import timezone
                    dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            except (KeyError, ValueError, TypeError):
                continue
            impact = (e.get("impact") or "low").lower()
            if impact not in ("high", "medium", "low"):
                continue                                   # bank holidays etc.
            out.append({"time": dt.strftime("%Y-%m-%d %H:%M:%S"), "country": (e.get("country") or "").upper(),
                        "event": e.get("title", ""), "impact": impact, "actual": None,
                        "forecast": e.get("forecast") or None, "previous": e.get("previous") or None, "source": "feed"})
        out.sort(key=lambda x: x["time"])
        _FEED["events"], _FEED["at"] = out, time.time()
        return out
    except Exception as ex:  # noqa: BLE001
        print(f"[economic_calendar] free feed failed ({ex})")
        _FEED["at"] = time.time() - 1500                   # retry in ~5 minutes, not every call
        return _FEED["events"]                              # stale copy if we have one


def get_real_events(days: int = 1) -> list[dict] | None:
    """Real events only (never mock). None = no real source available."""
    ev = _fetch_free_feed()
    if ev is None:
        return None
    now = datetime.utcnow()
    end = now + timedelta(days=days)
    return [e for e in ev if now - timedelta(hours=1) <= datetime.strptime(e["time"], "%Y-%m-%d %H:%M:%S") <= end]


def get_upcoming_events(days: int = 7) -> list[dict]:
    real = get_real_events(days)
    if real:
        return real
    if FINNHUB_API_KEY:
        try:
            return _fetch_finnhub(days)
        except Exception as e:  # noqa: BLE001
            print(f"[economic_calendar] Finnhub fetch failed ({e}) — falling back to mock events")
    return _mock_events(days)


def _fetch_finnhub(days: int) -> list[dict]:
    from_date = datetime.utcnow().date().isoformat()
    to_date = (datetime.utcnow() + timedelta(days=days)).date().isoformat()
    url = f"{FINNHUB_URL}?from={from_date}&to={to_date}&token={FINNHUB_API_KEY}"

    with urllib.request.urlopen(url, timeout=10) as resp:
        data = json.loads(resp.read().decode())

    events = data.get("economicCalendar", [])
    out = []
    for e in events:
        out.append({
            "time": e.get("time", ""), "country": e.get("country", ""), "event": e.get("event", ""),
            "impact": (e.get("impact") or "low").lower(), "actual": e.get("actual"),
            "forecast": e.get("estimate"), "previous": e.get("prev"),
        })
    out.sort(key=lambda e: e["time"])
    return out


def _mock_events(days: int) -> list[dict]:
    now = datetime.utcnow()
    templates = [
        ("USD", "Non-Farm Payrolls", "high", "180K", "175K"),
        ("USD", "CPI (YoY)", "high", "3.1%", "3.2%"),
        ("EUR", "ECB Interest Rate Decision", "high", "3.75%", "3.75%"),
        ("GBP", "BOE Interest Rate Decision", "high", "5.00%", "5.00%"),
        ("USD", "FOMC Statement", "high", "-", "-"),
        ("USD", "Unemployment Rate", "medium", "3.9%", "3.8%"),
        ("EUR", "German ZEW Economic Sentiment", "medium", "12.5", "10.1"),
        ("JPY", "BOJ Policy Rate", "medium", "0.10%", "0.10%"),
        ("USD", "Retail Sales (MoM)", "medium", "0.3%", "0.2%"),
        ("GBP", "GDP (QoQ)", "medium", "0.2%", "0.1%"),
        ("USD", "Initial Jobless Claims", "low", "215K", "218K"),
        ("EUR", "Manufacturing PMI", "low", "48.5", "47.9"),
    ]
    events = []
    for i, (country, name, impact, forecast, previous) in enumerate(templates):
        event_time = now + timedelta(days=(i % days) + 1, hours=(i * 3) % 12)
        events.append({
            "time": event_time.strftime("%Y-%m-%d %H:%M:%S"), "country": country, "event": name,
            "impact": impact, "actual": None, "forecast": forecast, "previous": previous, "source": "sample",
        })
    events.sort(key=lambda e: e["time"])
    return events
