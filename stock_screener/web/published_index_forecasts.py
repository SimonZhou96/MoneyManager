"""Publish next-session index highs and lows as shared, searchable reports."""
from datetime import datetime, timezone
import logging
import os
from zoneinfo import ZoneInfo

import pandas as pd

from db import MarketDatabase
from report_store import MySqlReportRepository, PUBLISHED_INDEX_FORECAST
from .config import mysql_config_from_env
from .index_outlook import generate_next_index_forecast, next_forecast_session, session_has_opened
from .index_range_shadow import SHADOW_VERSION, compare_actual

MARKETS = {
    "SSE": ("000001.SS", "上证综指", "CN", "Asia/Shanghai"),
    "HSI": ("^HSI", "恒生指数", "HK", "Asia/Hong_Kong"),
    "NDX": ("^NDX", "纳指100", "US", "America/New_York"),
}
PUBLISH_LOCK = "moneymanager:index-range-publish"
logger = logging.getLogger(__name__)


def report_id(market, session):
    return f"index-range-forecast-{market.lower()}-{session}"


def latest_forecasts(store, instant):
    rows = []
    for market, (symbol, name, _, zone) in MARKETS.items():
        target = next_forecast_session(zone, instant)
        session = instant.astimezone(ZoneInfo(zone)).date().isoformat() if target.offset else target.target
        report = store.get(report_id(market, session))
        forecast = report["content"].get("index_forecast") if report else None
        rows.append({"symbol": symbol, "name": name, "session": session,
                     "report_id": report["report_id"] if forecast else None, "forecast": forecast})
    return rows


def publish(store, now, load_bars, *, load_extended=None, v2_markets=(),
            clock=lambda: datetime.now(timezone.utc)):
    published = []
    for market, (symbol, name, region, zone) in MARKETS.items():
        session = next_forecast_session(zone, now)
        if session.offset:
            continue
        day = session.target
        key = report_id(market, day)
        if store.get(key) or session_has_opened(session.calendar, day, clock()):
            continue
        try:
            result, history = generate_next_index_forecast(symbol, session, load_bars,
                                                           load_extended=load_extended)
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warning("Unable to publish index range for %s on %s: %s", symbol, day, exc)
            continue
        issued = clock()
        if session_has_opened(session.calendar, day, issued):
            logger.warning("Skipping %s range forecast after the session opened on %s", symbol, day)
            continue
        point = result["range_forecast"]
        forecast = {
            "session": day, "base_date": result["base_date"], "previous_close": result["base_close"],
            "high": point["high"], "low": point["low"], "model": result["method_version"],
            "history_source": result["history_source"],
        }
        shadow = result.get("range_shadow")
        if shadow:
            forecast["range_shadow"] = shadow
            if (market in v2_markets and shadow.get("status") == "ready"
                    and shadow.get("model") == SHADOW_VERSION and shadow.get("date") == day):
                try:
                    coverage = store.index_range_coverage(f"index-range-forecast-{market.lower()}-", day, issued)
                except Exception:
                    logger.warning("Unable to read archived index coverage for %s", market, exc_info=True)
                    coverage = None
                forecast.update({field: shadow[field] for field in
                                 ("sigma_forecast", "interval_80", "expected_high", "expected_low")})
                forecast.update(model="next-session-range-v2", coverage_252=coverage)
        previous = store.get(report_id(market, session.base_date))
        if previous and previous.get("generated_at"):
            observed = pd.to_datetime(previous["generated_at"], utc=True)
            if not session_has_opened(session.calendar, session.base_date, observed):
                before = previous["content"].get("index_forecast", {})
                comparison = compare_actual(before.get("range_shadow"), before, history["rows"][-1])
                if comparison:
                    forecast["range_shadow_review"] = comparison
        store.save({
            "report_id": key, "task_id": key, "task_type": "index_outlook", "chain_key": PUBLISHED_INDEX_FORECAST,
            "title": f"{name} · 次日高低价预测 · {day}",
            "summary": (f"预计最高 {forecast.get('expected_high', point['high']):,.2f} 点，"
                        f"预计最低 {forecast.get('expected_low', point['low']):,.2f} 点。"),
            "task_date": day, "timeframe": "1 个交易日", "generated_at": issued,
            "markets": [region], "codes": [symbol], "names": [name, "纳斯达克100"] if market == "NDX" else [name],
            "content": {"schema_version": 1, "index_forecast": forecast},
        })
        published.append(key)
        logger.info("Published %s", key)
    return published


def main():
    from .indices import load_bars

    logging.basicConfig(level=logging.INFO)
    db = MarketDatabase(mysql_config_from_env())
    try:
        with db.conn.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 0)", (PUBLISH_LOCK,))
            acquired = cursor.fetchone()[0]
        if acquired != 1:
            return
        try:
            v2_markets = {value.strip().upper() for value in os.environ.get("INDEX_RANGE_V2_MARKETS", "").split(",")}
            publish(MySqlReportRepository(db), datetime.now(timezone.utc), load_bars,
                    load_extended=load_bars, v2_markets=v2_markets)
        finally:
            with db.conn.cursor() as cursor:
                cursor.execute("SELECT RELEASE_LOCK(%s)", (PUBLISH_LOCK,))
    finally:
        db.close()


if __name__ == "__main__":
    main()
