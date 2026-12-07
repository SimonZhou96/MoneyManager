"""Run the frozen NDX validator with market data reachable from the ECS."""
from datetime import date
from io import StringIO

import pandas as pd
import requests

import run_ndx_forward_validation as validation
from web.indices import _load_nasdaq, _load_tencent

VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
SOURCES = {"NDX": "Nasdaq index history", "SSE": "Tencent index history",
           "HSI": "Tencent index history", "VIX": "Cboe official close",
           "NQ": "NQ1 minute candles"}


def daily_frame(symbol):
    if symbol == "^VIX":
        response = requests.get(VIX_URL, timeout=(3, 8))
        response.raise_for_status()
        frame = pd.read_csv(StringIO(response.text), usecols=["DATE", "CLOSE"], parse_dates=["DATE"])
        return frame.set_index("DATE").rename(columns={"CLOSE": "close"}).sort_index().tail(100)
    load = _load_nasdaq if symbol == "^NDX" else _load_tencent
    bars = load(symbol, "1y", date.today().isoformat())
    if not bars:
        raise ValueError(f"No index bars for {symbol}")
    frame = pd.DataFrame(bars).set_index("date")
    frame.index = pd.to_datetime(frame.index)
    return frame.sort_index().tail(100)


def main():
    publish = validation.publish_once

    def publish_with_sources(path, data, deadline=None):
        if path.parent.name == "forecasts":
            data = {**data, "market_data_vendors": SOURCES}
        elif path.parent.name == "scores":
            data = {**data, "actual_ohlc_vendor": SOURCES["NDX"]}
        return publish(path, data, deadline=deadline)

    validation.daily_frame = daily_frame
    validation.publish_once = publish_with_sources
    validation.main()


if __name__ == "__main__":
    main()
