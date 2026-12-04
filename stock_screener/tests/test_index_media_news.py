import json
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import requests

from potential_analysis.macro_timeseries import MacroCache
from web import index_media_news as media
from web import index_outlook_jobs as outlook
from web import indices
from web.auth import require_user


class IndexMediaNewsTest(unittest.TestCase):
    def test_syndicated_titles_and_tracking_urls_keep_a_single_original_link(self):
        stamp = "20261204T080000Z"
        rows = [
            {"url": "https://publisher.example/market", "title": "Fed holds rates — Reuters", "seendate": stamp},
            {"url": "https://www.reuters.com/market?utm_medium=rss", "title": "Fed holds rates", "seendate": stamp},
            {"url": "https://www.reuters.com/market?utm_medium=mail", "title": "Fed policy update", "seendate": stamp},
            {"url": "https://publisher.example/rates", "title": "Why the Fed could cut rates next year", "seendate": stamp},
            {"url": "https://mobile.x.com/news/1", "title": "Fed outlook", "seendate": stamp},
        ]
        articles = media._articles(rows)
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0]["url"], rows[1]["url"])
        self.assertEqual(articles[0]["seen_at"], "2026-12-04T08:00:00+00:00")
        self.assertIsNone(articles[0]["published_at"])

    def test_doc_limit_uses_one_global_rss_snapshot_across_markets(self):
        xml = b"""<rss><channel>
            <item><title>Nikkei 225 falls</title><link>https://example.com/jp</link></item>
            <item><title>Federal Reserve holds rates</title><link>https://example.com/us</link></item>
        </channel></rss>"""
        doc = Mock(status_code=429)
        doc.raise_for_status.side_effect = requests.HTTPError(response=doc)
        rss = Mock()
        rss.__enter__ = Mock(return_value=rss)
        rss.__exit__ = Mock(return_value=False)
        rss.iter_content.return_value = [xml]
        with (
            patch.object(media, "news_redis", return_value=None),
            patch.object(media, "cache", MacroCache()),
            patch.object(media, "latest_cache", MacroCache()),
            patch.object(media, "_next_request", 0.0),
            patch.object(media.requests, "get", side_effect=[doc, rss]) as get,
        ):
            japan = media.market_media_news("JP")
            usa = media.market_media_news("US")
        self.assertEqual(japan["status"], "partial")
        self.assertEqual([row["url"] for row in japan["items"]], ["https://example.com/jp"])
        self.assertEqual([row["url"] for row in usa["items"]], ["https://example.com/us"])
        self.assertEqual([call.args[0] for call in get.call_args_list], [media.GDELT_URL, media.GDELT_LATEST_RSS])

    def test_doc_queries_market_once_and_returns_publisher_url(self):
        response = Mock(status_code=200)
        response.json.return_value = {"articles": [{"title": "Stocks move after ECB decision",
                                                    "url": "https://example.com/euro", "seendate": "20261204T080000Z"}]}
        with patch.object(media, "_reserve_request"), patch.object(media.requests, "get", return_value=response) as get:
            result = media._fetch("EU")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["items"][0]["url"], "https://example.com/euro")
        get.assert_called_once()
        self.assertIn("European Central Bank", get.call_args.kwargs["params"]["query"])
        self.assertEqual(get.call_args.kwargs["params"]["timespan"], "7d")

    def test_page_keeps_official_and_media_routes_scoped_to_the_selected_market(self):
        app = FastAPI()
        app.include_router(indices.router)
        app.include_router(indices.market_news_router)
        app.dependency_overrides[require_user] = lambda: True
        client = TestClient(app)
        empty = {"status": "ok", "items": [], "unavailable_sources": []}
        with (
            patch.object(indices, "market_media_news", return_value=empty) as media_news,
            patch.object(indices, "market_news", return_value=empty) as official_news,
        ):
            self.assertEqual(client.get("/api/indices/%5EKQ11/media-news").json(), empty)
            self.assertEqual(client.get("/api/indices/%5EKQ11/macro-news").json(), empty)
            self.assertEqual(client.get("/api/market-news/A/official").json(), empty)
            self.assertEqual(client.get("/api/market-news/CN/media").json(), empty)
            self.assertEqual(client.get("/api/indices/UNKNOWN/media-news").status_code, 404)
        self.assertEqual([call.args for call in media_news.call_args_list], [("KR",), ("CN",)])
        self.assertEqual([call.args for call in official_news.call_args_list], [("KR",), ("CN",)])

    def test_weekly_job_sends_latest_ohlc_with_both_feeds_and_saves_media_snapshot(self):
        bars = [{"date": "2026-12-03", "open": n, "high": n + 1, "low": n, "close": n + 1}
                for n in range(1, 40)]
        official = {"items": [{"title": "Official release"}], "unavailable_sources": [], "status": "ok"}
        reports = {"items": [{"title": "Media coverage", "url": "https://example.com/news"}],
                   "unavailable_sources": [], "status": "ok"}
        database = Mock()
        cursor = Mock(rowcount=1)
        database.conn.cursor.return_value = nullcontext(cursor)
        cursor.fetchone.side_effect = [(1, "^NDX"), None]
        provider = Mock(is_available=True, model_name="fixture-model")
        provider.complete_json.return_value = {"analysis": "分析结果"}
        with (
            patch.object(outlook, "MarketDatabase", return_value=database),
            patch.object(outlook, "mysql_config_from_env"),
            patch.object(outlook, "history_cache", MacroCache()),
            patch.object(outlook, "session_dates", return_value=("2026-12-03", ["2026-12-04"], "XNYS")),
            patch.object(indices, "load_bars", return_value=(bars, "fixture")),
            patch.object(outlook, "estimate", return_value={"direction": "偏强", "reference_close": 40}),
            patch.object(outlook, "market_news", return_value=official),
            patch.object(outlook, "market_media_news", return_value=reports) as media_news,
            patch.object(outlook, "load_account_provider_values", return_value={}),
            patch.object(outlook.LLMProviderFactory, "from_env", return_value=provider),
            patch.object(outlook, "MySqlReportRepository") as repository,
        ):
            repository.return_value.recent_for_instrument.return_value = [{
                "report_id": "previous", "task_date": "2026-12-03", "summary": "前次观察",
                "content": {"explanation": "前次结论", "index_outlook": {"direction": "偏弱"}},
            }]
            outlook.run_job("test-media")
        media_news.assert_called_once_with("US")
        repository.return_value.recent_for_instrument.assert_called_once_with(
            "index_outlook", 1, "US", "^NDX", None, limit=5,
        )
        provider.complete_json.assert_called_once()
        prompt = json.loads(provider.complete_json.call_args.kwargs["user_prompt"])
        self.assertEqual(prompt["recent_daily_ohlc"], bars[-30:])
        self.assertEqual(prompt["official_news"], official)
        self.assertEqual(prompt["media_news"], reports)
        self.assertEqual(prompt["previous_reports"][0]["report_id"], "previous")
        self.assertEqual(prompt["previous_reports"][0]["task_date"], prompt["estimate"]["base_date"])
        self.assertEqual(prompt["previous_reports"][0]["forecast"]["direction"], "偏弱")
        report = repository.return_value.save.call_args.args[0]
        self.assertEqual(report["content"]["news"], official["items"])
        self.assertEqual(report["content"]["media_news"], reports)
        database.conn.commit.assert_called_once()
