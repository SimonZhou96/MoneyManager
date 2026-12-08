"""Publish next-session index highs and lows as shared, searchable reports."""
from datetime import datetime, timezone
import logging
from zoneinfo import ZoneInfo

from db import MarketDatabase
from report_store import MySqlReportRepository, PUBLISHED_INDEX_FORECAST
from .config import mysql_config_from_env
from .index_outlook import generate_next_index_forecast, next_forecast_session, session_has_opened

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


def publish(store, now, load_bars, *, clock=lambda: datetime.now(timezone.utc)):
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
            result, _ = generate_next_index_forecast(symbol, session, load_bars)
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
        store.save({
            "report_id": key, "task_id": key, "task_type": "index_outlook", "chain_key": PUBLISHED_INDEX_FORECAST,
            "title": f"{name} · 次日高低价预测 · {day}",
            "summary": f"预计最高 {point['high']:,.2f} 点，预计最低 {point['low']:,.2f} 点。",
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
            publish(MySqlReportRepository(db), datetime.now(timezone.utc), load_bars)
        finally:
            with db.conn.cursor() as cursor:
                cursor.execute("SELECT RELEASE_LOCK(%s)", (PUBLISH_LOCK,))
    finally:
        db.close()


if __name__ == "__main__":
    main()
