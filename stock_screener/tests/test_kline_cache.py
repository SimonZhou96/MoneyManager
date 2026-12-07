from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

from stock_terminal.models import KlinePoint
from stock_terminal.service import StockTerminalService
from web.kline_cache import KlineLRU


class KlineCacheTests(TestCase):
    def test_50_symbols_share_capacity_and_access_refreshes_lru_order(self):
        cache = KlineLRU()
        load = Mock(return_value=[{"close": 100}])
        def fetch(symbol, variant="1d"):
            return cache.get(symbol, variant, load, ttl=lambda _: 60)

        index = ("index", "^NDX")
        fetch(index)
        for i in range(49):
            fetch(("stock", "US", str(i)))
        rows, hit = fetch(index)
        rows[0]["close"] = 0
        self.assertTrue(hit)
        fetch(("stock", "US", "49"))
        self.assertEqual(fetch(index), ([{"close": 100}], True))
        self.assertFalse(fetch(("stock", "US", "0"))[1])

    def test_variants_are_independent_and_expire(self):
        clock = Mock(return_value=0)
        cache = KlineLRU(variants_per_symbol=2, clock=clock)
        load = Mock(return_value=[1])
        def fetch(variant):
            return cache.get("symbol", variant, load, ttl=lambda _: 60)

        for variant in ("1d", "1m", "5m"):
            self.assertFalse(fetch(variant)[1])
        self.assertFalse(fetch("1d")[1])
        self.assertTrue(fetch("1d")[1])
        clock.return_value = 60
        self.assertFalse(fetch("1d")[1])

    def test_concurrent_requests_share_upstream_load(self):
        cache = KlineLRU()
        started, release = Event(), Event()
        def load():
            started.set()
            self.assertTrue(release.wait(3))
            return [1]
        loader = Mock(side_effect=load)
        def fetch():
            return cache.get(("index", "^NDX"), "1d", loader, ttl=lambda _: 60)

        with ThreadPoolExecutor(8) as pool:
            lead = pool.submit(fetch)
            self.assertTrue(started.wait(3))
            others = [pool.submit(fetch) for _ in range(7)]
            release.set()
            self.assertEqual(lead.result(timeout=3), ([1], False))
            self.assertTrue(all(result.result(timeout=3) == ([1], True) for result in others))
        loader.assert_called_once()

    def test_stock_service_reuses_data_for_pagination_and_isolates_timeframe_and_limit(self):
        at = datetime(2026, 12, 4, tzinfo=timezone.utc)
        provider = Mock(name="quotes")
        provider.name = "quotes"
        provider.fetch_klines.return_value = [KlinePoint(at=at, open=9, high=11, low=8, close=10)]
        cache = KlineLRU()
        first = StockTerminalService(None, [provider], kline_cache=cache)
        next_request = StockTerminalService(None, [provider], kline_cache=cache)
        self.assertEqual(first.get_klines("US", "US.AAPL", "1d", 300)["source_status"]["kline"]["status"], "fresh")
        cached = next_request.get_klines("US", "US.AAPL", "1d", 300, before=at)
        self.assertEqual(cached["source_status"]["kline"]["status"], "cached")
        self.assertEqual(cached["rows"], [])
        provider.fetch_klines.assert_called_once_with("US", "US.AAPL", "1d", 300)
        next_request.get_klines("US", "US.AAPL", "5m", 300)
        next_request.get_klines("US", "US.AAPL", "1d", 500)
        self.assertEqual(provider.fetch_klines.call_count, 3)
