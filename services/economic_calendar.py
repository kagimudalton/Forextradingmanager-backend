"""
economic_calendar.py

Upcoming macro events. Uses Finnhub's free economic calendar endpoint if
FINNHUB_API_KEY is set (sign up free at https://finnhub.io, no card
required). Falls back to realistic mock events otherwise.
"""
from __future__ import annotations

import os
import urllib.request
import urllib.error
import json
from datetime import datetime, timedelta

FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY")
FINNHUB_URL = "https://finnhub.io/api/v1/calendar/economic"


def get_upcoming_events(days: int = 7) -> list[dict]:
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
            "impact": impact, "actual": None, "forecast": forecast, "previous": previous,
        })
    events.sort(key=lambda e: e["time"])
    return events
