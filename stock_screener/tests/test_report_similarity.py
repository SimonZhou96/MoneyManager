from datetime import date
from unittest import TestCase
from unittest.mock import Mock

from web.report_history import recent_report_context


def _report(report_id, report_date, headline, *, task_type="single_stock"):
    item = {"title": headline}
    stock = {
        "instrument_context": {"official_news": {"items": [item]}},
        "markets": [{"stocks": [{"analysis": {"summary": "个股旧判断"}}]}],
    }
    index = {
        "news": [item],
        "index_outlook": {"direction": "偏涨", "reference_close": 100.2, "move5_pct": 1, "atr_pct": 1},
    }
    return {
        "report_id": report_id, "task_date": report_date, "task_type": task_type,
        "title": report_id, "summary": headline, "content": index if task_type == "index_outlook" else stock,
    }


class SimilarReportTests(TestCase):
    def test_older_matching_event_ranks_first_and_stock_keeps_one_related_index(self):
        repository = Mock()
        repository.recent_for_instrument.side_effect = [
            [
                _report("new-but-unrelated", "2026-12-03", "公司发布产品"),
                _report("same-policy", "2026-11-15", "Traders price out a rate cut"),
                _report("other-topic", "2026-11-21", "本季度增长"),
            ],
            [
                _report("other-index", "2026-12-04", "Nonfarm payrolls", task_type="index_outlook"),
                _report("index-rate", "2026-12-04", "降息押注下滑", task_type="index_outlook"),
            ],
        ]
        references = recent_report_context(
            repository, "single_stock", "owner", "US", "US.AAPL", "2026-12-04", timeframe="1d",
            media_news={"items": [{"title": "投资者推迟首次降息预期"}]},
        )
        self.assertEqual([item["report_id"] for item in references], ["same-policy", "new-but-unrelated", "index-rate"])
        self.assertIn("同类事件：利率预期", references[0]["match_reasons"])
        self.assertEqual(references[2]["match_reasons"][0], "相关指数")
        self.assertEqual(references[2]["forecast"]["reference_close"], 100.2)
        own_call, index_call = repository.recent_for_instrument.call_args_list
        self.assertEqual(own_call.args, ("single_stock", "owner", "US", "US.AAPL", "2026-12-04"))
        self.assertEqual(own_call.kwargs["timeframe"], "1d")
        self.assertIn("利率预期", own_call.kwargs["keywords"])
        self.assertEqual(index_call.args, ("index_outlook", "owner", "US", "^GSPC", "2026-12-04"))
        self.assertTrue(index_call.kwargs["include_reference_date"])
        self.assertEqual(index_call.kwargs["since"], date(2026, 11, 4))
        self.assertEqual(index_call.kwargs["additional_indexes"], ("^NDX",))

    def test_a_share_reuses_china_index_even_when_own_lookup_fails(self):
        repository = Mock()
        repository.recent_for_instrument.side_effect = [
            RuntimeError("simulated DB read error"), [_report(
                "shanghai", "2026-12-03", "市场波动", task_type="index_outlook",
            )],
        ]
        with self.assertLogs("web.report_history", level="WARNING"):
            references = recent_report_context(
                repository, "single_stock", "owner", "A", "SH.600519", "2026-12-04", timeframe="1d",
            )
        self.assertEqual([item["report_id"] for item in references], ["shanghai"])
        self.assertEqual(repository.recent_for_instrument.call_args.args[2:4], ("CN", "000001.SS"))

    def test_index_keeps_latest_five_including_same_baseline_date(self):
        repository = Mock()
        older = _report("matches-kline", "2026-11-22", "常规行情", task_type="index_outlook")
        same_day = [_report(
            f"latest-{i}", "2026-12-04", "常规行情", task_type="index_outlook",
        ) for i in range(4)]
        older["content"]["index_outlook"].update(move5_pct=0, atr_pct=2)
        for report in same_day:
            report["content"]["index_outlook"].update(move5_pct=-8, atr_pct=7)
        daily = [{"date": "2026-12-07", "open": 101, "close": 102, "direction": "涨"}]
        same_day[0]["content"]["index_outlook"]["daily_forecasts"] = daily
        repository.recent_for_instrument.return_value = [*same_day, older]
        references = recent_report_context(
            repository, "index_outlook", "owner", "US", "^NDX", "2026-12-04",
            bars=[{"close": 100, "high": 101, "low": 99}] * 30,
        )
        self.assertEqual([r["report_id"] for r in references], [
            "latest-0", "latest-1", "latest-2", "latest-3", "matches-kline",
        ])
        self.assertIn("近期涨跌和波动接近", references[-1]["match_reasons"])
        self.assertEqual(references[0]["forecast"]["daily_forecasts"], daily)
        self.assertNotIn("daily_forecasts", references[-1]["forecast"])
        repository.recent_for_instrument.assert_called_once_with(
            "index_outlook", "owner", "US", "^NDX", None, limit=5,
        )
