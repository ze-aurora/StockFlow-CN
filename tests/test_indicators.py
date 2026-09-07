# 技术指标单元测试（纯 pandas，无网络）
import pandas as pd

from stockflow.dataflows.indicators import (attach_all_indicators, boll, kdj,
                                             macd, ma, rsi)


def _synthetic_df(n=120):
    import numpy as np
    rng = np.random.RandomState(42)
    close = pd.Series(100 + np.cumsum(rng.normal(0, 1, n)))
    high = close + rng.uniform(0, 1, n)
    low = close - rng.uniform(0, 1, n)
    return pd.DataFrame({
        "open": close.shift(1).fillna(close.iloc[0]),
        "close": close, "high": high, "low": low,
        "volume": rng.uniform(1e6, 2e6, n),
    })


def test_ma_matches_rolling_mean():
    df = _synthetic_df()
    out = ma(df["close"], 5)
    assert out.iloc[4] == df["close"].iloc[0:5].mean()
    assert pd.isna(out.iloc[3])


def test_rsi_bounds():
    df = _synthetic_df()
    r = rsi(df["close"], 14)
    assert r.iloc[-1] >= 0 and r.iloc[-1] <= 100


def test_rsi_all_up_is_100():
    close = pd.Series(range(1, 50), dtype=float)
    r = rsi(close, 14)
    assert abs(r.iloc[-1] - 100.0) < 1e-6  # 只涨不跌 → RSI=100


def test_macd_shape_and_columns():
    df = _synthetic_df()
    m = macd(df["close"])
    assert list(m.columns) == ["DIF", "DEA", "MACD"]
    assert len(m) == len(df)


def test_boll_bands_order():
    df = _synthetic_df()
    b = boll(df["close"], 20)
    last = b.iloc[-1]
    assert last["BOLL_LOW"] < last["BOLL_MID"] < last["BOLL_UP"]


def test_kdj_values():
    df = _synthetic_df()
    k = kdj(df["high"], df["low"], df["close"])
    assert all(col in k.columns for col in ("K", "D", "J"))


def test_attach_all_indicators_adds_columns():
    df = _synthetic_df()
    out = attach_all_indicators(df)
    expected = ["MA5", "MA10", "MA20", "MA60", "DIF", "DEA", "MACD",
                "RSI14", "BOLL_MID", "BOLL_UP", "BOLL_LOW", "K", "D", "J"]
    for col in expected:
        assert col in out.columns, f"缺少列 {col}"
    assert len(out) == len(df)
