"""H33 配置回放的口径测试：权重变换和净值记账。不访问网络。"""

import numpy as np
import pandas as pd
import pytest

from scripts import run_h33_allocation as h33


@pytest.fixture()
def market():
    days = pd.bdate_range("2020-01-01", periods=420)
    rng = np.random.default_rng(7)
    scale = {symbol: 0.01 for symbol in h33.PRODUCTS}
    scale.update({"511010.SS": 0.001, "IEF": 0.003, "518880.SS": 0.008})
    closes = pd.DataFrame({s: 100 * np.cumprod(1 + rng.normal(0, v, len(days))) for s, v in scale.items()}, index=days)
    traded = pd.DataFrame(True, index=days, columns=closes.columns)
    return closes.copy(), closes, closes.copy(), traded


def test_base_weights_sum_to_one_and_favor_low_volatility(market):
    _, closes, _, traded = market
    weights = h33.base_weights(closes, traded, closes.index[-1])
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["511010.SS"] > weights["IEF"] > weights["518880.SS"]
    assert h33.base_weights(closes, traded, closes.index[100]) is None


def test_leverage_schemes_keep_or_scale_ndx_exposure(market):
    _, closes, local, traded = market
    day = closes.index[-1]
    base = h33.targets("A", closes, local, traded, day)
    swap = h33.targets("B", closes, local, traded, day)
    boost = h33.targets("E", closes, local, traded, day)
    assert "QQQ" not in swap and swap["TQQQ"] == pytest.approx(base["QQQ"] / 3)
    assert sum(swap.values()) == pytest.approx(1.0)
    assert boost["TQQQ"] == pytest.approx(base["QQQ"])


def test_trend_schemes_exit_or_half_short_below_average(market):
    _, closes, local, traded = market
    local = local.copy()
    local.loc[local.index[-1], "QQQ"] = local["QQQ"].tail(h33.MA_WINDOW).mean() * 0.5
    day = closes.index[-1]
    base = h33.targets("A", closes, local, traded, day)
    flat = h33.targets("C", closes, local, traded, day)
    short = h33.targets("D", closes, local, traded, day)
    assert "QQQ" not in flat and "PSQ" not in flat
    assert short["PSQ"] == pytest.approx(base["QQQ"] / 2)


def test_flat_prices_lose_only_fees(market):
    _, closes, _, traded = market
    flat = pd.DataFrame(100.0, index=closes.index, columns=closes.columns)
    # 波动率仍用有波动的序列估计，成交和估值用不变的价格
    original = h33.base_weights
    h33.base_weights = lambda _closes, _traded, day: original(closes, traded, day)
    try:
        nav, rows, fees, turnover = h33.simulate("ALL_EQUITY", flat, flat, flat, traded, flat.index[0], flat.index[-1])
    finally:
        h33.base_weights = original
    assert rows and turnover == pytest.approx(1.0)
    assert nav.iloc[-1] == pytest.approx(1 - fees)
    assert fees == pytest.approx(0.5 * h33.FEE["A"] + 0.25 * h33.FEE["HK"] + 0.25 * h33.FEE["US"])
