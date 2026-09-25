# 选股器 /api/screen 套件：全离线（monkeypatch 抓取层），不访问外网、不调 LLM。
# 契约点：筛选/亿元换算/白名单 422/limit 上限/total-vs-items/缓存 fresh/502 脱敏。
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp import screen, server
from stockflow.dataflows.cache import get_cache

TK = "screentesttoken0001"


def _row(code, name, industry, **kw):
    r = {"code": code, "name": name, "price": None, "pct_chg": 0.0,
         "total_mv": None, "circ_mv": None, "pe": None, "pb": None,
         "turnover_rate": 0.0, "volume_ratio": None, "industry": industry,
         "ts": None}
    r.update(kw)
    return r


# 合成快照：医药生物/化学制药/电子/北交所(行业缺失)/负PE/NaN市值 各类脏数据
def _synthetic_rows():
    return [
        _row("600001", "甲药", "医药生物", price=10.0, pct_chg=2.0, total_mv=120.0,
             circ_mv=100.0, pe=25.0, pb=2.0, turnover_rate=5.0, volume_ratio=1.2),
        _row("600002", "乙药", "医药生物", price=20.0, pct_chg=1.0, total_mv=300.0,
             circ_mv=250.0, pe=40.0, pb=3.0, turnover_rate=9.0, volume_ratio=2.0),
        _row("600003", "丙药", "医药生物", price=5.0, pct_chg=-1.0, total_mv=800.0,
             circ_mv=700.0, pe=15.0, pb=1.0, turnover_rate=1.0, volume_ratio=0.5),
        _row("600004", "亏损药", "医药生物", price=8.0, pct_chg=3.0, total_mv=200.0,
             circ_mv=150.0, pe=-12.0, pb=1.5, turnover_rate=7.0, volume_ratio=1.0),
        _row("600005", "芯片", "电子", price=50.0, pct_chg=4.0, total_mv=200.0,
             circ_mv=180.0, pe=60.0, pb=8.0, turnover_rate=12.0, volume_ratio=3.0),
        _row("600006", "无行业", None, price=9.0, pct_chg=0.5, total_mv=150.0,
             circ_mv=120.0, pe=None, pb=2.2, turnover_rate=3.0, volume_ratio=None),
        _row("600007", "器械", "化学制药", price=15.0, pct_chg=1.5, total_mv=450.0,
             circ_mv=400.0, pe=30.0, pb=4.0, turnover_rate=8.0, volume_ratio=1.8),
    ]


@pytest.fixture()
def client(monkeypatch):
    get_cache().delete(screen._SNAP_KEY)
    get_cache().delete(screen._SW_KEY)
    monkeypatch.setattr(screen, "_fetch_spot_rows",
                        lambda: (_synthetic_rows(), "2026-09-24"))
    monkeypatch.setattr(screen, "_get_sw_map", lambda: {})
    server._get_session(TK, create=True)   # 走真实会话表，鉴权语义与其它路由一致
    api = FastAPI()
    api.include_router(screen.router)
    yield TestClient(api)
    get_cache().delete(screen._SNAP_KEY)
    get_cache().delete(screen._SW_KEY)


def _get(client, **params):
    return client.get("/api/screen", params={"token": TK, **params})


# ---------- 鉴权 ----------

def test_bad_token_404(client):
    r = client.get("/api/screen", params={"token": "nonexistent"})
    assert r.status_code == 404
    assert "会话不存在" in r.json()["detail"]


# ---------- 响应契约 ----------

def test_contract_shape(client):
    r = _get(client)
    assert r.status_code == 200
    b = r.json()
    assert b["asof"] == "2026-09-24" and b["fresh"] is True
    assert datetime.fromisoformat(b["cached_at"])
    assert b["total"] == 7 and len(b["items"]) == 7
    assert set(b["items"][0]) == {"code", "name", "price", "pct_chg", "total_mv",
                                  "circ_mv", "pe", "pb", "turnover_rate",
                                  "volume_ratio", "industry"}


def test_industry_and_mv_and_pe_filters(client):
    """医药生物 + 市值 100–500 亿 + PE 为正：命中 甲药/乙药（丙药超市值，亏损药负PE）。"""
    r = _get(client, industry="医药生物", min_mv="100", max_mv="500", pe_min="0.0001")
    b = r.json()
    assert b["total"] == 2
    assert [x["code"] for x in b["items"]] == ["600001", "600002"]  # pct_chg desc


def test_pe_negative_kept_without_filter(client):
    r = _get(client)
    items = {x["code"]: x for x in r.json()["items"]}
    assert items["600004"]["pe"] == -12.0          # 无 PE 筛选时负 PE 保留
    assert "600006" in items and items["600006"]["pe"] is None   # 空 PE 也保留


def test_industry_substring_matches_em_fallback(client):
    """申万映射失败降级时，东财行业名（化学制药）也能被子串命中。"""
    r = _get(client, industry="化学制药")
    assert [x["code"] for x in r.json()["items"]] == ["600007"]


# ---------- 排序 / limit ----------

def test_sort_turnover_desc_and_asc(client):
    b = _get(client, sort_by="turnover_rate").json()
    assert b["items"][0]["turnover_rate"] == 12.0
    b = _get(client, sort_by="turnover_rate", order="asc").json()
    assert b["items"][0]["turnover_rate"] == 1.0


def test_null_sort_key_goes_last(client):
    b = _get(client, sort_by="volume_ratio", order="desc").json()
    assert b["items"][-1]["code"] == "600006"          # None 排最后
    b = _get(client, sort_by="volume_ratio", order="asc").json()
    assert b["items"][-1]["code"] == "600006"          # asc 时 None 仍最后


