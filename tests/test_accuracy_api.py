"""AI 决策准确率统计（/api/paper/{token}/accuracy + track 扩展字段）离线测试。

风格沿用 test_quotes_api.py：TestClient + mock `_fetch_ohlc_tencent`（在
webapp.server 里被 `_judge_history` 以 `from ... import _fetch_ohlc_tencent`
方式局部导入，patch 需打到源模块 akshare_source 上）。全程不访问外网。

覆盖：
- by_action / by_confidence 聚合正确（买/卖/持有、三档信心、跨窗口日期）
- judged 每条 expected / result（赢/输/平，±1% 边界）
- pending_count
- 旧字段不变（向后兼容断言）
- 端点鉴权 404（token 不存在）
- accuracy 的 note 口径文案 + recent 最近 10 条
- cached 60s 缓存（同 token 第二次命中缓存不再打数据源）
"""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch

from webapp.server import app
from webapp import server as server_mod


@pytest.fixture()
def client(isolated_cache):
    return TestClient(app)


def _clear_cache():
    """清的是 isolated_cache 指到 tmp 的快照缓存（client fixture 已注入），
    不是她真实的 .cache——整库 clear 会把当天行情快照一起抹掉。"""
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()


def _mk_history(items):
    """构造 session.history 元素（字段名对齐 _run_analysis 的写点）。"""
    out = []
    for i, (ticker, date, action, conf) in enumerate(items):
        out.append({
            "task_id": f"task-{i}", "ticker": ticker, "trade_date": date,
            "action": action, "confidence": conf, "risk_score": 0.5,
            "agreement": 0.8, "created_at": f"2026-08-{20 + i:02d}T09:30:00",
        })
    return out


def _kline(dates, closes):
    """构造腾讯 K 线 DataFrame（中文列名，与 _fetch_ohlc_tencent 返回一致）。"""
    return pd.DataFrame({
        "日期": dates, "开盘": closes, "收盘": closes,
        "最高": closes, "最低": closes, "成交量": [10000] * len(closes),
    })


@pytest.fixture()
def seeded_client(client):
    """建 session 并直接往内存 _SESSIONS 塞可控 history（不跑分析流水线）。"""
    token = "tok-accuracy-001"
    server_mod._SESSIONS[token] = {
        "llm": None, "history": _mk_history([
            #        ticker    决策日      动作    信心
            ("600519", "2026-07-20", "买入", 0.90),   # high，+6% → 赢
            ("600519", "2026-07-21", "买入", 0.50),   # low，-5% → 输
            ("000001", "2026-07-22", "卖出", 0.85),   # high，-6% → 赢
            ("000001", "2026-07-23", "卖出", 0.65),   # mid，+4% → 输
            ("600036", "2026-07-24", "买入", 0.75),   # mid，+0.5% → 平
            ("600036", "2026-07-27", "卖出", 0.55),   # low，-0.8% → 平
            ("601318", "2026-08-01", "持有", 0.80),   # 持有不计入
            ("600519", "2026-09-08", "买入", 0.70),   # 窗口未满 5 日 → pending
        ]),
        "created_at": "2026-08-01T00:00:00",
        "last_active": "2026-09-10T00:00:00",
    }
    yield client, token
    server_mod._SESSIONS.pop(token, None)


def _mock_ohlc():
    """按 ticker 返回可控 K 线：决策日收盘 100，5 日后定向收在指定水平。"""
    plans = {
        # ticker: {决策日: (决策日收盘, 第5日收盘)}
        "600519": {"2026-07-20": (100.0, 106.0),    # +6%
                   "2026-07-21": (100.0, 95.0),     # -5%
                   "2026-09-08": (100.0, None)},    # 窗口未满（只给 3 根）
        "000001": {"2026-07-22": (100.0, 94.0),     # -6%
                   "2026-07-23": (100.0, 104.0)},   # +4%
        "600036": {"2026-07-24": (100.0, 100.5),    # +0.5%
                   "2026-07-27": (100.0, 99.2)},    # -0.8%
    }

    def fake(symbol, start, end, retries=3):
        ticker = symbol[2:] if symbol[:2] in ("sh", "sz", "bj") else symbol
        plan = plans.get(ticker, {}).get(start)
        if plan is None:
            return None
        base, later = plan
        # 决策日 + 5 根（若 later=None 只回 3 根 → i+5 越界 → pending）
        n = 3 if later is None else 6
        closes = [base] * n
        if later is not None:
            closes[5] = later
        dates = [f"d{j}" for j in range(n)]
        dates[0] = start          # 决策日在第 0 行（dates.index 命中）
        return _kline(dates, closes)

    return fake


# ---------- /api/paper/{token}/track 扩展字段 ----------

