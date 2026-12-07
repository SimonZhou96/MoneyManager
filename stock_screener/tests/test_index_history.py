from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web import indices
from web.auth import require_user
from web.kline_cache import KlineLRU


class IndexHistoryTests(TestCase):
    def test_retries_next_source_when_recent_index_bar_has_wrong_scale(self):
        through = "2026-12-04"
        previous = indices._valid_bar("2026-12-03", 27307.98, 27747.08, 27260.34, 27610.99)
        bad = indices._valid_bar(through, 9.95, 10.01, 9.85, 9.95)
        verified = indices._valid_bar(through, 27000, 27300, 26800, 26900)

        with (
            patch.object(indices, "_load_nasdaq", return_value=[previous]),
            patch.object(indices, "_load_tencent", return_value=[previous, bad]),
            patch.object(indices, "_load_eastmoney", return_value=[previous, verified]) as backup,
            patch.object(indices, "_load_yahoo") as yahoo,
            self.assertLogs(indices.logger, level="WARNING"),
        ):
            rows, source = indices.load_bars("^NDX", through=through)

        self.assertEqual((rows[-1], source), (verified, "东方财富"))
        backup.assert_called_once_with("^NDX", "2y", through)
        yahoo.assert_not_called()

    def test_all_bad_sources_return_unavailable(self):
        through = "2026-12-04"
        previous = indices._valid_bar("2026-12-03", 27307.98, 27747.08, 27260.34, 27610.99)
        bad = indices._valid_bar(through, 9.95, 10.01, 9.85, 9.95)

        with (
            patch.object(indices, "_load_nasdaq", return_value=[]),
            patch.object(indices, "_load_tencent", return_value=[previous, bad]),
            patch.object(indices, "_load_eastmoney", return_value=[]),
            patch.object(indices, "_load_yahoo", return_value=[]),
            self.assertLogs(indices.logger, level="WARNING"),
        ):
            with self.assertRaisesRegex(ValueError, "所有可用行情源"):
                indices.load_bars("^NDX", through=through)

    def test_previous_session_request_is_explicit_and_does_not_satisfy_latest(self):
        app = FastAPI()
        app.include_router(indices.router)
        app.dependency_overrides[require_user] = lambda: True
        previous = indices._valid_bar("2026-12-03", 27307.98, 27747.08, 27260.34, 27610.99)

        def source(symbol, *, through):
            if through == "2026-12-04":
                raise ValueError("latest is unavailable")
            self.assertEqual(through, "2026-12-03")
            return [previous], "纳斯达克官网"

        with (
            TestClient(app) as client,
            patch.object(indices, "chart_kline_cache", KlineLRU()),
            patch.object(indices, "session_dates", return_value=("2026-12-04", [], "XNYS", 0)),
            patch.object(indices, "load_bars", side_effect=source),
        ):
            url = "/api/indices/%5ENDX"
            latest = client.get(url)
            self.assertEqual(latest.status_code, 503)
            self.assertEqual(latest.headers["X-Kline-Cache"], "MISS")
            historical = client.get(url, params={"previous_session": "true"})
            self.assertEqual(historical.status_code, 200)
            self.assertEqual(historical.headers["X-Kline-Cache"], "MISS")
            self.assertEqual(historical.json()["rows"], [previous])
            self.assertEqual(client.get(url, params={"previous_session": "true"}).headers["X-Kline-Cache"], "HIT")
            latest = client.get(url)
            self.assertEqual(latest.status_code, 503)
            self.assertEqual(latest.headers["X-Kline-Cache"], "HIT")
