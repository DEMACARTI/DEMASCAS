"""
DEMASCAS — actuators/smart_search.py
The voice-facing search tools: smart_search (a checked answer with sources — core/research.py), weather
(wttr.in) and news (core/research.py, news kind).
"""

from __future__ import annotations

import requests

_HTTP_TIMEOUT = 10
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


def smart_search(query: str, depth: str = "quick") -> str:
    """Answer a question from the web: search (Google in your Brave + DuckDuckGo), read the best pages, and answer
    with every sentence checked against its source (core/research.py). Repeat questions come from the cache."""
    from core.research import answer
    a = answer(query, depth=depth if depth in ("quick", "deep") else "quick")
    return a["text"]


# ═══════════════════════════════════════════════════════════════════════
# Convenience wrappers
# ═══════════════════════════════════════════════════════════════════════

def get_weather(location: str = "") -> str:
    """
    Get current weather for a location using wttr.in (free, no API key).

    Args:
        location: City name or coordinates. If empty, uses IP geolocation.

    Returns:
        Weather summary string, or error with [-] prefix.
    """
    print(f"[WEATHER] Location: '{location or 'auto-detect'}'")
    try:
        url = f"https://wttr.in/{requests.utils.quote(location)}?format=j1"
        resp = requests.get(url, timeout=_HTTP_TIMEOUT, headers=_HEADERS)
        resp.raise_for_status()
        data = resp.json()

        current = data.get("current_condition", [{}])[0]
        area = data.get("nearest_area", [{}])[0]

        city = area.get("areaName", [{}])[0].get("value", location or "your location")
        temp_c = current.get("temp_C", "?")
        feels_like = current.get("FeelsLikeC", "?")
        desc = current.get("weatherDesc", [{}])[0].get("value", "Unknown")
        humidity = current.get("humidity", "?")
        wind_kmph = current.get("windspeedKmph", "?")

        return (
            f"Weather in {city}: {desc}, {temp_c}°C (feels like {feels_like}°C), "
            f"humidity {humidity}%, wind {wind_kmph} km/h"
        )
    except Exception as e:
        return f"[-] Weather lookup failed: {e}"


def get_news(topic: str = "", max_results: int = 5) -> str:
    """Latest headlines (DuckDuckGo News via core/research.py), newest sources first."""
    from core.research import search
    found = search(topic or "top news today", k=min(max_results, 10), kind="news")
    if not found["results"]:
        return f"No news found for '{topic}'." if topic else "No news headlines available."
    lines = [f"News headlines" + (f" for '{topic}'" if topic else "") + ":\n"]
    for i, r in enumerate(found["results"][:max_results], 1):
        lines += [f"{i}. {r.get('title', '')}"] + ([f"   Date: {r['date']}"] if r.get("date") else []) + \
                 [f"   Source: {r['domain']}", ""]
    return "\n".join(lines).strip()
