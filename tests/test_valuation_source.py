# 估值源修复回归测试：stock_a_indicator_lg（akshare 1.18.94 已移除，导致 PE/PB 静默缺失）
# → 东财 stock_value_em + _normalize_valuation_em 列名归一适配器。
"""全程离线：零 LLM、零网络（akshare 接口用 monkeypatch 喂合成 DataFrame）。

覆盖：
1. 列名归一（含 总市值 元→亿、date 对象→'YYYY-MM-DD'、列漂移显式失败）；
2. as_of 时点过滤在新源上真实生效（曾风险：日期列没映射上，过滤静默失效）；
3. 估值源死亡路径必须打出「估值指标本次未取到」，双源全失败返回 None 不缓存；
4. 生产代码不得再引用 stock_a_indicator_lg。
"""
from pathlib import Path

import pandas as pd
import pytest

import stockflow.dataflows.akshare_source as src
from stockflow.dataflows.cache import get_cache


def _em_df(dates=("2026-06-01", "2026-08-20", "2026-09-04"), pe=5.05, pb=0.47):
    """东财 stock_value_em 真实列形状（实测 2026-09-24 拉取 000001/600519/300750/000004）。"""
    n = len(dates)
    return pd.DataFrame({
        "数据日期": [pd.Timestamp(d).date() for d in dates],   # 源侧就是 datetime.date 对象
        "当日收盘价": [11.3] * n, "当日涨跌幅": [-0.44] * n,
        "总市值": [219286875637.4] * n, "流通市值": [219284240398.3] * n,
        "总股本": [19405918198] * n, "流通股本": [19405684991] * n,
        "PE(TTM)": [pe] * n, "PE(静)": [5.14] * n, "市净率": [pb] * n,
        "PEG值": [-1.21] * n, "市现率": [0.62] * n, "市销率": [1.65] * n})


# ---------- 1. 列名归一 ----------

def test_normalize_maps_columns_and_units():
    out = src._normalize_valuation_em(_em_df())
    assert list(out.columns) == ["trade_date", "pe_ttm", "pb", "total_mv"]
    assert out["trade_date"].tolist() == ["2026-06-01", "2026-08-20", "2026-09-04"]  # 字符串，供 as_of 字典序过滤
    assert out["pe_ttm"].tolist() == [5.05] * 3
    assert out["pb"].iloc[-1] == pytest.approx(0.47)
    assert out["total_mv"].iloc[-1] == pytest.approx(2192.87, abs=0.01)  # 元 → 亿
    # 乱序输入 → 按日期升序（快照取末行，顺序错就是取错日期）
    shuffled = _em_df().iloc[::-1].reset_index(drop=True)
    assert src._normalize_valuation_em(shuffled)["trade_date"].is_monotonic_increasing


@pytest.mark.parametrize("bad", [
    None, pd.DataFrame(),
    _em_df().rename(columns={"数据日期": "日期"}),          # 日期列漂移
    _em_df().drop(columns=["PE(TTM)", "市净率"]),            # 估值列全没
    _em_df().rename(columns={"PE(TTM)": "市盈率(TTM)"}),     # 只认得 PB，PE 列名换掉
])
def test_normalize_fails_explicitly_on_schema_drift(bad):
    """宁可不给数据走『未取到』声明，也不给半截数据让 as_of 过滤静默失效。"""
    assert src._normalize_valuation_em(bad) is None


# ---------- 2. as_of 过滤在真实 fetch 路径上生效 ----------

def _purge(symbol: str, as_of: str = "latest") -> None:
    """只删本用例自己的 fundamentals 键。
    不用 get_cache().clear()：那是她真实的 .cache 磁盘缓存，整库清空会连
    /api/screen 的行情快照一起抹掉，下个请求就是一次全市场重建（本机因同类
    突发被打过临时封 IP）。"""
    get_cache().delete(f"fundamentals:{symbol}:{as_of}")


def _patch_both_sources(monkeypatch, val_frame):
    import akshare as ak
    fin = pd.DataFrame({"选项": ["常用指标"], "指标": ["净利润"],
                        "20260630": [2.0e8], "20251231": [3.5e8]})
    monkeypatch.setattr(ak, "stock_financial_abstract", lambda **k: fin, raising=False)
    monkeypatch.setattr(ak, "stock_value_em", lambda **k: val_frame, raising=False)


