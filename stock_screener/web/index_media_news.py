"""Market-level GDELT headlines shared by the index page and report worker."""
from datetime import datetime, timezone
from html import unescape
import logging
import re
from threading import Lock
from time import monotonic, sleep
import unicodedata
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

from redis.exceptions import RedisError
import requests

from potential_analysis.macro_timeseries import MacroCache
from .index_macro_news import feed_entries, publication_date
from .market_news_cache import news_redis, shared_feed

logger = logging.getLogger(__name__)
GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_LATEST_RSS = "https://data.gdeltproject.org/gdeltv3/gal/feed.rss"
SUCCESS_TTL = 900
LATEST_TTL = 300
FAILURE_TTL = 60
MIN_REQUEST_INTERVAL_MS = 5250
cache = MacroCache(success_ttl=SUCCESS_TTL, failure_ttl=FAILURE_TTL)
latest_cache = MacroCache(success_ttl=LATEST_TTL, failure_ttl=FAILURE_TTL)
_request_lock = Lock()
_next_request = 0.0
REQUEST_GATE = "index:media:gdelt:request"
GDELT_QUERIES = {
    "US": '("Federal Reserve" OR "S&P 500" OR "Nasdaq 100" OR "Nasdaq Composite" OR "US inflation")',
    "CN": '("China economy" OR "People\'s Bank of China" OR "Shanghai Composite" OR "Shenzhen Component")',
    "HK": '("Hong Kong economy" OR "Hang Seng Index" OR "Hong Kong Monetary Authority")',
    "JP": '("Bank of Japan" OR "Nikkei 225" OR "Japan inflation" OR "Japanese yen")',
    "KR": '("Bank of Korea" OR KOSPI OR KOSDAQ OR "South Korea economy")',
    "EU": '("European Central Bank" OR "eurozone inflation" OR "STOXX Europe 600" OR "EURO STOXX 50" OR "DAX index" OR "CAC 40")',
    "GB": '("Bank of England" OR "FTSE 100" OR "UK inflation" OR "UK economy")',
}
# The global RSS uses original-language headlines, so match common local terms too.
LOCAL_TOPICS = {
    "US": ("美联储", "纳斯达克", "标普500", "标普 500", "美国通胀", "fomc"),
    "CN": ("中国经济", "中国人民银行", "上证综指", "深证成指", "a股"),
    "HK": ("香港经济", "香港金管局", "恒生指数", "恒生指數"),
    "JP": ("日本央行", "日经225", "日经 225", "日本銀行", "日銀", "日経平均", "日経225"),
    "KR": ("韩国央行", "韩国经济", "한국은행", "코스피", "코스닥"),
    "EU": ("欧洲央行", "欧元区通胀", "ezb", "inflation zone euro", "banque centrale européenne"),
    "GB": ("英国央行", "英格兰银行", "英国通胀", "富时100"),
}
SOCIAL_DOMAINS = {"x.com", "twitter.com", "t.co", "twimg.com"}
TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "output"}
TITLE_CREDIT = re.compile(r"\s*[-–—|]\s*(?:Reuters|Associated Press|AP|AFP)\s*$", re.I)
QUOTE_ONLY_TITLE = re.compile(r"\bnet asset value(?:\(s\)|s)?\s*$|^aktueller .+ kurs heute\b", re.I)