def test_track_by_action_by_confidence(seeded_client):
    """by_action / by_confidence 聚合正确 + pending_count + 旧字段向后兼容。"""
    _clear_cache()
    client, token = seeded_client
    with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
               side_effect=_mock_ohlc()):
        r = client.get(f"/api/paper/{token}/track")
    assert r.status_code == 200
    body = r.json()
    st = body["stats"]

    # 旧字段不变（向后兼容：6 个旧键值齐全）
    assert st["n_total"] == 8 and st["n_judged"] == 6
    assert st["n_pending"] == 1 and st["n_win"] == 2
    assert st["win_rate_pct"] == 33.3 and st["avg_ret_5d_pct"] == round(
        (6.0 - 5.0 - 6.0 + 4.0 + 0.5 - 0.8) / 6, 2)

    # 扩展字段
    assert st["pending_count"] == 1
    ba = st["by_action"]
    assert ba["买入"]["n"] == 3 and ba["买入"]["win_rate_pct"] == 33.3
    # 买入：+6 赢 / -5 输 / +0.5 平(win=False) → 1/3
    assert ba["买入"]["avg_ret_pct"] == round((6.0 - 5.0 + 0.5) / 3, 2)
    # 卖出：-6 赢 / +4 输 / -0.8 平(win=False) → 1/3
    assert ba["卖出"]["n"] == 3 and ba["卖出"]["win_rate_pct"] == 33.3
    assert ba["卖出"]["avg_ret_pct"] == round((-6.0 + 4.0 - 0.8) / 3, 2)

    bc = st["by_confidence"]
    # high(≥0.8)：0.90 买入+6赢、0.85 卖出-6赢 → 2/2 = 100
    assert bc["high"]["n"] == 2 and bc["high"]["win_rate_pct"] == 100.0
    assert bc["high"]["avg_ret_pct"] == round((6.0 + (-6.0)) / 2, 2)
    # mid(0.6-0.8)：0.65 卖出+4输、0.75 买入+0.5平 → 0/2
    assert bc["mid"]["n"] == 2 and bc["mid"]["win_rate_pct"] == 0.0
    # low(<0.6)：0.50 买入-5输、0.55 卖出-0.8平 → 0/2
    assert bc["low"]["n"] == 2 and bc["low"]["win_rate_pct"] == 0.0

    # judged：每条含 expected / result
    judged = {j["task_id"]: j for j in body["judged"]}
    assert judged["task-0"]["expected"] == 1.0 and judged["task-0"]["result"] == "赢"
    assert judged["task-1"]["expected"] == 1.0 and judged["task-1"]["result"] == "输"
    assert judged["task-2"]["expected"] == -1.0 and judged["task-2"]["result"] == "赢"
    assert judged["task-3"]["expected"] == -1.0 and judged["task-3"]["result"] == "输"
    assert judged["task-4"]["expected"] == 1.0 and judged["task-4"]["result"] == "平"
    assert judged["task-5"]["expected"] == -1.0 and judged["task-5"]["result"] == "平"
    # 持有与窗口未满的不在 judged
    assert "task-6" not in judged and "task-7" not in judged
    # pending 里的未满窗口条目带 expected 但 result 为 None
    pend = body["pending"][0]
    assert pend["task_id"] == "task-7" and pend["result"] is None


def test_track_result_boundaries(seeded_client):
    """±1% 边界（口径：|ret| ≤ 1% 记平，买入 >+1 才赢、卖出 <-1 才赢）。

    恰 +1.00%（买入）与恰 -1.00%（卖出）→ 平；+1.01%（买入）→ 赢；-1.01%（卖出）→ 赢。
    """
    _clear_cache()
    client, token = seeded_client
    plans = {
        "600519": {"2026-07-20": (100.0, 101.0),     # 买入恰 +1% → 平
                   "2026-07-21": (100.0, 101.01),    # 买入 +1.01% → 赢
                   "2026-09-08": (100.0, None)},
        "000001": {"2026-07-22": (100.0, 99.0),      # 卖出恰 -1% → 平
                   "2026-07-23": (100.0, 98.99)},    # 卖出 -1.01% → 赢
        "600036": {"2026-07-24": (100.0, None), "2026-07-27": (100.0, None)},
    }

    def fake(symbol, start, end, retries=3):
        ticker = symbol[2:] if symbol[:2] in ("sh", "sz", "bj") else symbol
        plan = plans.get(ticker, {}).get(start)
        if plan is None:
            return None
        base, later = plan
        if later is None:   # 窗口未满：只给 3 根（i+5 越界 → pending）
            return _kline([start, "d1", "d2"], [base] * 3)
        return _kline([start] + [f"d{j}" for j in range(1, 6)],
                      [base] * 5 + [later])

    with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
               side_effect=fake):
        r = client.get(f"/api/paper/{token}/track")
    body = r.json()
    judged = {j["task_id"]: j for j in body["judged"]}
    # 恰 ±1.00% → 平（win=False），越过阈值 → 赢
    assert judged["task-0"]["ret_5d"] == 1.0 and judged["task-0"]["result"] == "平"
    assert judged["task-1"]["ret_5d"] == 1.01 and judged["task-1"]["result"] == "赢"
    assert judged["task-2"]["ret_5d"] == -1.0 and judged["task-2"]["result"] == "平"
    assert judged["task-3"]["ret_5d"] == -1.01 and judged["task-3"]["result"] == "赢"
    # 后两条（600036）数据源 None → pending，不在 judged
    assert "task-4" not in judged and "task-5" not in judged


