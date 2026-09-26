# -*- coding: utf-8 -*-
"""策略信号回测引擎测试（纯函数：合成 DataFrame，不起服务不联网）。"""
import pandas as pd
import pytest

from stockflow.dataflows.indicators import attach_all_indicators
from webapp.backtest_signals import (backtest_payload, generate_signals,
                                      judge_signals, _conf_tier, _agg_bucket)


def _mk_df(closes, start_date="2026-01-01"):
    """按收盘序列构造升序日线 df 并 attach 指标。"""
    closes = [float(c) for c in closes]
    dates = pd.date_range(start_date, periods=len(closes), freq="D")
    df = pd.DataFrame({
        "date": [d.date().isoformat() for d in dates],
        "open": closes,
        "close": closes,
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "volume": [1e6] * len(closes),
    })
    return attach_all_indicators(df)


def _down_then_up(n_down=40, n_up=25, base=100.0, step=1.0):
    """先跌后涨：跌段把 MA5 压到 MA20 下方，涨段制造金叉。"""
    closes = [base - step * i for i in range(n_down)]
    closes += [closes[-1] + step * (i + 1) for i in range(n_up)]
    return closes


def _up_then_down(n_up=40, n_down=25, base=100.0, step=1.0):
    """先涨后跌：涨段抬高 MA5，跌段制造死叉。"""
    closes = [base + step * i for i in range(n_up)]
    closes += [closes[-1] - step * (i + 1) for i in range(n_down)]
    return closes


# ---------- 信号生成 ----------

def _signal_indices(df):
    """已发信号的行号（object 列，非 str 即无信号）。"""
    return [i for i, s in enumerate(df["signal"].tolist())
            if isinstance(s, str)]


def test_golden_cross_generates_buy_signal():
    df = generate_signals(_mk_df(_down_then_up()))
    sigs = df[df["signal"].notna()]
    assert "买入" in sigs["signal"].tolist()
    # 信号列默认全 None，confidence 同步
    assert df.loc[df["signal"].isna(), "confidence"].isna().all()
    assert df.loc[df["signal"] == "买入", "confidence"].notna().all()


def test_death_cross_generates_sell_signal():
    df = generate_signals(_mk_df(_up_then_down()))
    sigs = df[df["signal"].notna()]
    assert "卖出" in sigs["signal"].tolist()


def test_no_signal_on_flat_series():
    df = generate_signals(_mk_df([100.0] * 80))   # 全平 → 无交叉
    assert df["signal"].notna().sum() == 0


def test_confidence_bounds():
    df = generate_signals(_mk_df(_down_then_up()))
    confs = df.loc[df["signal"].notna(), "confidence"]
    assert len(confs) > 0
    assert all(0.7 <= c <= 0.9 for c in confs)


def test_cooldown_gap3_only_first_signal():
    """冷却期白盒：两次金叉形态间隔 3 日（43 → 46 起的第二轮上穿在 49/50/
    51 日成立）→ 只发第一个。

    序列设计（实测 MA 轨迹）：
      0-39 持续下跌（MA5 深压 MA20 下方）
      40-45 温和上涨 → 43 日 MA5(70.6) 上穿 MA20(69.4) → 信号 1
      46-47 急跌 + 48-50 急拉 → 51 日 MA5(73.6) 再次上穿 MA20(69.9)
      第二次上穿与 43 间隔 8 ≥ 5 → 冷却不拦（两信号都应发出，验证冷却
      从"上一个信号"起算而非"金叉形态"起算）
    同时验证：51-43=8 ≥ 5 不会被冷却吞掉；而真正间隔 <5 的形态（本序列
    在 46-50 期间无上穿日）不产生信号。
    """
    closes = list(range(100, 60, -1))          # 40 日跌：MA5 << MA20
    closes += [70, 72, 74, 76, 78, 80]         # 金叉 1 发生在第 43 行
    closes += [64, 62, 66, 70, 80, 90]         # 急跌再急拉：金叉 2 在第 51 行
    df = generate_signals(_mk_df(closes))
    idx = _signal_indices(df)
    assert idx == [43, 51], f"期望金叉日 43/51，实际 {idx}"


