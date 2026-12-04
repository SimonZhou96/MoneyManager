"""Daily cash-index charts and descriptive trend signals."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as SourceTimeout
from datetime import date, datetime, timedelta
import logging
from math import isfinite
from zoneinfo import ZoneInfo

import requests

from fastapi import APIRouter, Depends, HTTPException

from potential_analysis.macro_timeseries import MacroCache
from .auth import CurrentUser, get_db, require_user
from .index_outlook_jobs import latest_job, submit_job
from .index_outlook import session_dates
from .index_macro_news import market_news

router = APIRouter(prefix="/api/indices", tags=["indices"], dependencies=[Depends(require_user)])
cache = MacroCache()
logger = logging.getLogger(__name__)
# Each upstream has its own pool so stalled Yahoo calls cannot fill Eastmoney's slots.
EASTMONEY_TIMEOUT = 10
YAHOO_TIMEOUT = 18
EASTMONEY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="indices-eastmoney")
YAHOO_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="indices-yahoo")
EASTMONEY_CODES = {
    "^NDX": "100.NDX100",
    "^GSPC": "100.SPX",
    "^IXIC": "100.NDX",
    "^HSI": "100.HSI",
    "^N225": "100.N225",
    "^KS11": "100.KS11",
    "000001.SS": "1.000001",
    "399001.SZ": "0.399001",
}
# The local cutoff allows time for the closing auction and delayed publication.
INDICES = {
    "^GSPC": ("美国 · 标普 500", "America/New_York", 17, "US"),
    "^IXIC": ("美国 · 纳斯达克综合", "America/New_York", 17, "US"),
    "^NDX": ("美国 · 纳斯达克 100", "America/New_York", 17, "US"),
    "000001.SS": ("中国 · 上证综指", "Asia/Shanghai", 16, "CN"),
    "399001.SZ": ("中国 · 深证成指", "Asia/Shanghai", 16, "CN"),
    "^HSI": ("中国香港 · 恒生指数", "Asia/Hong_Kong", 17, "HK"),
    "^N225": ("日本 · 日经 225", "Asia/Tokyo", 17, "JP"),
    "^KS11": ("韩国 · KOSPI", "Asia/Seoul", 17, "KR"),
    "^KQ11": ("韩国 · KOSDAQ", "Asia/Seoul", 17, "KR"),
    "^STOXX": ("泛欧 · STOXX Europe 600", "Europe/Berlin", 19, "EU"),
    "^STOXX50E": ("欧元区 · EURO STOXX 50", "Europe/Berlin", 19, "EU"),
    "^GDAXIP": ("德国 · DAX 价格指数", "Europe/Berlin", 19, "EU"),
    "^FCHI": ("法国 · CAC 40", "Europe/Paris", 19, "EU"),
    "^FTSE": ("英国 · FTSE 100", "Europe/London", 18, "GB"),
}


@router.get("")
def index_catalog():
    return [{"symbol": symbol, "name": item[0]} for symbol, item in INDICES.items()]


def _valid_bar(day, opening, high, low, close):
    if all(isfinite(value) for value in (opening, high, low, close)) and (
        0 < low <= min(opening, close) <= max(opening, close) <= high
    ):
        return dict(date=day, open=opening, high=high, low=low, close=close)
    return None


def _load_eastmoney(symbol, period, through):
    secid = EASTMONEY_CODES[symbol]
    market, code = secid.split(".")
    end = date.fromisoformat(through) if through else date.today()
    start = end - timedelta(days=366 * int(period.removesuffix("y")))
    response = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": secid, "klt": 101, "fqt": 0,
            "beg": start.strftime("%Y%m%d"), "end": end.strftime("%Y%m%d"),
            "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55",
        },
        timeout=(4, 8),
    )
    response.raise_for_status()
    data = response.json().get("data") or {}
    if data.get("code") != code or str(data.get("market")) != market:
        raise ValueError("unexpected Eastmoney instrument")
    rows = {}
    for line in data.get("klines") or []:
        try:
            raw_day, opening, close, high, low = line.split(",")[:5]
            day = date.fromisoformat(raw_day).isoformat()
            bar = _valid_bar(day, float(opening), float(high), float(low), float(close))
        except (ValueError, AttributeError):
            continue
        if bar and start.isoformat() <= day <= end.isoformat():
            rows[day] = bar
    return [rows[day] for day in sorted(rows)]


def _load_yahoo(symbol, period, through):
    import yfinance as yf

    frame = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False, timeout=8)
    rows = []
    for stamp, row in frame.sort_index().loc[lambda f: ~f.index.duplicated(keep="last")].iterrows():
        day = stamp.date().isoformat()
        if through and day > through:
            continue
        bar = _valid_bar(day, *(float(row[key]) for key in ("Open", "High", "Low", "Close")))
        if bar:
            rows.append(bar)
    return rows


def load_bars(symbol, period="2y", *, through=None):
    sources = [("Yahoo Finance", _load_yahoo, YAHOO_POOL, YAHOO_TIMEOUT)]
    if symbol in EASTMONEY_CODES:
        sources.insert(0, ("东方财富", _load_eastmoney, EASTMONEY_POOL, EASTMONEY_TIMEOUT))

    for source, fetch, pool, timeout in sources:
        future = pool.submit(fetch, symbol, period, through)
        try:
            rows = future.result(timeout=timeout)
            if not rows or (through and rows[-1]["date"] != through):
                raise ValueError("missing latest completed session")
            if period == "10y" and len(rows) < 252:
                raise ValueError("insufficient history for outlook")
            return rows, source
        except SourceTimeout:
            future.cancel()
            logger.warning("Index history timed out: %s %s (%ss)", symbol, source, timeout)
        except Exception as exc:
            logger.warning("Index history rejected: %s %s (%s)", symbol, source, type(exc).__name__)

    raise ValueError("所有可用行情源均未返回完整指数日线，请稍后重试")


@router.get("/{symbol}")
def index_history(symbol: str):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    _, zone, cutoff, _ = INDICES[symbol]
    now = datetime.now(ZoneInfo(zone))
    # Cache only completed sessions. Refresh across the closing cutoff even when
    # a request earlier in the day already populated the six-hour cache.
    def completed():
        through = session_dates(zone, now.date(), now.hour >= cutoff)[0]
        rows, source = load_bars(symbol, through=through)
        return {"rows": rows, "source": source}

    try:
        payload = cache.get((symbol, now.date(), now.hour >= cutoff), completed)
    except Exception as exc:
        raise HTTPException(503, "所有可用行情源均未返回完整指数日线，请稍后重试") from exc
    rows = payload["rows"]
    closes = [r["close"] for r in rows]
    signal, momentum = "数据不足", None
    if len(closes) >= 127:
        price = closes[-1]
        fast, slow = sum(closes[-20:]) / 20, sum(closes[-60:]) / 60
        momentum = 100 * (price / closes[-127] - 1)
        signal = "方向未确认"
        if price > fast > slow and momentum > 0:
            signal = "上升趋势"
        elif price < fast < slow and momentum < 0:
            signal = "下降趋势"
    return {"symbol": symbol, "rows": rows, "momentum": momentum, "signal": signal, "source": payload["source"]}


@router.get("/{symbol}/macro-news")
def index_macro_news(symbol: str):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    return market_news(INDICES[symbol][3])

@router.get("/{symbol}/outlook")
def latest_index_outlook(symbol: str, user: CurrentUser = Depends(require_user), db=Depends(get_db)):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    return latest_job(db, user.user_id, symbol)


@router.post("/{symbol}/outlook", status_code=202)
def create_index_outlook(symbol: str, user: CurrentUser = Depends(require_user), db=Depends(get_db)):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    return submit_job(db, user.user_id, symbol)
