"""Shared, best-effort market-wide volatility and fear/greed observations."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
import csv
import json
import logging
from math import isfinite
import re
from typing import Callable
from zoneinfo import ZoneInfo

import requests

from potential_analysis.macro_timeseries import MacroCache

logger = logging.getLogger(__name__)
_cache = MacroCache(success_ttl=1800, failure_ttl=300)
_headers = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "*/*",
}

SENTIMENT_GUIDANCE = (
    "市场情绪优先参考 local 中本市场可用读数，references 中其他市场仅作外部背景。"
    "某类本地数据缺失时，其他市场的数值不能代替本地数据。留意每条数据日期、来源及口径。"
    "隐含波动率衡量预期波动幅度，无法单独判断涨跌；恐惧贪婪分数越高越偏贪婪，各来源方法可能不同。"
    "不得把这些指标单独作为方向、开收盘点位或评分判断的依据。"
)


def _capture(pattern, content):
    match = re.search(pattern, content)
    if match is None:
        raise ValueError("upstream field missing")
    return match.groups()


def _vix(content):
    row = next(row for row in reversed(list(csv.DictReader(content.splitlines()))) if row["CLOSE"])
    return datetime.strptime(row["DATE"], "%m/%d/%Y").date(), row["CLOSE"]


def _stoxx(content):
    row = next(row for row in reversed(list(csv.DictReader(content.splitlines(), delimiter=";")))
               if row["Symbol"] == "V2TX" and row["Indexvalue"])
    return datetime.strptime(row["Date"], "%d.%m.%Y").date(), row["Indexvalue"]


def _taiwan(content):
    for line in reversed(content.splitlines()):
        cells = line.split()
        if len(cells) >= 3 and re.fullmatch(r"\d{8}", cells[0]):
            return datetime.strptime(cells[0], "%Y%m%d").date(), cells[2]
    raise ValueError("Taiwan VIX close missing")


def _hong_kong(content):
    day, = _capture(r"Indexes above are real time updated on (\d{2}/\d{2}/\d{4})", content)
    value, = _capture(r">HSI Volati(?:v|l)ity</td>\s*<td[^>]*>\s*([\d.]+)\s*</td>", content)
    return datetime.strptime(day, "%d/%m/%Y").date(), value


def _china_iv(content):
    prefix = re.search(r"window\.__FA_DATA__\s*=\s*", content)
    if prefix is None:
        raise ValueError("ETF option snapshot missing")
    snapshots, _ = json.JSONDecoder().raw_decode(content, prefix.end())
    snapshot = max(snapshots, key=lambda item: item["asOf"])
    row = next(item for item in snapshot["rows"] if item["code"] == "159919.SZ")
    return date.fromisoformat(snapshot["asOf"]), row["nearAtmIv"]


def _china_greed(content):
    day, = _capture(r'id="fgSummaryDate"[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*<', content)
    value, = _capture(r'id="fgSummaryScore"[^>]*>\s*([\d.]+)\s*<', content)
    return date.fromisoformat(day), value


def _cnn(content):
    row = json.loads(content)["fear_and_greed"]
    timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
    return timestamp.astimezone(ZoneInfo("America/New_York")).date(), row["score"]


def _japan(content):
    year, month, day, value = _capture(
        r'property="og:description"\s+content="(\d{4})年(\d{1,2})月(\d{1,2})日の日経VIは([\d.]+)。', content,
    )
    return date(int(year), int(month), int(day)), value


def _korea(content):
    day, = _capture(r'As of (\d{4}-\d{2}-\d{2})</span>', content)
    value, = _capture(r"The official index was ([\d.]+) on ", content)
    return date.fromisoformat(day), value


def _india_vix(content):
    payload = json.loads(content)
    row = next(row for row in payload["data"] if row["indexSymbol"] == "INDIA VIX")
    day = datetime.strptime(payload["timestamp"].split()[0], "%d-%b-%Y").date()
    return day, row["last"]


def _regional_greed(content):
    payload = json.loads(content)
    if payload.get("available") is False:
        raise ValueError("regional sentiment unavailable")
    # Nikkei's updated_at is computation time; level_date is the trading date.
    day = payload["updated"] if "updated" in payload else payload["nikkei"]["level_date"]
    return date.fromisoformat(day), payload["score"]


@dataclass(frozen=True)
class Source:
    market: str
    market_name: str
    kind: str
    indicator: str
    basis: str
    name: str
    url: str
    parser: Callable


_SOURCES = (
    Source("US", "美股", "volatility", "VIX", "标普 500 · 30 天", "Cboe",
           "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", _vix),
    Source("HK", "港股", "volatility", "VHSI", "恒生指数 · 30 天 · 行情快照", "etnet 经济通",
           "https://www.etnet.com.hk/www/eng/stocks/indexes_main.php", _hong_kong),
    Source("CN", "A 股", "volatility", "沪深 300ETF IV", "159919 · 近月平值", "瓯衍",
           "https://data.bywl.top/etf-options/", _china_iv),
    Source("JP", "日股", "volatility", "Nikkei 225 VI", "日经 225 · 30 天", "日経225オプション データ分析",
           "https://nk225-option.com/nikkei-vi.html", _japan),
    Source("KR", "韩股", "volatility", "VKOSPI", "KOSPI 200 · 30 天", "AdrenalinBaby（KRX 指数）",
           "https://www.adrenalinbaby.com/Equity_KRMarket_DerivativeAnalysis_Volatility", _korea),
    Source("TW", "台股", "volatility", "TAIWAN VIX", "台湾加权指数 · 30 天", "台湾期货交易所",
           "https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{month}new.txt", _taiwan),
    Source("EU", "欧元区", "volatility", "VSTOXX", "欧洲斯托克 50 · 30 天", "STOXX",
           "https://stoxx.com/download/historical_values/h_v2tx.txt", _stoxx),
    Source("IN", "印度股市", "volatility", "India VIX", "NIFTY 50 · 30 天 · 行情快照", "NSE",
           "https://www.nseindia.com/api/allIndices", _india_vix),
    Source("US", "美股", "greed", "CNN Fear & Greed", "美股综合情绪 · 0–100", "CNN Business",
           "https://production.dataviz.cnn.io/index/fearandgreed/graphdata", _cnn),
    Source("CN", "A 股", "greed", "恐惧贪婪指数", "A 股综合情绪 · 0–100", "百分位",
           "https://baifenwei.com/indicator/fear-greed/", _china_greed),
    Source("JP", "日股", "greed", "Nikkei Fear & Greed", "日经 225 综合情绪 · 0–100", "FearGreedChart",
           "https://nikkei.feargreedchart.com/api/?action=nikkei", _regional_greed),
    Source("KR", "韩股", "greed", "KOSPI Fear & Greed", "KOSPI 综合情绪 · 0–100", "FearGreedChart",
           "https://kospi.feargreedchart.com/api/?action=kospi", _regional_greed),
    Source("TW", "台股", "greed", "TAIEX Fear & Greed", "台湾加权指数综合情绪 · 0–100", "FearGreedChart",
           "https://taiex.feargreedchart.com/api/?action=taiex", _regional_greed),
    Source("IN", "印度股市", "greed", "NIFTY Fear & Greed", "NIFTY 50 综合情绪 · 0–100", "FearGreedChart",
           "https://nifty.feargreedchart.com/api/?action=nifty", _regional_greed),
    Source("GB", "英国股市", "greed", "FTSE Fear & Greed", "FTSE 100 综合情绪 · 0–100", "FearGreedChart",
           "https://ftse.feargreedchart.com/api/?action=ftse", _regional_greed),
)

_pool = ThreadPoolExecutor(max_workers=len(_SOURCES), thread_name_prefix="market-sentiment")


def _fetch(source, url):
    headers = _headers
    if source.parser is _cnn:
        headers = {**headers, "Referer": "https://www.cnn.com/"}
    elif source.parser is _india_vix:
        headers = {**headers, "Referer": "https://www.nseindia.com/"}
    response = requests.get(url, headers=headers, timeout=(3, 4))
    response.raise_for_status()
    return source.parser(response.content.decode("utf-8", errors="replace"))


def _load(source, today):
    url = source.url
    if "{month}" in url:
        url = source.url.format(month=today.strftime("%Y%m"))
        try:
            day, raw = _fetch(source, url)
        except (requests.RequestException, ValueError):
            previous_month = today.replace(day=1) - timedelta(days=1)
            if today.day > 7:
                raise
            url = source.url.format(month=previous_month.strftime("%Y%m"))
            day, raw = _fetch(source, url)
    else:
        day, raw = _fetch(source, url)
    value = float(raw)
    valid = 0 <= value <= 100 if source.kind == "greed" else value > 0
    if not isfinite(value) or not valid:
        raise ValueError("invalid sentiment observation")
    if not today - timedelta(days=7) <= day <= today:
        raise ValueError("sentiment observation outside freshness window")
    return {
        "market": source.market, "market_name": source.market_name, "kind": source.kind,
        "indicator": source.indicator, "basis": source.basis, "value": round(value, 2),
        "date": day.isoformat(), "source": source.name, "url": url,
    }


def _cached_observation(source, today):
    try:
        return _cache.get((source.market, source.kind), partial(_load, source, today))
    except Exception as exc:
        logger.debug("Market sentiment unavailable for %s %s: %s", source.market, source.kind, type(exc).__name__)
        return None


def market_sentiment_snapshot():
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    futures = [_pool.submit(_cached_observation, source, today) for source in _SOURCES]
    return [row for future in futures if (row := future.result())]


def sentiment_context(market, snapshot):
    market = market.upper()
    market = "CN" if market == "A" else market
    local, references = [], []
    for row in snapshot:
        # The model can cite the provider name and date. Only the UI needs the link.
        item = {key: row[key] for key in ("market", "kind", "indicator", "basis", "value", "date", "source")}
        (local if item["market"] == market else references).append(item)
    return {"local": local, "references": references}
