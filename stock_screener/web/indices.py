"""Daily cash-index charts and descriptive trend signals."""
from datetime import datetime
from math import isfinite
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException

from potential_analysis.macro_timeseries import MacroCache
from .auth import CurrentUser, get_db, require_user
from .index_outlook_jobs import latest_job, submit_job
from .index_macro_news import market_news

router = APIRouter(prefix="/api/indices", tags=["indices"], dependencies=[Depends(require_user)])
cache = MacroCache()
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


def load_bars(symbol, period="2y"):
    import yfinance as yf

    frame = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False, timeout=12)
    if frame.empty:
        raise ValueError("empty history")
    rows = []
    for stamp, row in frame.sort_index().loc[lambda f: ~f.index.duplicated(keep="last")].iterrows():
        o, h, low, c = (float(row[key]) for key in ("Open", "High", "Low", "Close"))
        if all(isfinite(v) for v in (o, h, low, c)) and 0 < low <= min(o, c) <= max(o, c) <= h:
            rows.append(dict(date=stamp.date().isoformat(), open=o, high=h, low=low, close=c))
    if not rows:
        raise ValueError("no valid OHLC")
    return rows


@router.get("/{symbol}")
def index_history(symbol: str):
    if symbol not in INDICES:
        raise HTTPException(404, "未知指数")
    _, zone, cutoff, _ = INDICES[symbol]
    now = datetime.now(ZoneInfo(zone))
    # Cache only completed sessions. Refresh across the closing cutoff even when
    # a request earlier in the day already populated the six-hour cache.
    def completed():
        today = now.date().isoformat()
        rows = [r for r in load_bars(symbol) if r["date"] < today or
                (r["date"] == today and now.hour >= cutoff)]
        if not rows:
            raise ValueError("no completed sessions")
        return {"rows": rows, "session": today}

    try:
        payload = cache.get((symbol, now.date(), now.hour >= cutoff), completed)
    except Exception as exc:
        raise HTTPException(503, "指数日线暂不可用，请稍后重试") from exc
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
    return {"symbol": symbol, "rows": rows, "momentum": momentum, "signal": signal}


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
