"""用户偏好接口 + 模拟盘交易费率离线测试。

风格沿用 test_scheduler.py / test_accuracy_api.py：TestClient + monkeypatch，
全程不访问外网、不碰真实 data/prefs.json（pref 路径注入 tmp_path）。

覆盖：
- GET/POST 顶层键值宽松透传（后端不解释内容）、包装体等价、null 删键
- 别名路径 /api/prefs/{token}
- 坏 JSON 文件按空偏好处理且不覆盖写回；体积上限 422；鉴权 404
- resolve_rates：缺省/生效/非法值回落 + sources 来源标注
- calc_fees：买卖双向佣金、最低佣金、印花税仅卖出、过户费双向
- /api/paper/{token}/order 真实扣减：现金变动含费用、avg_cost 含买入费、
  响应回传实际使用的费率；/api/paper 带 fee_policy
"""

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp import prefs
from webapp import server as server_mod

TOKEN = "tok-prefs-test-000001"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    prefs.set_prefs_path(tmp_path / "prefs.json")
    server_mod._SESSIONS[TOKEN] = {
        "llm": None, "history": [], "watchlist": [],
        "created_at": datetime.now(), "last_active": datetime.now(),
    }
    app = FastAPI()
    app.include_router(prefs.router)
    client = TestClient(app)
    yield client, tmp_path
    prefs.set_prefs_path(None)


def _raw(tmp_path):
    return (tmp_path / "prefs.json").read_text(encoding="utf-8")


# ---------- 1. 透传语义 ----------