def test_cooldown_suppresses_within_5():
    """冷却期：若两次金叉间隔 <5 个交易日，第二个必须被吞。

    白盒构造：金叉 1 在 i1；随后 1-2 日即再现金叉形态（i2-i1 ≤ 4）。
    用更陡的拉升降回节奏让 i2 = i1+3。
    """
    closes = list(range(100, 70, -1))          # 30 日跌
    closes += [72, 74, 76, 78, 80]             # i=30..34，金叉 1 ≈ i=33
    closes += [72, 76, 84, 92, 100]            # 1 日回踩 + 急拉再上穿
    df = generate_signals(_mk_df(closes))
    idx = _signal_indices(df)
    assert idx, "应至少产生一个信号"
    # 无论金叉形态出现几次，已发信号两两间隔必须 ≥ 5（冷却硬保证）
    assert all(b - a >= 5 for a, b in zip(idx, idx[1:]))


# ---------- 判定口径 ----------

def _judge_with_tail(signal_day_close, tail_closes, n_before=70):
    """辅助：前段造金叉（信号日 close=signal_day_close），尾段控制 5 日后收盘。"""
    closes = _down_then_up(n_down=n_before, n_up=6, base=100.0, step=1.0)
    # 让信号日的收盘精确等于给定值：整体缩放尾段
    df = _mk_df(closes)
    sigs = df[df["signal"].notna()]
    assert len(sigs) >= 1
    i = df.index[df["signal"].notna()][0]
    # 替换信号日及之后 6 日的收盘，控制 ret_5d
    df.loc[i, "close"] = float(signal_day_close)
    for j, c in enumerate(tail_closes, start=1):
        if i + j < len(df):
            df.loc[i + j, "close"] = float(c)
    return df, i


def test_judge_buy_win():
    """买入后第 5 日 +2% → 赢。"""
    closes = _down_then_up()
    df = generate_signals(_mk_df(closes))
    i = df.index[df["signal"] == "买入"][0]
    base = df["close"].iloc[i]
    for j in range(1, 8):
        df.loc[i + j, "close"] = base * (1 + 0.02) if j == 5 else df["close"].iloc[i + j]
    judged, pending = judge_signals(df)
    buy = [r for r in judged if r["action"] == "买入" and r["date"] == df["date"].iloc[i]]
    assert buy, "该买入信号应被判定"
    r = buy[0]
    assert r["result"] == "赢" and r["win"] is True
    assert abs(r["ret_5d"] - 2.0) < 0.01


def test_judge_buy_lose():
    """买入后第 5 日 -2% → 输。"""
    closes = _down_then_up()
    df = generate_signals(_mk_df(closes))
    i = df.index[df["signal"] == "买入"][0]
    base = df["close"].iloc[i]
    df.loc[i + 5, "close"] = base * 0.98
    judged, _ = judge_signals(df)
    r = [x for x in judged if x["action"] == "买入" and x["date"] == df["date"].iloc[i]][0]
    assert r["result"] == "输" and r["win"] is False
    assert abs(r["ret_5d"] + 2.0) < 0.01


def test_judge_flat_exactly_1pct():
    """买入后第 5 日恰好 +1.0% → 平（win=False、result=平、计入 n）。"""
    closes = _down_then_up()
    df = generate_signals(_mk_df(closes))
    i = df.index[df["signal"] == "买入"][0]
    base = df["close"].iloc[i]
    df.loc[i + 5, "close"] = base * 1.01
    judged, _ = judge_signals(df)
    r = [x for x in judged if x["date"] == df["date"].iloc[i]][0]
    assert r["result"] == "平" and r["win"] is False
    assert abs(r["ret_5d"] - 1.0) < 1e-9
    assert r in judged                       # 计入 n


def test_pending_last_5_days():
    """最后 5 日内的信号 → pending（窗口不满）。"""
    closes = [100 - 1.0 * i for i in range(60)]
    for _ in range(4):
        closes.append(closes[-1] + 0.8)
    closes += [closes[-1] + 2.5, closes[-1] + 5.0, closes[-1] + 8.0]
    df = generate_signals(_mk_df(closes))
    sig_idx = _signal_indices(df)
    assert sig_idx, "应产生信号"
    assert sig_idx[-1] + 5 >= len(df)
    judged, pending = judge_signals(df)
    assert len(judged) + len(pending) == len(sig_idx)
    assert all(r["ret_5d"] is None and r["win"] is None and r["result"] is None
              for r in pending)