def test_as_of_filter_actually_trims_new_source(monkeypatch):
    """关键回归：新源日期列若不映射进 trade_date，这行过滤会因 `in columns` 判假而静默跳过。
    取 > as_of 的行必须整行消失，快照日期停在 as_of 之前。"""
    _patch_both_sources(monkeypatch, _em_df(
        dates=("2026-06-01", "2026-08-20", "2026-09-04", "2026-09-24")))
    _purge("600993", "2026-08-31")
    text = src.get_fundamentals("600993", cache_ttl=0, as_of="2026-08-31")
    assert "快照日期(估值行实际日期)=2026-08-20" in text
    assert "2026-09-04" not in text and "2026-09-24" not in text
    assert "PE_TTM=5.05" in text and "PB=0.47" in text
    _purge("600993", "2026-08-31")


def test_as_of_before_all_valuation_rows_degrades_to_finance_only(monkeypatch):
    """全部估值行都晚于 as_of → 估值按缺失处理并显式声明，不拿未来数据凑数。"""
    _patch_both_sources(monkeypatch, _em_df(dates=("2026-09-01",)))
    _purge("600992", "2026-06-30")
    text = src.get_fundamentals("600992", cache_ttl=0, as_of="2026-06-30")
    assert "【最新估值指标】" not in text
    assert "估值指标本次未取到" in text
    assert "净利润" in text  # 财务摘要不受估值失败牵连
    _purge("600992", "2026-06-30")


# ---------- 3. 死亡路径显式化（本次要修的静默失效） ----------

def test_dead_valuation_source_surfaces_notice(monkeypatch):
    """模拟下一个『stock_a_indicator_lg 式』事故：接口被删/抛 AttributeError →
    估值段必须换成中文显式声明，而不是无声消失。"""
    import akshare as ak
    _patch_both_sources(monkeypatch, _em_df())

    def boom(**k):
        raise AttributeError("module 'akshare' has no attribute 'stock_value_em'")
    monkeypatch.setattr(ak, "stock_value_em", boom, raising=False)
    _purge("600991")
    text = src.get_fundamentals("600991", cache_ttl=12 * 3600)  # 故意用生产 TTL：失败结果不许进缓存
    assert "估值指标本次未取到" in text and "待验证" not in text
    assert "PE_TTM" not in text  # 没有半截估值行混进来
    _purge("600991")


def test_financial_source_death_keeps_valuation(monkeypatch):
    """两源独立：财务摘要挂了不能丢估值（fail-safe 顺序）。"""
    import akshare as ak
    _patch_both_sources(monkeypatch, _em_df())
    monkeypatch.setattr(ak, "stock_financial_abstract",
                        lambda **k: (_ for _ in ()).throw(RuntimeError("网络断")),
                        raising=False)
    _purge("600990")
    text = src.get_fundamentals("600990", cache_ttl=0)
    assert "财务摘要本次未取到" in text
    assert "PE_TTM=5.05" in text and "快照日期(估值行实际日期)=2026-09-04" in text
    _purge("600990")


def test_both_sources_dead_returns_none_and_not_cached(monkeypatch):
    """双源全失败 → None（上层降级），且不写缓存。"""
    import akshare as ak
    monkeypatch.setattr(ak, "stock_financial_abstract", lambda **k: pd.DataFrame(), raising=False)
    monkeypatch.setattr(ak, "stock_value_em", lambda **k: None, raising=False)
    _purge("600989")
    assert src.get_fundamentals("600989", cache_ttl=12 * 3600) is None
    assert get_cache().get("fundamentals:600989:latest") is None
    _purge("600989")


# ---------- 4. 死引用根除 ----------

def test_source_no_longer_references_removed_akshare_fn():
    """死函数彻底除根：生产源码全文（含注释）不得再出现该名字。"""
    s = Path(src.__file__).read_text(encoding="utf-8")
    assert "stock_a_indicator_lg" not in s
    assert "ak.stock_value_em" in s
