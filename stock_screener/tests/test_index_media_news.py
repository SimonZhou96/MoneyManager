import json
from datetime import datetime, timezone
import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from potential_analysis.macro_timeseries import MacroCache
from web import index_media_news as media
from web import index_outlook, index_outlook_jobs as outlook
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

    def test_one_rss_read_routes_stories_to_markets_and_keeps_all_matches(self):
        xml = b"""<rss><channel>
            <item><title>Nikkei 225 falls</title><link>https://example.com/jp</link></item>
            <item><title>Federal Reserve holds rates</title><link>https://example.com/us</link></item>
        </channel></rss>"""
        rss = MagicMock()
        rss.__enter__.return_value = rss
        rss.iter_content.return_value = [xml]
        with patch.object(media.requests, "get", return_value=rss) as get:
            markets = media._latest_feed()
        self.assertEqual([row["url"] for row in markets["JP"]], ["https://example.com/jp"])
        self.assertEqual([row["url"] for row in markets["US"]], ["https://example.com/us"])
        self.assertEqual(markets["EU"], [])
        get.assert_called_once_with(media.GDELT_LATEST_RSS, stream=True, timeout=(3, 5))

    def test_archive_keys_match_reposts_and_tracking_urls_across_polls(self):
        now = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
        def rows(url, title, stamp):
            articles = media._articles([{"url": url, "title": title, "seendate": stamp}])
            return list(media._archive_rows({"US": articles}, now))

        first = rows("https://example.com/fed?utm_source=rss", "Fed holds rates", "20261204T080000Z")[0]
        same_url = rows("https://example.com/fed?utm_source=mail", "Fed update", None)[0]
        repost = rows("https://other.example/fed", "Fed holds rates — Reuters", "2026-12-04")[0]
        self.assertEqual(first[1], same_url[1])
        self.assertEqual(first[2], repost[2])
        self.assertEqual(rows("https://example.com/old", "Fed archive", "20261126T080000Z"), [])

    def test_market_read_uses_mysql_even_when_the_last_rss_collection_is_stale(self):
        database = Mock()
        cursor = Mock()
        database.conn.cursor.return_value = nullcontext(cursor)
        cursor.fetchone.return_value = (datetime(2026, 12, 4, 8), True)
        cursor.fetchall.return_value = [(json.dumps({"url": "https://example.com/us"}),)]
        with patch.object(media, "MarketDatabase", return_value=database), patch.object(media.requests, "get") as get:
            feed = media.market_media_news("US")
        self.assertEqual(feed["status"], "stale")
        self.assertEqual(feed["items"], [{"url": "https://example.com/us"}])
        self.assertIn("INTERVAL 7 DAY", cursor.execute.call_args.args[0])
        get.assert_not_called()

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

    def test_index_job_saves_next_range_and_keeps_news_trial(self):
        bars = [{"date": "2026-12-03", "open": n, "high": n + 1, "low": n, "close": n + 1}
                for n in range(1, 40)]
        official = {"items": [{"title": "Official release", "url": "https://example.com/official",
                               "published_at": "2026-12-04T14:00:00Z"}], "unavailable_sources": [], "status": "ok"}
        reports = {"items": [{"title": "Media coverage", "url": "https://example.com/news",
                              "seen_at": "2026-12-04T15:00:00Z"},
                             {"title": "Future news", "url": "https://example.com/future",
                              "seen_at": "2026-12-04T17:00:00Z"}],
                   "unavailable_sources": [], "status": "ok"}
        database = Mock()
        cursor = Mock(rowcount=1)
        database.conn.cursor.return_value = nullcontext(cursor)
        cursor.fetchone.side_effect = [(1, "^NDX"), None]
        provider = Mock(is_available=True, model_name="fixture-model")
        provider.complete_json.return_value = {
            "conclusion": "偏涨，依据有限。", "drivers": "近几日日线走高。",
            "watch": "留意收盘能否守住支撑。", "review": "",
            "news_direction": "跌", "news_reason": "两条消息显示压力。", "news_ids": ["official-1", "media-1"],
        }
        sessions = ["2026-12-07"]
        forecast = {"date": sessions[0], "high": 41, "low": 38, "lookback_sessions": 60}
        with (
            patch.object(outlook, "MarketDatabase", return_value=database),
            patch.object(outlook, "mysql_config_from_env"),
            patch.object(outlook, "datetime", wraps=datetime) as clock,
            patch.object(index_outlook, "history_cache", MacroCache()),
            patch.object(indices, "load_bars", return_value=(bars, "fixture")),
            patch.object(index_outlook, "estimate_next_range", return_value={"range_forecast": forecast}) as estimate,
            patch.object(outlook, "next_intraday_direction", return_value="涨") as trial_direction,
            patch.object(outlook, "market_news", return_value=official),
            patch.object(outlook, "market_media_news", return_value=reports) as media_news,
            patch.object(outlook, "market_sentiment_snapshot", return_value=[]),
            patch.object(outlook, "load_account_provider_values", return_value={}),
            patch.object(outlook.LLMProviderFactory, "from_env", return_value=provider),
            patch.object(outlook, "MySqlReportRepository") as repository,
        ):
            clock.now.side_effect = lambda zone: datetime(2026, 12, 4, 16, tzinfo=timezone.utc).astimezone(zone)
            repository.return_value.index_news_trials.return_value = []
            repository.return_value.recent_for_instrument.return_value = [{
                "report_id": "previous", "task_date": "2026-12-03", "summary": "前次观察",
                "content": {"explanation": "前次结论", "index_outlook": {"direction": "偏弱"}},
            }]
            outlook.run_job("test-media")
        media_news.assert_called_once_with("US")
        estimate.assert_called_once_with(bars, sessions[0], "XNYS")
        trial_direction.assert_called_once_with(bars, 1)
        repository.return_value.recent_for_instrument.assert_called_once_with(
            "index_outlook", 1, "US", "^NDX", None, limit=5,
        )
        provider.complete_json.assert_called_once()
        self.assertIn("<shuorenhua_skill>", provider.complete_json.call_args.kwargs["system_prompt"])
        self.assertIn("独立判断", provider.complete_json.call_args.kwargs["system_prompt"])
        self.assertIn("优先核对本市场的恐慌和贪婪读数", provider.complete_json.call_args.kwargs["system_prompt"])
        self.assertEqual(provider.complete_json.call_args.kwargs["json_schema"]["required"],
                         ["conclusion", "drivers", "watch", "review", "news_direction", "news_reason", "news_ids"])
        prompt = json.loads(provider.complete_json.call_args.kwargs["user_prompt"])
        self.assertEqual(prompt["recent_daily_ohlc"], bars[-30:])
        self.assertEqual(prompt["official_news"], official)
        self.assertEqual(prompt["media_news"], reports)
        self.assertEqual(prompt["market_snapshot"]["sessions"], sessions)
        self.assertEqual(prompt["market_snapshot"]["base_date"], "2026-12-03")
        self.assertEqual(prompt["completed_review"], [])
        self.assertNotIn("estimate", prompt)
        self.assertNotIn("previous_reports", prompt)
        for field in ("range_forecast", "direction", "daily_forecasts", "reference_close", "calibration"):
            self.assertNotIn(field, prompt["market_snapshot"])
        report = repository.return_value.save.call_args.args[0]
        self.assertEqual(report["content"]["news"], official["items"])
        self.assertEqual(report["content"]["media_news"], reports)
        self.assertEqual(report["content"]["index_outlook"]["range_forecast"], forecast)
        self.assertNotIn("daily_forecasts", report["content"]["index_outlook"])
        self.assertEqual(report["timeframe"], "1 个交易日")
        self.assertEqual(report["content"]["previous_reports"][0]["forecast"]["direction"], "偏弱")
        self.assertEqual(report["content"]["index_outlook"]["forecast_offset_sessions"], 1)
        trial = report["content"]["index_news_trial"]
        self.assertEqual(trial["session"], "2026-12-07")
        self.assertEqual(trial["baseline_direction"], "涨")
        self.assertEqual(trial["adjusted"]["direction"], "跌")
        self.assertEqual(trial["model"], "fixture-model")
        self.assertEqual(trial["evaluation"], {"session_count": 0})
        self.assertEqual([item["title"] for item in trial["news"]], ["Official release", "Media coverage"])
        self.assertEqual(prompt["next_session_news_trial"]["news"], trial["news"])
        self.assertEqual(report["content"]["explanation"],
                         "一句话结论\n偏涨，依据有限。\n\n为什么\n近几日日线走高。\n\n接下来观察什么\n留意收盘能否守住支撑。")
        database.conn.commit.assert_called_once()