def test_prefs_empty_and_passthrough(env):
    client, _ = env
    assert client.get("/api/prefs", params={"token": TOKEN}).json() == {"prefs": {}}

    body = {"theme": "dark", "fees": {"commission_rate": 0.0002},
            "watch_columns": ["pe", "pb"], "nested": {"a": {"b": [1, 2]}}}
    r = client.post("/api/prefs", params={"token": TOKEN}, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["prefs"] == body
    # 后端不解释内容：原样读回
    assert client.get("/api/prefs", params={"token": TOKEN}).json()["prefs"] == body


def test_prefs_wrapped_body_equivalent(env):
    client, _ = env
    r = client.post("/api/prefs", params={"token": TOKEN},
                    json={"prefs": {"ui": {"panel": "log"}}})
    assert r.json()["prefs"] == {"ui": {"panel": "log"}}


def test_prefs_top_level_replace_and_null_delete(env):
    client, _ = env
    client.post("/api/prefs", params={"token": TOKEN},
                json={"fees": {"commission_rate": 0.0001}, "theme": "dark"})
    # 顶层键整体替换：只传 fees.commission 不会与旧的 stamp_duty_rate 合并
    r = client.post("/api/prefs", params={"token": TOKEN},
                    json={"fees": {"min_commission": 3}})
    assert r.json()["prefs"]["fees"] == {"min_commission": 3}
    # null 值 = 删除该键
    r = client.post("/api/prefs", params={"token": TOKEN}, json={"theme": None})
    assert "theme" not in r.json()["prefs"]


def test_prefs_alias_path(env):
    client, _ = env
    assert client.post(f"/api/prefs/{TOKEN}", json={"lang": "zh"}).status_code == 200
    got = client.get(f"/api/prefs/{TOKEN}").json()
    assert got == {"prefs": {"lang": "zh"}}


# ---------- 2. 健壮性与鉴权 ----------

def test_prefs_corrupt_file_degrades_to_empty(env):
    client, tmp_path = env
    (tmp_path / "prefs.json").write_text("{not json", encoding="utf-8")
    r = client.get("/api/prefs", params={"token": TOKEN})
    assert r.status_code == 200 and r.json() == {"prefs": {}}


def test_prefs_rejects_non_object_and_oversize(env):
    client, _ = env
    assert client.post("/api/prefs", params={"token": TOKEN},
                       json=[1, 2]).status_code == 422
    big = {"blob": "x" * (prefs.PREFS_MAX_BYTES + 10)}
    r = client.post("/api/prefs", params={"token": TOKEN}, json=big)
    assert r.status_code == 422
    assert "上限" in r.json()["detail"]


def test_prefs_requires_valid_token(env):
    client, _ = env
    assert client.get("/api/prefs", params={"token": "nope"}).status_code == 404
    assert client.get("/api/prefs").status_code == 422


# ---------- 3. 费率纯函数 ----------

def test_resolve_rates_defaults_and_sources():
    r = prefs.resolve_rates({})
    assert r["commission_rate"] == prefs.DEFAULT_FEES["commission_rate"]
    assert set(r["sources"].values()) == {"default"}

    r = prefs.resolve_rates({"fees": {"commission_rate": "0.0001", "min_commission": 1,
                                      "stamp_duty_rate": 0.001}})
    assert r["commission_rate"] == 0.0001 and r["sources"]["commission_rate"] == "prefs"
    assert r["min_commission"] == 1.0
    # 未提供的字段仍走默认
    assert r["transfer_fee_rate"] == prefs.DEFAULT_FEES["transfer_fee_rate"]
    assert r["sources"]["transfer_fee_rate"] == "default"


def test_resolve_rates_rejects_absurd_values():
    """负数/超 5%/离谱最低佣金 → 忽略并回落默认，绝不把模拟盘算成负盈亏。"""
    r = prefs.resolve_rates({"fees": {"commission_rate": -0.1, "stamp_duty_rate": 0.9,
                                      "min_commission": 999999,
                                      "transfer_fee_rate": "abc"}})
    for f in prefs.DEFAULT_FEES:
        assert r[f] == prefs.DEFAULT_FEES[f]
        assert r["sources"][f] == "default"


def test_calc_fees_buy_sell_asymmetry():
    rates = prefs.resolve_rates({"fees": {"commission_rate": 0.00025,
                                          "min_commission": 5.0}})
    buy = prefs.calc_fees("buy", 100000.0, rates)
    assert buy["commission"] == 25.0
    assert buy["stamp_duty"] == 0.0                     # 买入不收印花税
    assert buy["transfer_fee"] == 1.0
    assert buy["total"] == 26.0

    sell = prefs.calc_fees("sell", 100000.0, rates)
    assert sell["stamp_duty"] == 50.0                   # 卖出单边印花税
    assert sell["total"] == 76.0

    tiny = prefs.calc_fees("buy", 1000.0, rates)        # 2.5 元 < 最低 5 元
    assert tiny["commission"] == 5.0


def test_calc_fees_zero_gross_no_commission():
    rates = prefs.resolve_rates({})
    assert prefs.calc_fees("buy", 0.0, rates)["total"] == 0.0


# ---------- 4. 模拟盘真实扣减 ----------

@pytest.fixture()
def paper(tmp_path, monkeypatch):
    prefs.set_prefs_path(tmp_path / "prefs.json")
    server_mod._SESSIONS[TOKEN] = {
        "llm": None, "history": [], "watchlist": [],
        "created_at": datetime.now(), "last_active": datetime.now(),
    }
    client = TestClient(server_mod.app)
    monkeypatch.setattr(server_mod, "_realtime_price", lambda t: 100.0)
    monkeypatch.setattr(server_mod, "_ticker_name", lambda t: "测试股")
    # 不落 Mongo：写穿是 no-op（storage 不可用时本就 fail-safe）
    monkeypatch.setattr(server_mod, "_persist", lambda token, s: None)
    yield client
    prefs.set_prefs_path(None)


def _post_order(client, **over):
    body = {"ticker": "600519", "side": "buy", "qty": 100}
    body.update(over)
    r = client.post(f"/api/paper/{TOKEN}/order", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_paper_buy_deducts_fees_and_records_rates(paper):
    out = _post_order(paper)
    # 100 股 × 100 元 = 10000 元，佣金 max(2.5, 5)=5 + 过户费 0.1 = 5.1
    assert out["gross"] == 10000.0
    assert out["fee_total"] == 5.1
    assert out["net_cash_change"] == -10005.1
    assert out["cash_after"] == pytest.approx(1000000.0 - 10005.1, 0.01)
    assert out["rates_used"]["commission_rate"] == 0.00025
    assert out["rates_source"]["commission_rate"] == "default"
    acct = paper.get(f"/api/paper/{TOKEN}").json()
    # 成本含费：avg_cost = 10005.1/100
    assert acct["positions"][0]["avg_cost"] == pytest.approx(100.051, 0.001)
    assert acct["fee_policy"]["min_commission"] == 5.0
    assert acct["orders"][0]["fees"]["commission"] == 5.0


def test_paper_sell_deducts_stamp_duty(paper):
    _post_order(paper)
    # 同日买入受 T+1 限制
    blocked = paper.post(f"/api/paper/{TOKEN}/order",
                         json={"ticker": "600519", "side": "sell", "qty": 100})
    assert blocked.status_code == 400 and "T+1" in blocked.json()["detail"]
    # 放开日期后再卖
    acc = server_mod._SESSIONS[TOKEN]["account"]
    acc["positions"]["600519"]["bought_at"] = "2000-01-01"
    out = _post_order(paper, side="sell")
    # 印花税 10000×0.0005=5 + 佣金 5 + 过户 0.1 = 10.1
    assert out["fee_total"] == 10.1
    assert out["net_cash_change"] == 9989.9


def test_paper_uses_prefs_fees_when_set(paper):
    # 偏好写入走 HTTP 的用例在上面（env 夹具挂了 prefs router）；这里只验模拟盘
    # 是否真的读到偏好：直接调 merge_prefs，避免在 server.app 上重复挂 router。
    prefs.merge_prefs({"fees": {"commission_rate": 0.0003, "min_commission": 10}})
    out = _post_order(paper)
    # 佣金 10000×0.0003=3 → 提到最低 10；过户费仍默认 0.1
    assert out["fees"]["commission"] == 10.0
    assert out["fee_total"] == 10.1
    assert out["rates_used"]["commission_rate"] == 0.0003
    assert out["rates_source"]["commission_rate"] == "prefs"
    assert out["rates_source"]["transfer_fee_rate"] == "default"
    assert prefs.get_prefs()["fees"]["min_commission"] == 10
