from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
from unittest.mock import Mock, patch

import market_sentiment as sentiment
from potential_analysis.macro_timeseries import MacroCache
from signal_analysis.llm_providers import SignalAnalysisPromptBuilder
from signal_analysis.models import ScreeningSignalRow
from web import index_outlook_jobs


def test_snapshot_keeps_available_metrics_and_reuses_successes_and_failures():
    calls = Counter()

    def fetch(source, _url):
        calls[source.market, source.kind] += 1
        if source.market == "HK":
            raise ValueError("invalid provider payload")
        if source.market == "KR" and source.kind == "volatility":
            return date(2020, 1, 1), 32
        return date(2026, 12, 4), 0 if source.kind == "greed" else 22.5

    class Clock:
        @staticmethod
        def now(_zone):
            return datetime(2026, 12, 7)

    with patch.object(sentiment, "_cache", MacroCache()), patch.object(sentiment, "_fetch", side_effect=fetch), \
            patch.object(sentiment, "datetime", Clock), ThreadPoolExecutor(max_workers=4) as callers:
        snapshots = list(callers.map(lambda _: sentiment.market_sentiment_snapshot(), range(8)))

    first = snapshots[0]
    assert all(snapshot == first for snapshot in snapshots)
    assert len(first) == len(sentiment._SOURCES) - 2
    assert {row["value"] for row in first if row["kind"] == "greed"} == {0}
    assert len(calls) == len(sentiment._SOURCES)
    assert set(calls.values()) == {1}


def _observations():
    return [
        {"market": market, "kind": kind, "indicator": f"{market}-{kind}", "basis": "fixture",
         "value": value, "date": "2026-12-04", "source": "test"}
        for market, kind, value in (("JP", "volatility", 27), ("CN", "volatility", 19),
                                    ("CN", "greed", 10), ("US", "greed", 40))
    ]


def test_signal_prompt_includes_both_local_metrics_and_all_other_metrics():
    with patch("signal_analysis.llm_providers.market_sentiment_snapshot", return_value=_observations()):
        payload = json.loads(SignalAnalysisPromptBuilder.user_prompt("A", [], [], [], [], {}))
    assert [row["kind"] for row in payload["market_sentiment"]["local"]] == ["volatility", "greed"]
    assert [row["market"] for row in payload["market_sentiment"]["references"]] == ["JP", "US"]
    assert sentiment.SENTIMENT_GUIDANCE in payload["task"]

    unavailable = sentiment.sentiment_context("GB", _observations())
    assert unavailable["local"] == []
    assert unavailable["references"] == _observations()


def test_index_explanation_sends_local_and_reference_metrics_in_one_model_call():
    context = sentiment.sentiment_context("JP", _observations())
    provider = Mock(is_available=True, model_name="test-model")
    provider.complete_json.return_value = {"conclusion": "结论", "drivers": "", "watch": "", "review": ""}
    with patch.object(index_outlook_jobs.LLMProviderFactory, "from_env", return_value=provider):
        index_outlook_jobs._explain("test-user", {}, {}, [], {}, {}, "test prompt", market_sentiment=context)

    provider.complete_json.assert_called_once()
    call = provider.complete_json.call_args.kwargs
    assert sentiment.SENTIMENT_GUIDANCE in call["system_prompt"]
    assert json.loads(call["user_prompt"])["market_sentiment"] == context
    assert [row["market"] for row in context["local"]] == ["JP"]
    assert len(context["references"]) == 3


def test_stock_report_prompt_uses_the_saved_snapshot_once():
    saved = sentiment.sentiment_context("A", _observations())
    signal = ScreeningSignalRow(
        index=0, code="600519", name="样本", market="A", market_label="A 股",
        pe_ratio="", market_cap="", sector="", conditions_met="",
        instrument_report_context={"screening_passed": False, "market_sentiment": saved},
    )
    with patch("signal_analysis.llm_providers.market_sentiment_snapshot") as fetch:
        payload = json.loads(SignalAnalysisPromptBuilder.user_prompt("A", [signal], [], [], [], {}))
    fetch.assert_not_called()
    assert payload["market_sentiment"] == saved
    assert payload["signals"][0]["instrument_report_context"] == {"screening_passed": False}
    assert signal.instrument_report_context["market_sentiment"] == saved
