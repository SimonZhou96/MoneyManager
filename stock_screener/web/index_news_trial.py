"""Capture and score paired Nasdaq-100 direction forecasts."""
from datetime import datetime
from zoneinfo import ZoneInfo

import exchange_calendars as calendars
import numpy as np

from .index_outlook import direction_metrics

SYMBOL = "^NDX"
VERSION = "ndx-news-v1"
NEW_YORK = ZoneInfo("America/New_York")
SIGNS = {"涨": 1, "跌": -1, "持平": 0}
NEWS_PER_FEED = 6


def capture(daily_forecasts, official, media, observed_at):
    cutoff = observed_at.astimezone(NEW_YORK)
    calendar = calendars.get_calendar("XNYS")
    target = next((day for day in daily_forecasts if calendar.session_open(day["date"]) > cutoff), None)
    if target is None or target["direction"] not in SIGNS:
        return None
    messages = []
    urls = set()
    for kind, feed in (("official", official), ("media", media)):
        count = 0
        for item in feed["items"]:
            field = "published_at" if item.get("published_at") else "seen_at"
            raw_stamp = item.get(field)
            if not raw_stamp or not item.get("title") or not item.get("url") or item["url"] in urls:
                continue
            try:
                stamp = datetime.fromisoformat(raw_stamp)
            except (TypeError, ValueError):
                continue
            if len(raw_stamp) == 10:
                same_day = stamp.date() == cutoff.date()
            else:
                same_day = stamp.tzinfo is not None and stamp <= cutoff and stamp.astimezone(NEW_YORK).date() == cutoff.date()
            if not same_day:
                continue
            urls.add(item["url"])
            messages.append({"id": f"{kind}-{count + 1}", "kind": kind, "title": item["title"],
                             "url": item["url"], "source": item.get("source", ""), field: raw_stamp})
            count += 1
            if count == NEWS_PER_FEED:
                break
    return {"version": VERSION, "session": target["date"], "cutoff_at": cutoff.isoformat(),
            "opens_at": calendar.session_open(target["date"]).isoformat(),
            "baseline_direction": target["direction"], "news": messages}


def forecast(snapshot, response, issued_at):
    if not snapshot or not snapshot["news"] or issued_at >= datetime.fromisoformat(snapshot["opens_at"]):
        return None
    if not isinstance(response, dict):
        return None
    direction, reason, ids = (response.get(key) for key in ("direction", "reason", "news_ids"))
    allowed = {item["id"] for item in snapshot["news"]}
    if not isinstance(direction, str) or direction not in SIGNS or not isinstance(reason, str) or not reason.strip():
        return None
    if not isinstance(ids, list) or any(not isinstance(key, str) or key not in allowed for key in ids):
        return None
    if direction != snapshot["baseline_direction"] and not ids:
        return None
    return {"direction": direction, "reason": reason.strip()[:500], "news_ids": list(dict.fromkeys(ids))}


def evaluate(records, bars):
    actual = {bar["date"]: (bar["close"] > bar["open"]) - (bar["close"] < bar["open"]) for bar in bars}
    results = {}
    # The first issued valid pair per session owns the score, even if a later report changed its mind.
    for trial, generated_at in records:
        session = trial["session"]
        adjusted = trial.get("adjusted")
        if session in results or session not in actual or not adjusted:
            continue
        if generated_at >= datetime.fromisoformat(trial["opens_at"]):
            continue
        results[session] = (actual[session], SIGNS[trial["baseline_direction"]], SIGNS[adjusted["direction"]])
    if not results:
        return {"session_count": 0}
    observed, baseline, adjusted = np.array(list(results.values())).T
    return {"session_count": len(results), "baseline": direction_metrics(observed, baseline),
            "adjusted": direction_metrics(observed, adjusted)}
