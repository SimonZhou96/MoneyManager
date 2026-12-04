"""Collect the global GDELT RSS into a seven-day market news archive."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import logging
import re
from time import time
import unicodedata
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

from pymysql import MySQLError
import requests

from db import MarketDatabase
from .index_macro_news import feed_entries, publication_date
from .config import mysql_config_from_env

logger = logging.getLogger(__name__)
GDELT_LATEST_RSS = "https://data.gdeltproject.org/gdeltv3/gal/feed.rss"
COLLECT_INTERVAL = 300
COLLECT_LOCK = "moneymanager:gdelt-rss"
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


def _articles(rows, limit=None):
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
        title_key = _title_key(title)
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
    return sorted(unique, key=lambda item: item["seen_at"] or "", reverse=True)[:limit]


def _title_key(title):
    normalized = unicodedata.normalize("NFKC", title)
    return re.sub(r"[^\w]+", "", TITLE_CREDIT.sub("", normalized).casefold())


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
    return markets


def init_media_news_schema(db):
    with db.conn.cursor() as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gdelt_rss_articles (
                market VARCHAR(8) NOT NULL,
                url_key BINARY(32) NOT NULL,
                title_key BINARY(32) NOT NULL,
                seen_at DATETIME(6) NOT NULL,
                payload JSON NOT NULL,
                PRIMARY KEY (market, url_key),
                UNIQUE KEY uq_gdelt_market_title (market, title_key),
                KEY idx_gdelt_seen (seen_at),
                KEY idx_gdelt_market_seen (market, seen_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gdelt_rss_collection (
                id TINYINT NOT NULL PRIMARY KEY,
                last_attempt DATETIME(6) NOT NULL,
                last_success DATETIME(6) NULL
            ) ENGINE=InnoDB
        """)


def _archive_rows(markets, observed):
    cutoff = observed - timedelta(days=7)
    for market, articles in markets.items():
        for article in articles:
            _, url = _article_link(article["url"])
            url_key = sha256(json.dumps(url, ensure_ascii=False).encode()).digest()
            title = _title_key(article["title"])
            title_key = sha256(title.encode()).digest() if title else url_key
            stamp = article["seen_at"]
            seen_at = datetime.fromisoformat(stamp) if stamp else observed
            if seen_at.tzinfo is None:
                seen_at = seen_at.replace(tzinfo=timezone.utc)
            if seen_at < cutoff:
                continue
            seen_at = min(seen_at, observed)
            yield market, url_key, title_key, seen_at.replace(tzinfo=None), json.dumps(article, ensure_ascii=False)


def collect_media_news():
    db = MarketDatabase(mysql_config_from_env())
    try:
        with db.conn.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 0)", (COLLECT_LOCK,))
            if cursor.fetchone()[0] != 1:
                return False
            cursor.execute("""
                SELECT 1 FROM gdelt_rss_collection
                WHERE id=1 AND TIMESTAMPDIFF(SECOND, '1970-01-01', last_attempt) DIV %s
                    = UNIX_TIMESTAMP() DIV %s
            """, (COLLECT_INTERVAL, COLLECT_INTERVAL))
            if cursor.fetchone():
                return False
            cursor.execute("""
                INSERT INTO gdelt_rss_collection (id, last_attempt) VALUES (1, UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE last_attempt=UTC_TIMESTAMP(6)
            """)
            cursor.execute("DELETE FROM gdelt_rss_articles WHERE seen_at < UTC_TIMESTAMP(6) - INTERVAL 7 DAY")
            markets = _latest_feed()
            rows = list(_archive_rows(markets, datetime.now(timezone.utc)))
            db.conn.begin()
            try:
                if rows:
                    cursor.executemany("""
                        INSERT INTO gdelt_rss_articles (market, url_key, title_key, seen_at, payload)
                        VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE url_key=gdelt_rss_articles.url_key
                    """, rows)
                cursor.execute("UPDATE gdelt_rss_collection SET last_success=UTC_TIMESTAMP(6) WHERE id=1")
                db.conn.commit()
            except Exception:
                db.conn.rollback()
                raise
            logger.info("GDELT RSS collected: matched=%d", len(rows))
            return True
    finally:
        db.close()


def run_media_collector(stop):
    while not stop.is_set():
        try:
            collect_media_news()
        except Exception:
            logger.exception("GDELT RSS collection failed")
        stop.wait(max(1, COLLECT_INTERVAL - time() % COLLECT_INTERVAL))


def market_media_news(market):
    if market not in GDELT_QUERIES:
        return {"status": "unconfigured", "items": [], "unavailable_sources": []}
    try:
        db = MarketDatabase(mysql_config_from_env())
        try:
            with db.conn.cursor() as cursor:
                cursor.execute("""
                    SELECT last_success, last_success < UTC_TIMESTAMP(6) - INTERVAL 10 MINUTE
                    FROM gdelt_rss_collection WHERE id=1
                """)
                state = cursor.fetchone()
                if state and state[0] is not None:
                    last_success, stale = state
                    cursor.execute("""
                        SELECT payload FROM gdelt_rss_articles WHERE market=%s
                          AND seen_at >= UTC_TIMESTAMP(6) - INTERVAL 7 DAY
                        ORDER BY seen_at DESC, url_key DESC LIMIT 12
                    """, (market,))
                    return {
                        "status": "stale" if stale else "ok", "items": [json.loads(row[0]) for row in cursor.fetchall()],
                        "unavailable_sources": [], "last_success_at": last_success.replace(tzinfo=timezone.utc).isoformat(),
                    }
        finally:
            db.close()
    except (MySQLError, ValueError):
        logger.exception("Could not read the GDELT RSS archive")
    return {"status": "unavailable", "items": [], "unavailable_sources": ["GDELT RSS"]}