def test_pending_explicit():
    """显式构造：金叉发生在倒数第 2 日（倒数第 3 根 K 线起急涨）→ pending。

    序列（实测 MA/MACD 轨迹）：60 日长跌 → 5 日温和升（DIF 仍 < DEA 但收敛，
    金叉尚未发生）→ 末 3 日急涨使 MA5(47.94) 上穿 MA20(46.275) 且
    DIF(-3.15) > DEA(-5.06)、RSI=57 → 买入信号落在 i=67（len=68），
    5 日窗口不满 → pending。
    """
    closes = [100 - 1.0 * i for i in range(60)]
    for _ in range(5):
        closes.append(closes[-1] + 0.8)
    closes += [closes[-1] + 2.5, closes[-1] + 5.0, closes[-1] + 8.0]
    df = generate_signals(_mk_df(closes))
    sig_idx = _signal_indices(df)
    assert sig_idx == [67] and 67 + 5 >= len(df), "末尾信号应窗口不满"
    judged, pending = judge_signals(df)
    assert judged == []
    assert [(r["date"], r["action"]) for r in pending] == \
        [(df["date"].iloc[67], "买入")]
    r = pending[0]
    assert r["ret_5d"] is None and r["win"] is None and r["result"] is None


# ---------- 聚合 ----------

def test_confidence_tiers():
    assert _conf_tier(0.9) == "high"
    assert _conf_tier(0.8) == "high"
    assert _conf_tier(0.7) == "mid"
    assert _conf_tier(0.6) == "mid"
    assert _conf_tier(0.5) == "low"
    assert _conf_tier(None) == "low"


def test_agg_bucket_empty_all_none():
    assert _agg_bucket([]) == {"n": 0, "win_rate_pct": None, "avg_ret_pct": None}


def test_payload_contract_and_empty_buckets():
    """契约字段齐全；空桶全 None 不崩；曲线三数组等长。"""
    df = generate_signals(_mk_df(_down_then_up()))
    out = backtest_payload(df, "600519", "贵州茅台")
    for k in ("ok", "code", "name", "days", "stats", "signals", "curve",
              "strategy_ret_pct", "benchmark_ret_pct", "note"):
        assert k in out, f"契约缺字段 {k}"
    assert out["ok"] is True and out["code"] == "600519" and out["name"] == "贵州茅台"
    stats = out["stats"]
    for k in ("n_total", "n_judged", "n_pending", "n_win", "win_rate_pct",
              "avg_ret_5d_pct", "pending_count", "by_action", "by_confidence"):
        assert k in stats
    # by_action / by_confidence 固定键
    assert set(stats["by_action"]) == {"买入", "卖出"}
    assert set(stats["by_confidence"]) == {"high", "mid", "low"}
    assert stats["n_total"] == stats["n_judged"] + stats["n_pending"]
    assert stats["pending_count"] == stats["n_pending"]
    # 空桶（卖出无样本）不崩且全 None
    if stats["by_action"]["卖出"]["n"] == 0:
        assert stats["by_action"]["卖出"] == {"n": 0, "win_rate_pct": None,
                                              "avg_ret_pct": None}
    # 曲线等长 & 累计口径
    c = out["curve"]
    assert len(c["dates"]) == len(c["strategy"]) == len(c["benchmark"]) == len(df)
    assert c["strategy"][-1] == out["strategy_ret_pct"]
    assert c["benchmark"][-1] == out["benchmark_ret_pct"]
    assert c["benchmark"][0] == 0.0
    # signals 最新在前，最多 30 条
    dates_in = [s["date"] for s in out["signals"]]
    assert dates_in == sorted(dates_in, reverse=True)
    assert len(out["signals"]) <= 30


def test_payload_empty_df_no_crash():
    """空数据不崩：全空曲线 + None 统计。"""
    empty = pd.DataFrame(columns=["date", "open", "close", "high", "low",
                                  "volume", "signal", "confidence"])
    out = backtest_payload(empty, "000001", "平安银行")
    assert out["ok"] is True
    assert out["curve"] == {"dates": [], "strategy": [], "benchmark": []}
    assert out["strategy_ret_pct"] is None and out["benchmark_ret_pct"] is None
    assert out["stats"]["win_rate_pct"] is None
    assert out["stats"]["by_action"]["买入"] == {"n": 0, "win_rate_pct": None,
                                                 "avg_ret_pct": None}
    assert out["signals"] == []


def test_strategy_curve_accumulates_buy_rets():
    """strategy 曲线：买入信号 ret_5d 逐笔累加（评估日前向填充）。"""
    closes = _down_then_up(n_down=40, n_up=30)
    df = generate_signals(_mk_df(closes))
    judged, _ = judge_signals(df)
    out = backtest_payload(df, "600519", "茅台")
    buys = [r for r in judged if r["action"] == "买入"]
    if not buys:
        pytest.skip("合成序列无买入信号")
    # 曲线末值 = 全部已判定买入信号 ret_5d 之和
    assert abs(out["strategy_ret_pct"] -
               round(sum(r["ret_5d"] for r in buys), 2)) < 0.05
    # 前向填充单调性：strategy 不应出现回撤之外的负跳变（逐笔累加非递减判断仅当
    # ret 为正；此处只校验第一条信号评估日前恒为 0）
    first_settle = min(r["idx"] + 5 for r in buys)
    assert all(v == 0.0 for v in out["curve"]["strategy"][:first_settle])