def _article_link(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x20\\]", value):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host or parsed.scheme not in {"http", "https"} or parsed.username is not None:
        return None
    host = host.rstrip(".").removeprefix("www.")
    if any(host == domain or host.endswith("." + domain) for domain in SOCIAL_DOMAINS):
        return None
    query = tuple(sorted(
        (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ))
    return host, (host, port, parsed.path.rstrip("/"), query)


def _seen_at(value):
    if isinstance(value, str):
        try:
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            return publication_date(value)
    return None


def _articles(rows):
    if not isinstance(rows, list):
        raise ValueError("unexpected GDELT article list")
    candidates = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            continue
        url = row.get("url")
        link = _article_link(url)
        title = " ".join(unescape(row["title"]).split())
        if not link or not title or QUOTE_ONLY_TITLE.search(title):
            continue
        host, key = link
        mobile = _article_link(row.get("url_mobile"))
        url_keys = {key, mobile[1]} if mobile else {key}
        # Match syndicated titles across outlets, without merging different headlines about one event.
        headline = unicodedata.normalize("NFKC", title)
        creditless = TITLE_CREDIT.sub("", headline)
        title_key = re.sub(r"[^\w]+", "", creditless.casefold())
        wire = host in {"reuters.com", "apnews.com", "afp.com"}
        candidates.append((wire, title_key, url_keys, {
            "title": title[:400], "url": url, "source": host,
            "published_at": None, "seen_at": _seen_at(row.get("seendate")),
        }))

    # Prefer the wire's own link when we can identify it. Display the result by observed time.
    candidates.sort(key=lambda row: (row[0], row[3]["seen_at"] or ""), reverse=True)
    seen_urls, seen_titles, unique = set(), set(), []
    for _, title, urls, article in candidates:
        duplicate = bool(seen_urls & urls or (title and title in seen_titles))
        seen_urls.update(urls)
        if title:
            seen_titles.add(title)
        if not duplicate:
            unique.append(article)
    return sorted(unique, key=lambda item: item["seen_at"] or "", reverse=True)[:12]


def _reserve_request(redis):
    """Enforce GDELT's five-second gap across markets and processes."""
    if redis is not None:
        if redis.set(REQUEST_GATE, "1", nx=True, px=MIN_REQUEST_INTERVAL_MS):
            return
        remaining = redis.pttl(REQUEST_GATE)
        if remaining > MIN_REQUEST_INTERVAL_MS:
            raise RuntimeError("GDELT rate limit cooling down")
        if remaining > 0:
            sleep(remaining / 1000)
        if not redis.set(REQUEST_GATE, "1", nx=True, px=MIN_REQUEST_INTERVAL_MS):
            raise RuntimeError("GDELT request window is busy")
        return

    global _next_request
    with _request_lock:
        now = monotonic()
        delay = max(0, _next_request - now)
        if delay > MIN_REQUEST_INTERVAL_MS / 1000:
            raise RuntimeError("GDELT request window is busy")
        _next_request = now + delay + MIN_REQUEST_INTERVAL_MS / 1000
    if delay:
        sleep(delay)


def _fetch(market, redis=None):
    global _next_request
    _reserve_request(redis)
    response = requests.get(
        GDELT_URL,
        params={
            "query": GDELT_QUERIES[market], "mode": "artlist", "format": "json",
            "timespan": "7d", "sort": "HybridRel", "maxrecords": 50,
        },
        timeout=(3, 5),
    )
    if response.status_code == 429:
        if redis is not None:
            redis.set(REQUEST_GATE, "1", ex=FAILURE_TTL)
        else:
            with _request_lock:
                _next_request = monotonic() + FAILURE_TTL
        logger.warning("GDELT DOC API returned HTTP 429")
    response.raise_for_status()
    payload = response.json()
    items = _articles(payload["articles"])
    return {"status": "ok", "items": items, "unavailable_sources": []}


def _latest_feed():
    with requests.get(GDELT_LATEST_RSS, stream=True, timeout=(3, 5)) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(chunk_size=32768):
            body.extend(chunk)
            if len(body) > 4 * 1024 * 1024:
                raise ValueError("GDELT latest RSS exceeds size limit")
    rows = [
        {"title": title, "url": url, "seendate": stamp}
        for title, url, stamp in feed_entries(ElementTree.fromstring(body))
    ]
    markets = {}
    for market, query in GDELT_QUERIES.items():
        parts = re.findall(r'"([^"]+)"|\b(KOSPI|KOSDAQ)\b', query)
        terms = [left or right for left, right in parts] + list(LOCAL_TOPICS[market])
        pattern = re.compile("|".join(
            rf"\b{re.escape(term)}\b" if term.isascii() else re.escape(term) for term in terms
        ), re.I)
        markets[market] = _articles([row for row in rows if pattern.search(row["title"])])
    return {"status": "ok", "items": markets, "unavailable_sources": []}


def _unavailable():
    return {"status": "unavailable", "items": [], "unavailable_sources": ["GDELT"]}


def _shared_news(redis, name, load, success_ttl=SUCCESS_TTL):
    return shared_feed(
        redis, f"index:media:gdelt:v1:{name}", lambda: _cached_news(name, load), _unavailable,
        success_ttl=success_ttl, failure_ttl=FAILURE_TTL,
    )


def _cached_news(name, load):
    try:
        active_cache = latest_cache if name == "latest" else cache
        return active_cache.get(name, load)
    except (KeyError, RuntimeError, TypeError, ValueError, requests.RequestException, ElementTree.ParseError, RedisError):
        logger.warning("Index media news unavailable: GDELT %s", name)
        return _unavailable()


def market_media_news(market):
    if market not in GDELT_QUERIES:
        return {"status": "unconfigured", "items": [], "unavailable_sources": []}
    redis = news_redis()

    def load_doc():
        return _fetch(market, redis)

    if redis is None:
        result = _cached_news(market, load_doc)
    else:
        result = _shared_news(redis, market, load_doc)
    if result["status"] == "ok":
        return result

    latest = (
        _shared_news(redis, "latest", _latest_feed, success_ttl=LATEST_TTL)
        if redis is not None else _cached_news("latest", _latest_feed)
    )
    if latest["status"] == "ok":
        return {"status": "partial", "items": latest["items"][market], "unavailable_sources": ["GDELT 新闻搜索"]}
    return result
