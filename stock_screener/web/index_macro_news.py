"""Public institutional RSS feeds for the index analysis page."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import requests

from potential_analysis.macro_timeseries import MacroCache
from .market_news_cache import news_redis, shared_feed

logger = logging.getLogger(__name__)
cache = MacroCache(success_ttl=900, failure_ttl=900)
MAX_FEED_BYTES = 8 * 1024 * 1024

FEEDS = {
    "US": (
        ("美联储 · 货币政策", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
        ("美国经济分析局", "https://apps.bea.gov/rss/rss.xml"),
    ),
    "CN": (("中国国家统计局", "https://www.stats.gov.cn/sj/zxfb/rss.xml"),),
    "HK": (("香港金融管理局", "https://www.hkma.gov.hk/chi/other-information/rss/rss_press-release.xml"),),
    "JP": (("日本央行", "https://www.boj.or.jp/en/rss/whatsnew.xml"),),
    "KR": (("韩国央行", "https://www.bok.or.kr/eng/bbs/E0000634/news.rss"),),
    "EU": (("欧洲央行", "https://www.ecb.europa.eu/rss/press.html"),),
    "GB": (
        ("英格兰银行", "https://www.bankofengland.co.uk/rss/news"),
        ("英国财政部", "https://www.gov.uk/government/organisations/hm-treasury.atom"),
    ),
}


def publication_date(value):
    if not value:
        return None
    for parse in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            stamp = parse(value)
        except (ValueError, TypeError, OverflowError):
            continue
        if stamp.tzinfo is None:
            return stamp.date().isoformat()
        return stamp.astimezone(timezone.utc).isoformat()
    return None


def feed_entries(root):
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag == "rss":
        for entry in root.findall("./channel/item"):
            date = entry.findtext("pubDate") or entry.findtext("{http://purl.org/dc/elements/1.1/}date")
            yield entry.findtext("title", ""), entry.findtext("link", ""), date
    elif root.tag == atom + "feed":
        for entry in root.findall(atom + "entry"):
            link = next((node.get("href", "") for node in entry.findall(atom + "link")
                         if node.get("rel", "alternate") == "alternate"), "")
            date = entry.findtext(atom + "published") or entry.findtext(atom + "updated")
            yield entry.findtext(atom + "title", ""), link, date
    else:
        raise ValueError("Expected RSS or Atom XML")


def read_feed(source, url):
    with requests.get(url, timeout=6, stream=True) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(chunk_size=32768):
            body.extend(chunk)
            if len(body) > MAX_FEED_BYTES:
                raise ValueError("Feed exceeds size limit")
        root = ElementTree.fromstring(body)
        base_url = response.url

    items = []
    for title, link, date in feed_entries(root):
        title = " ".join(title.split())
        if not title or not link.strip():
            continue
        link = urljoin(base_url, link.strip())
        parsed = urlsplit(link)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        items.append(dict(title=title, url=link, source=source, published_at=publication_date(date)))
    return items


def get_source(feed):
    name, url = feed
    try:
        return cache.get(url, lambda: read_feed(name, url)), None
    except (ValueError, ElementTree.ParseError, requests.RequestException, RuntimeError):
        logger.warning("Index macro RSS unavailable: %s", name)
        return [], name


def _read_market(market):
    feeds = FEEDS.get(market, ())
    if not feeds:
        return {"items": [], "unavailable_sources": [], "status": "unconfigured"}
    with ThreadPoolExecutor(max_workers=len(feeds)) as pool:
        results = list(pool.map(get_source, feeds))
    unavailable = [error for _, error in results if error]
    items = {item["url"]: item for rows, _ in results for item in rows}
    ordered = sorted(items.values(), key=lambda item: item["published_at"] or "", reverse=True)
    return {
        "items": ordered[:12],
        "unavailable_sources": unavailable,
        "status": "unavailable" if len(unavailable) == len(feeds) else "ok",
    }


def market_news(market):
    market = "CN" if market == "A" else market
    if market not in FEEDS:
        return {"items": [], "unavailable_sources": [], "status": "unconfigured"}
    return shared_feed(
        news_redis(), f"market:official:v1:{market}", lambda: _read_market(market),
        lambda: {"items": [], "unavailable_sources": [name for name, _ in FEEDS[market]], "status": "unavailable"},
        success_ttl=900, failure_ttl=900,
    )