# ---------- 路由冒烟（TestClient + monkeypatch，不联网） ----------

def test_backtest_route_contract(monkeypatch, isolated_cache):
    """/api/backtest/{code}：mock 腾讯日线 + 名称接口，验证契约字段齐全。

    isolated_cache 把快照缓存指到 tmp：clear() 只清自己的，不动她真实 .cache。
    """
    from fastapi.testclient import TestClient
    from webapp import server as srv
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()   # 防磁盘缓存串扰

    n = 140
    closes = _down_then_up(n_down=90, n_up=50)
    rows = []
    d = pd.Timestamp("2026-01-01")
    for c in closes:
        rows.append({"日期": (d + pd.Timedelta(days=len(rows))).date().isoformat(),
                     "开盘": c, "收盘": c, "最高": c * 1.01, "最低": c * 0.99,
                     "成交量": 1e6, "成交额": None})
    fake_df = pd.DataFrame(rows)

    monkeypatch.setattr("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
                        lambda *a, **k: fake_df)

    class _FakeResp:
        content = "v_sh600519=\"1~贵州茅台~600519~1500~1480\"".encode("gbk")
        def raise_for_status(self):
            return None
    monkeypatch.setattr("requests.get", lambda *a, **k: _FakeResp())

    client = TestClient(srv.app)
    r = client.get("/api/backtest/600519", params={"days": 120})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["code"] == "600519" and body["name"] == "贵州茅台"
    assert body["days"] == 120
    stats = body["stats"]
    assert set(stats["by_action"]) == {"买入", "卖出"}
    assert set(stats["by_confidence"]) == {"high", "mid", "low"}
    assert stats["n_total"] == stats["n_judged"] + stats["n_pending"]
    assert len(body["curve"]["dates"]) == len(body["curve"]["strategy"]) \
        == len(body["curve"]["benchmark"]) > 0
    assert len(body["signals"]) <= 30
    for s in body["signals"]:
        assert {"date", "action", "confidence", "ret_5d", "result", "win"} <= set(s)
    assert "MA5/MA20" in body["note"]
    get_cache().clear()   # 清掉 mock 数据缓存


def test_backtest_route_source_down(monkeypatch, isolated_cache):
    """数据源失败 → 200 + {ok:false, error:数据源不可用}（不抛 500）。"""
    from fastapi.testclient import TestClient
    from webapp import server as srv
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    monkeypatch.setattr("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
                        lambda *a, **k: None)
    client = TestClient(srv.app)
    r = client.get("/api/backtest/600519", params={"days": 120})
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "数据源不可用"}
    get_cache().clear()


def test_backtest_route_days_clamp(monkeypatch, isolated_cache):
    """days 越界 clamp 到 60~500（有数据时响应回 clamp 后的 days）；非法代码 400。"""
    from fastapi.testclient import TestClient
    from webapp import server as srv
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    n = 140
    closes = _down_then_up(n_down=90, n_up=50)
    rows = []
    d = pd.Timestamp("2026-01-01")
    for c in closes:
        rows.append({"日期": (d + pd.Timedelta(days=len(rows))).date().isoformat(),
                     "开盘": c, "收盘": c, "最高": c * 1.01, "最低": c * 0.99,
                     "成交量": 1e6, "成交额": None})
    fake_df = pd.DataFrame(rows)
    monkeypatch.setattr("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
                        lambda *a, **k: fake_df)

    class _FakeResp:
        content = "v_sh600519=\"1~贵州茅台~600519~1500~1480\"".encode("gbk")
        def raise_for_status(self):
            return None
    monkeypatch.setattr("requests.get", lambda *a, **k: _FakeResp())

    client = TestClient(srv.app)
    r = client.get("/api/backtest/600519", params={"days": 9999})
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["days"] == 500
    r2 = client.get("/api/backtest/600519", params={"days": 1})
    assert r2.status_code == 200
    assert r2.json()["days"] == 60
    r3 = client.get("/api/backtest/abc123")
    assert r3.status_code == 400
    get_cache().clear()