# ---------- /api/paper/{token}/accuracy ----------

def test_accuracy_endpoint_aggregation(seeded_client):
    """accuracy：total/by_action/by_confidence/recent/note 全断言。"""
    _clear_cache()
    client, token = seeded_client
    with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
               side_effect=_mock_ohlc()):
        r = client.get(f"/api/paper/{token}/accuracy")
    assert r.status_code == 200
    body = r.json()

    total = body["total"]
    assert total["n_judged"] == 6 and total["n_win"] == 2
    assert total["win_rate_pct"] == 33.3
    assert total["avg_ret_5d_pct"] == round((6.0 - 5.0 - 6.0 + 4.0 + 0.5 - 0.8) / 6, 2)

    assert body["by_action"]["买入"]["n"] == 3
    assert body["by_action"]["卖出"]["win_rate_pct"] == 33.3
    assert body["by_confidence"]["high"]["win_rate_pct"] == 100.0
    assert body["by_confidence"]["mid"]["n"] == 2
    assert body["by_confidence"]["low"]["n"] == 2

    # recent：最近 10 条（时间倒序，本例 6 条全回）
    rec = body["recent"]
    assert len(rec) == 6
    assert set(rec[0].keys()) == {"created_at", "ticker", "action", "confidence",
                                  "ret_5d", "win", "result"}
    # list(reversed(judged)) → 最后一条（task-5）在前
    assert rec[0]["created_at"] == "2026-08-25T09:30:00"

    # note 口径文案
    note = body["note"]
    assert "5 个交易日" in note
    assert "持有不计入" in note and "回测同口径" in note


def test_accuracy_recent_limit_10(client):
    """judged 超过 10 条时 recent 只回最近 10 条。"""
    _clear_cache()
    token = "tok-accuracy-many"
    server_mod._SESSIONS[token] = {
        "llm": None,
        "history": _mk_history([(f"600519", f"2026-07-{d:02d}", "买入", 0.9)
                               for d in range(1, 16)]),
        "created_at": "2026-08-01T00:00:00", "last_active": "2026-09-10T00:00:00",
    }
    try:
        def fake(symbol, start, end, retries=3):
            return _kline([start] + [f"d{j}" for j in range(1, 6)],
                          [100.0] * 5 + [110.0])
        with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
                   side_effect=fake):
            r = client.get(f"/api/paper/{token}/accuracy")
        assert r.status_code == 200
        assert r.json()["total"]["n_judged"] == 15
        assert len(r.json()["recent"]) == 10
    finally:
        server_mod._SESSIONS.pop(token, None)


def test_accuracy_cached_60s(seeded_client):
    """同 token 60s 内第二次请求命中缓存：不再打数据源（换一个必炸的 mock 验证）。"""
    _clear_cache()
    client, token = seeded_client
    with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
               side_effect=_mock_ohlc()):
        r1 = client.get(f"/api/paper/{token}/accuracy")
    assert r1.status_code == 200 and r1.json()["total"]["n_judged"] == 6

    def boom(*a, **k):
        raise AssertionError("不应再打数据源（应命中 cached）")

    with patch("stockflow.dataflows.akshare_source._fetch_ohlc_tencent",
               side_effect=boom):
        r2 = client.get(f"/api/paper/{token}/accuracy")
    assert r2.status_code == 200 and r2.json() == r1.json()


def test_accuracy_empty_history(client):
    """无任何出手决策 → 各桶 n=0/None，不 500。"""
    _clear_cache()
    token = "tok-accuracy-empty"
    server_mod._SESSIONS[token] = {"llm": None, "history": [],
                                   "created_at": "2026-08-01T00:00:00",
                                   "last_active": "2026-09-10T00:00:00"}
    try:
        r = client.get(f"/api/paper/{token}/accuracy")
        assert r.status_code == 200
        b = r.json()
        assert b["total"] == {"n_judged": 0, "n_win": 0,
                              "win_rate_pct": None, "avg_ret_5d_pct": None}
        assert b["by_action"]["买入"]["n"] == 0
        assert b["by_confidence"]["high"]["win_rate_pct"] is None
        assert b["recent"] == []
        assert "note" in b
    finally:
        server_mod._SESSIONS.pop(token, None)


# ---------- 鉴权 ----------

def test_track_and_accuracy_auth_404(client):
    """token 不存在 → 404（两端点同 _existing_session 语义）。"""
    _clear_cache()
    assert client.get("/api/paper/nonexistent-token/track").status_code == 404
    assert client.get("/api/paper/nonexistent-token/accuracy").status_code == 404
