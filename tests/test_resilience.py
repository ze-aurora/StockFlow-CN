# 网络韧性与降级测试：验证"用着用着不能用了"的防御
import pandas as pd

from stockflow.dataflows import akshare_source as src


def _kline_df(n=30):
    import numpy as np
    rng = np.random.RandomState(7)
    close = pd.Series(10 + np.cumsum(rng.normal(0, 0.1, n)))
    return pd.DataFrame({
        "日期": pd.date_range("2026-07-01", periods=n).strftime("%Y-%m-%d"),
        "开盘": close.shift(1).fillna(close.iloc[0]), "收盘": close,
        "最高": close + 0.1, "最低": close - 0.1,
        "成交量": rng.uniform(1e6, 2e6, n), "成交额": rng.uniform(1e7, 2e7, n),
    })


def test_fetch_with_retry_success_first_try():
    calls = []

    def ok():
        calls.append(1)
        return "data"
    assert src._fetch_with_retry(ok, retries=3, delay=0) == "data"
    assert len(calls) == 1


def test_fetch_with_retry_recovers_on_second():
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("模拟断连")
        return "data"
    assert src._fetch_with_retry(flaky, retries=3, delay=0) == "data"
    assert state["n"] == 2


def test_fetch_with_retry_all_fail_returns_none():
    def always_fail():
        raise ConnectionError("一直失败")
    assert src._fetch_with_retry(always_fail, retries=2, delay=0) is None


def test_fetch_with_retry_empty_returns_none():
    assert src._fetch_with_retry(lambda: None, retries=1, delay=0) is None


def test_tencent_parse_dict_rows_ignored():
    """腾讯返回的行尾部可能带 dict 元数据 —— 解析器必须跳过非法行而不崩溃。"""
    import requests
    from unittest.mock import patch, MagicMock

    rows = [
        ["2026-09-01", "10.0", "10.5", "10.6", "9.9", "1000000", {"extra": "元数据dict"}],
        ["2026-09-02", "10.5", "10.4", "10.7", "10.3", "900000"],
    ]
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"data": {"sh600036": {"qfqday": rows}}}
    with patch.object(requests, "get", return_value=mock_resp):
        df = src._fetch_ohlc_tencent("600036", "2026-09-01", "2026-09-02", retries=1)
    assert df is not None
    assert len(df) == 2  # 两行都解析成功（成交额 None 而非崩溃）


def test_tencent_market_fallback_integration(monkeypatch):
    """东财失败 → 自动切腾讯源 → 数据完整性正常（多时间框架/量价段都在）。"""
    import akshare as ak
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    def east_fail(*a, **k):
        raise ConnectionError("东财被阻断")
    monkeypatch.setattr(ak, "stock_zh_a_hist", east_fail)

    good_rows = []
    import numpy as np
    rng = np.random.RandomState(3)
    close = 40 + np.cumsum(rng.normal(0, 0.2, 70))
    dates = pd.date_range("2026-05-25", periods=70).strftime("%Y-%m-%d")
    for d, c in zip(dates, close):
        good_rows.append([d, f"{c:.3f}", f"{c + 0.1:.3f}", f"{c + 0.3:.3f}",
                          f"{c - 0.3:.3f}", "800000"])

    import requests
    from unittest.mock import patch, MagicMock
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"data": {"sh600036": {"qfqday": good_rows}}}
    with patch.object(requests, "get", return_value=mock_resp):
        text = src.get_market_data("600036", "2026-09-04", cache_ttl=0)

    assert "腾讯行情" in text            # 标注了备用源
    assert "近5日" in text               # 多时间框架段存在
    assert "量价关系" in text            # 量价段存在
    assert "阶段涨跌幅" in text


def test_market_total_outage_degrades_gracefully(monkeypatch):
    """双源全断 → 明确的降级文本（不抛异常），流水线可继续。"""
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    def raise_err(*a, **k):
        raise ConnectionError("网络不可用")

    import akshare as ak
    monkeypatch.setattr(ak, "stock_zh_a_hist", raise_err)
    monkeypatch.setattr(src, "_fetch_ohlc_tencent", raise_err)

    text = src.get_market_data("600036", "2026-09-04", cache_ttl=0)
    assert "暂时无法获取" in text
    assert "600036" in text
