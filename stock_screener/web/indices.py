"""Daily cash-index charts and descriptive trend signals."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as SourceTimeout
from datetime import date, datetime, timedelta, timezone
import json
import logging
from math import isfinite
from zoneinfo import ZoneInfo

import requests
import exchange_calendars as calendars

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from report_store import MySqlReportRepository

from .auth import CurrentUser, get_db, require_user
from .published_index_forecasts import latest_forecasts
from .kline_cache import chart_kline_cache
from .index_outlook_jobs import latest_job, submit_job
from .index_outlook import session_dates
from .index_macro_news import market_news
from .index_media_news import market_media_news

router = APIRouter(prefix="/api/indices", tags=["indices"], dependencies=[Depends(require_user)])
market_news_router = APIRouter(prefix="/api/market-news", tags=["market-news"], dependencies=[Depends(require_user)])
logger = logging.getLogger(__name__)
# Each upstream has its own pool so stalled calls cannot fill another source's slots.
SINA_TIMEOUT = 10
NASDAQ_TIMEOUT = 10
TENCENT_TIMEOUT = 8
NAVER_TIMEOUT = 8
WALLSTREET_TIMEOUT = 10
EASTMONEY_TIMEOUT = 10
YAHOO_TIMEOUT = 18
# AKShare's V8 decoder can crash the process if initialized concurrently.
SINA_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="indices-sina")
SINA_GLOBAL_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="indices-sina-global")
NASDAQ_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="indices-nasdaq")
TENCENT_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="indices-tencent")
NAVER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="indices-naver")
WALLSTREET_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="indices-wallstreet")
EASTMONEY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="indices-eastmoney")
YAHOO_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="indices-yahoo")
SINA_CODES = {"000001.SS": "sh000001", "399001.SZ": "sz399001"}
SINA_GLOBAL_CODES = {
    "^N225": "NKY", "^KS11": "KOSPI", "^KQ11": "KOSDAQ",
    "^STOXX50E": "SX5E", "^FCHI": "CAC", "^FTSE": "UKX",
}
NASDAQ_CODES = {"^NDX": "NDX", "^IXIC": "COMP"}
TENCENT_CODES = {
    "^GSPC": "us.INX", "^IXIC": "us.IXIC", "^NDX": "us.NDX", "^HSI": "hkHSI",
    "000001.SS": "sh000001", "399001.SZ": "sz399001",
}
NAVER_CODES = {"^KS11": "KOSPI", "^KQ11": "KOSDAQ"}
# Instrument IDs paired with the official index feed, not the indicative quote feed.
WALLSTREET_CODES = {"^STOXX": (132925, 15), "^GDAXIP": (18280, 1)}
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
INDICES = {
    "^GSPC": ("美国 · 标普 500", "America/New_York", "US"),
    "^IXIC": ("美国 · 纳斯达克综合", "America/New_York", "US"),
    "^NDX": ("美国 · 纳斯达克 100", "America/New_York", "US"),
    "000001.SS": ("中国 · 上证综指", "Asia/Shanghai", "CN"),
    "399001.SZ": ("中国 · 深证成指", "Asia/Shanghai", "CN"),
    "^HSI": ("中国香港 · 恒生指数", "Asia/Hong_Kong", "HK"),
    "^N225": ("日本 · 日经 225", "Asia/Tokyo", "JP"),
    "^KS11": ("韩国 · KOSPI", "Asia/Seoul", "KR"),
    "^KQ11": ("韩国 · KOSDAQ", "Asia/Seoul", "KR"),
    "^STOXX": ("泛欧 · STOXX Europe 600", "Europe/Berlin", "EU"),
    "^STOXX50E": ("欧元区 · EURO STOXX 50", "Europe/Berlin", "EU"),
    "^GDAXIP": ("德国 · DAX 价格指数", "Europe/Berlin", "EU"),
    "^FCHI": ("法国 · CAC 40", "Europe/Paris", "EU"),
    "^FTSE": ("英国 · FTSE 100", "Europe/London", "GB"),
}


@router.get("")
def index_catalog():
    return [{"symbol": symbol, "name": item[0], "market": item[2]} for symbol, item in INDICES.items()]


def _valid_bar(day, opening, high, low, close):
    if all(isfinite(value) for value in (opening, high, low, close)) and (
        0 < low <= min(opening, close) <= max(opening, close) <= high
    ):
        return dict(date=day, open=opening, high=high, low=low, close=close)
    return None


def _validate_index_levels(rows):
    # These are unleveraged broad-market indices. A separate scale often means
    # a provider inserted a placeholder or an instrument with the wrong units.
    for previous, current in zip(rows, rows[1:]):
        close = previous["close"]
        if current["low"] < close * 0.5 or current["high"] > close * 2:
            raise ValueError(f"unexpected change in index scale on {current['date']}")


def _history_window(period, through):
    end = date.fromisoformat(through) if through else date.today()
    return end - timedelta(days=366 * int(period.removesuffix("y"))), end


def _parse_bars(records, start, end):
    rows = {}
    for raw_day, opening, high, low, close in records:
        try:
            day = date.fromisoformat(raw_day)
            prices = [float(value) for value in (opening, high, low, close)]
        except (TypeError, ValueError):
            continue
        if start <= day <= end:
            bar = _valid_bar(day.isoformat(), *prices)
            if bar:
                rows[day] = bar
    return [rows[day] for day in sorted(rows)]


def _load_sina(symbol, period, through):
    import akshare as ak

    start, end = _history_window(period, through)
    fetch = getattr(ak, "index_zh_daily_sina", None) or ak.stock_zh_index_daily
    frame = fetch(symbol=SINA_CODES[symbol])
    rows = {}
    for row in frame.itertuples(index=False):
        try:
            day = date.fromisoformat(row.date.isoformat()[:10])
            bar = _valid_bar(day.isoformat(), float(row.open), float(row.high), float(row.low), float(row.close))
        except (AttributeError, TypeError, ValueError):
            continue
        if bar and start <= day <= end:
            rows[day] = bar
    return [rows[day] for day in sorted(rows)]


def _load_sina_global(symbol, period, through):
    start, end = _history_window(period, through)
    response = requests.get(
        "https://gi.finance.sina.com.cn/hq/daily",
        params={"symbol": SINA_GLOBAL_CODES[symbol], "num": 1000},
        timeout=(3, 6),
    )
    response.raise_for_status()
    data = response.json()["result"]["data"]
    records = ((row.get("d"), row.get("o"), row.get("h"), row.get("l"), row.get("c")) for row in data)
    return _parse_bars(records, start, end)


def _load_tencent(symbol, period, through):
    start, end = _history_window(period, through)
    code = TENCENT_CODES[symbol]
    path = "kline/kline" if code.startswith("us.") else "fqkline/get"
    param = f"{code},day,,,640"
    if not code.startswith("us."):
        param += ",qfq"
    response = requests.get(
        f"https://web.ifzq.gtimg.cn/appstock/app/{path}",
        params={"param": param},
        timeout=(3, 5),
    )
    response.raise_for_status()
    data = response.json()["data"][code]["day"]
    # Tencent's daily format is date, open, close, high, low, volume.
    records = ((day, opening, high, low, close) for day, opening, close, high, low, *_ in data)
    return _parse_bars(records, start, end)


def _load_naver(symbol, period, through):
    start, end = _history_window(period, through)
    response = requests.get(
        "https://api.finance.naver.com/siseJson.naver",
        params={
            "symbol": NAVER_CODES[symbol], "requestType": 1, "timeframe": "day",
            "startTime": start.strftime("%Y%m%d"), "endTime": end.strftime("%Y%m%d"),
        },
        timeout=(3, 5),
    )
    response.raise_for_status()
    # The endpoint returns a single-quoted header followed by JSON data rows.
    _, separator, payload = response.text.partition("],")
    if not separator:
        return []
    data = json.loads("[" + payload)
    records = ((day, opening, high, low, close) for day, opening, high, low, close, *_ in data)
    return _parse_bars(records, start, end)


def _load_wallstreet(symbol, period, through):
    start, end = _history_window(period, through)
    instrument, market = WALLSTREET_CODES[symbol]
    response = requests.get(
        "https://www.wallstreet-online.de/_rpc/json/instrument/history/getHistoricalData",
        params={
            "instId": instrument, "marketId": market, "agg": "d",
            "fromDate": start.isoformat(), "toDate": end.isoformat(),
        },
        timeout=(3, 6),
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("agg") != "d":
        raise ValueError("unexpected wallstreetONLINE chart interval")
    records = (
        (datetime.fromtimestamp(stamp / 1000, timezone.utc).date().isoformat(), opening, high, low, close)
        for stamp, opening, high, low, close, *_ in payload["chart"]["rows"]
    )
    return _parse_bars(records, start, end)


def _load_nasdaq(symbol, period, through):
    start, end = _history_window(period, through)
    response = requests.get(
        f"https://api.nasdaq.com/api/quote/{NASDAQ_CODES[symbol]}/historical",
        params={
            "assetclass": "index", "limit": 4000,
            "fromdate": start.isoformat(), "todate": end.isoformat(),
        },
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        timeout=(3, 6),
    )
    response.raise_for_status()
    data = response.json().get("data") or {}
    rows = {}
    for item in (data.get("tradesTable") or {}).get("rows") or []:
        try:
            day = datetime.strptime(item["date"], "%m/%d/%Y").date()
            prices = [float(item[field].replace(",", "")) for field in ("open", "high", "low", "close")]
            bar = _valid_bar(day.isoformat(), *prices)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if bar and start <= day <= end:
            rows[day] = bar
    return [rows[day] for day in sorted(rows)]


def _load_eastmoney(symbol, period, through):
    secid = EASTMONEY_CODES[symbol]
    market, code = secid.split(".")
    start, end = _history_window(period, through)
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


def load_bars(symbol, period="2y", *, through=None, min_rows=0):
    sources = (
        (NASDAQ_CODES, "纳斯达克官网", _load_nasdaq, NASDAQ_POOL, NASDAQ_TIMEOUT),
        (SINA_CODES, "新浪财经", _load_sina, SINA_POOL, SINA_TIMEOUT),
        (NAVER_CODES, "Naver Finance", _load_naver, NAVER_POOL, NAVER_TIMEOUT),
        (SINA_GLOBAL_CODES, "新浪财经", _load_sina_global, SINA_GLOBAL_POOL, SINA_TIMEOUT),
        (TENCENT_CODES, "腾讯证券", _load_tencent, TENCENT_POOL, TENCENT_TIMEOUT),
        (WALLSTREET_CODES, "wallstreetONLINE", _load_wallstreet, WALLSTREET_POOL, WALLSTREET_TIMEOUT),
        (EASTMONEY_CODES, "东方财富", _load_eastmoney, EASTMONEY_POOL, EASTMONEY_TIMEOUT),
        (INDICES, "Yahoo Finance", _load_yahoo, YAHOO_POOL, YAHOO_TIMEOUT),
    )
    for codes, source, fetch, pool, timeout in sources:
        if symbol not in codes:
            continue
        future = pool.submit(fetch, symbol, period, through)
        try:
            rows = future.result(timeout=timeout)
            if not rows or (through and rows[-1]["date"] != through):
                raise ValueError("missing latest completed session")
            if len(rows) < max(min_rows, 252 if period == "10y" else 0):
                raise ValueError("insufficient history for outlook")
            _validate_index_levels(rows)
            return rows, source
        except SourceTimeout:
            future.cancel()
            logger.warning("Index history timed out: %s %s (%ss)", symbol, source, timeout)
        except Exception as exc:
            logger.warning("Index history rejected: %s %s (%s)", symbol, source, type(exc).__name__)

    raise ValueError("所有可用行情源均未返回完整指数日线，请稍后重试")


@router.get("/next-session-forecasts")
def published_forecasts(db=Depends(get_db)):
    return latest_forecasts(MySqlReportRepository(db), datetime.now(timezone.utc))


@router.get("/{symbol}")
def index_history(symbol: str, response: Response, previous_session: bool = False):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    _, zone, _ = INDICES[symbol]
    now = datetime.now(ZoneInfo(zone))
    through, _, calendar_name, _ = session_dates(zone, now)
    if previous_session:
        through = calendars.get_calendar(calendar_name).previous_session(through).date().isoformat()
    # Cache only completed sessions. Refresh across the closing cutoff even when
    # a request earlier in the day already populated the six-hour cache.
    def completed():
        try:
            rows, source = load_bars(symbol, through=through)
        except ValueError:
            rows, source = [], ""
        return {"rows": rows, "source": source}

    try:
        payload, cached = chart_kline_cache.get(
            ("index", symbol), through, completed, ttl=lambda data: 21600 if data["rows"] else 60,
        )
    except Exception:
        logger.exception("Index chart cache lookup failed for %s", symbol)
        payload = {"rows": []}
        cached = False
    cache_state = "HIT" if cached else "MISS"
    cache_headers = {"X-Kline-Cache": cache_state, "Server-Timing": f'kline-cache;desc="{cache_state}"'}
    rows = payload["rows"]
    if not rows:
        return JSONResponse(
            status_code=503,
            headers=cache_headers,
            content={
                "ok": False,
                "error_code": "INDEX_HISTORY_UNAVAILABLE",
                "message": "所有可用行情源均未返回完整指数日线，请稍后重试",
            },
        )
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
    response.headers.update(cache_headers)
    return {"symbol": symbol, "rows": rows, "momentum": momentum, "signal": signal, "source": payload["source"]}


@router.get("/{symbol}/macro-news")
def index_macro_news(symbol: str):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    return market_news(INDICES[symbol][2])


@router.get("/{symbol}/media-news")
def index_media_news(symbol: str):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    return market_media_news(INDICES[symbol][2])


@market_news_router.get("/{market}/official")
def market_official_feed(market: str):
    return market_news("CN" if market == "A" else market)


@market_news_router.get("/{market}/media")
def market_media_feed(market: str):
    return market_media_news("CN" if market == "A" else market)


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