def test_total_before_limit(client):
    r = _get(client, industry="医药生物", limit="2")
    b = r.json()
    assert b["total"] == 4 and len(b["items"]) == 2    # total=截断前命中数


@pytest.mark.parametrize("params,frag", [
    ({"sort_by": "market_cap"}, "排序字段不支持"),
    ({"order": "up"}, "排序方向"),
    ({"limit": "-1"}, "返回数量"),
    ({"limit": "301"}, "返回数量"),
    ({"limit": "abc"}, "返回数量"),
    ({"min_mv": "十亿"}, "最小市值"),
    ({"max_mv": "1e", }, "最大市值"),
    ({"pe_min": "xx"}, "最小市盈率"),
    ({"pe_max": "xx"}, "最大市盈率"),
])
def test_422_chinese_detail(client, params, frag):
    r = _get(client, **params)
    assert r.status_code == 422
    d = r.json()["detail"]
    assert isinstance(d, str) and frag in d            # detail 为可直接展示的中文句子


def test_limit_cap_300_ok(client):
    assert _get(client, limit="300").status_code == 200


# ---------- 亿元换算 / 脏值解析（原始 f 码层） ----------

def test_parse_em_row_units():
    row = screen._parse_em_row({"f12": "600036", "f14": "招商银行", "f2": 41.0,
                                "f3": 1.23, "f8": 0.5, "f9": 6.2, "f10": 1.1,
                                "f20": 1034600000000, "f21": 847000000000,
                                "f23": 1.0, "f100": "银行", "f124": 1790235421})
    assert row["total_mv"] == 10346.0 and row["circ_mv"] == 8470.0   # 元 → 亿元
    assert row["industry"] == "银行" and row["ts"] == 1790235421


def test_parse_em_row_dirty_values():
    row = screen._parse_em_row({"f12": "688001", "f14": "停牌股", "f2": "-",
                                "f3": None, "f9": float("nan"), "f20": "-"})
    assert row["price"] is None and row["pe"] is None and row["total_mv"] is None
    assert row["industry"] is None                     # 缺 f100 → None
    assert screen._parse_em_row({"f12": "abc", "f14": "脏代码"}) is None


def test_pe_filter_excludes_null_pe(client):
    r = _get(client, pe_min="0")
    assert "600006" not in {x["code"] for x in r.json()["items"]}


# ---------- 缓存 fresh ----------

def test_cache_hit_fresh_false(client, monkeypatch):
    calls = []
    monkeypatch.setattr(screen, "_fetch_spot_rows",
                        lambda *a: (calls.append(1), _synthetic_rows(), "2026-09-24")[1:])
    b1 = _get(client).json()
    b2 = _get(client).json()
    assert b1["fresh"] is True and b2["fresh"] is False
    assert b1["cached_at"] == b2["cached_at"]          # cached_at 是抓取时刻，不随读变
    assert b2["total"] == b1["total"]


# ---------- 502 数据失败 ----------

def test_data_failure_502_fixed_message(client, monkeypatch):
    def boom():
        raise ConnectionError("HTTPSConnectionPool(url='https://82.push2.eastmoney.com/x') "
                              "sk-abc123456789 重试3次后失败")
    monkeypatch.setattr(screen, "_fetch_spot_rows", boom)
    r = _get(client)
    assert r.status_code == 502
    d = r.json()["detail"]
    assert d == "行情获取失败，请稍后重试"          # 固定文案，一字不差
    assert "eastmoney" not in d and "push2" not in d and "sk-" not in d
    assert "82." not in d


def test_empty_rows_502(client, monkeypatch):
    """抓取层返回空快照：等价数据失败 → 502，且不写缓存。"""
    monkeypatch.setattr(screen, "_fetch_spot_rows", lambda: ([], None))
    r = _get(client)
    assert r.status_code == 502
    assert r.json()["detail"] == "行情获取失败，请稍后重试"
    assert get_cache().get(screen._SNAP_KEY) is None


# ---------- 过期快照：先回旧数据 + 后台刷新（不让她每 5 分钟卡几十秒） ----------

def _seed_snapshot(cached_at):
    get_cache().set(screen._SNAP_KEY, {
        "rows": _synthetic_rows(), "asof": "2026-09-24", "cached_at": cached_at,
    }, expire=screen.SNAPSHOT_KEEP)


def test_stale_serves_old_rows_and_refreshes_in_background(client, monkeypatch):
    import threading as th
    import time as _t
    where = []

    def fake_build():
        where.append(th.current_thread().name)
        return [], "", ""

    monkeypatch.setattr(screen, "_build_snapshot", fake_build)
    old = (datetime.now() - timedelta(seconds=screen.SNAPSHOT_TTL + 60)
           ).isoformat(timespec="seconds")
    _seed_snapshot(old)
    r = _get(client)
    # 旧快照直接回给调用方：请求没被几十秒的全市场拉取卡住
    assert r.status_code == 200 and r.json()["fresh"] is False
    assert r.json()["total"] >= 1
    for _ in range(60):
        if where:
            break
        _t.sleep(0.05)
    # 刷新确实发生了，而且只在后台线程里
    assert where == ["screen-refresh"], where


def test_within_ttl_never_refetches(client, monkeypatch):
    def boom():
        raise AssertionError("TTL 内不该重拉全市场")
    monkeypatch.setattr(screen, "_build_snapshot", boom)
    _seed_snapshot(datetime.now().isoformat(timespec="seconds"))
    r = _get(client)
    assert r.status_code == 200 and r.json()["fresh"] is False
