# -*- coding: utf-8 -*-
# 大盘看板扩展套件：北证50 第 6 指数卡 + /api/limit-up 涨停池 + dashboard market_breadth
# 离线 mock 测试：全部 mock requests 网络层，不访问外网。
# mock 样例取自 2026-09-11 真实探针响应摘录（D:\Zcode\stockflow-research\probe_bj50_zt.py）。
import json as _json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from webapp.server import app


@pytest.fixture()
def client(isolated_cache):
    return TestClient(app)


def _clear_cache():
    """清的是 isolated_cache 指到 tmp 的快照缓存（client fixture 已注入），
    不是她真实的 .cache——整库 clear 会把当天行情快照一起抹掉。"""
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()


def _resp(json_data=None, text=None, content=None):
    m = MagicMock()
    if json_data is not None:
        m.json.return_value = json_data
    m.text = text or ""
    m.content = content if content is not None else (text or "").encode("utf-8")
    m.raise_for_status.return_value = None
    return m


def _net_down(*a, **k):
    raise ConnectionError("模拟网络断连")


# ---------- /api/dashboard：北证50 第 6 卡 + market_breadth ----------

# 6 指数批量快照（真实响应结构摘录，GBK 解码后 ~ 分隔；bj899050 探针实测 2026-09-11）
_TX_INDEX_BATCH = (
    'v_sh000001="1~上证指数~000001~3934.40~3951.51~0~0~0~0~~0~0~0~0~0~0~0~0~0~0~'
    '0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
    'v_sz399001="1~深证成指~399001~13617.67~13723.32~0~0~0~0~~0~0~0~0~0~0~0~0~0~0~'
    '0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
    'v_sz399006="1~创业板指~399006~3338.42~3354.97~0~0~0~0~~0~0~0~0~0~0~0~0~0~0~'
    '0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
    'v_sh000300="1~沪深300~000300~4548.39~4572.60~0~0~0~0~~0~0~0~0~0~0~0~0~0~0~'
    '0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
    'v_sh000688="1~科创50~000688~1569.22~1580.06~0~0~0~0~~0~0~0~0~0~0~0~0~0~0~'
    '0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
    'v_bj899050="62~北证50~899050~1051.41~1081.81~1076.89~7905993~3952996~3952996~0.00~'
    '0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";\n'
)

# 涨停池真实样例（2026-09-11 push2ex，p×1000 / fbt HHMMSS）
_ZT_POOL = {
    "data": {"pool": [
        {"c": "000978", "m": 0, "n": "桂林旅游", "p": 9690, "zdp": 9.988649,
         "amount": 771858384, "lbc": 4, "fbt": 92500, "lbt": 93803, "zbc": 1,
         "fund": 70007963, "hs": 17.269, "ltsz": 4536097945.47, "tshare": 4536179700.0,
         "hybk": "旅游及景", "zttj": {"days": 4, "ct": 4}},
        {"c": "002790", "m": 0, "n": "瑞尔特", "p": 8460, "zdp": 10.013,
         "amount": 65718092, "lbc": 3, "fbt": 92500, "lbt": 92500, "zbc": 0,
         "fund": 372712947, "hs": 3.1, "ltsz": 5e9, "tshare": 5e9,
         "hybk": "家居用品", "zttj": {"days": 3, "ct": 3}},
        {"c": "600318", "m": 1, "n": "新力金融", "p": 8090, "zdp": 10.068,
         "amount": 920574928, "lbc": 1, "fbt": 92501, "lbt": 143946, "zbc": 6,
         "fund": 44051668, "hs": 5.0, "ltsz": 8e9, "tshare": 8e9,
         "hybk": "多元金融", "zttj": {"days": 1, "ct": 1}},
    ]},
}
_DT_POOL = {"data": {"pool": [{"c": "600000", "n": "某跌停", "p": 1000}]}}


def test_dashboard_six_indices_with_bj50(client):
    """北证50 第 6 卡：bj899050 实测编码，价格/昨收/涨跌幅正常算出。"""
    _clear_cache()
    em_ud = _resp(json_data={"data": {"diff": [{"f104": 2100, "f105": 1800, "f106": 300}]}})
    with patch("requests.get",
               side_effect=[_resp(content=_TX_INDEX_BATCH.encode("gbk")),
                            em_ud, _net_down, _net_down, _net_down,
                            _resp(json_data=_ZT_POOL), _resp(json_data=_DT_POOL)]):
        r = client.get("/api/dashboard")
    assert r.status_code == 200
    body = r.json()
    names = [i["name"] for i in body["indices"]]
    assert names[:5] == ["上证指数", "深证成指", "创业板指", "沪深300", "科创50"]
    assert names[5] == "北证50"                      # 第 6 卡
    bj = body["indices"][5]
    assert bj["code"] == "899050" and bj["price"] == 1051.41
    assert bj["prev_close"] == 1081.81
    assert bj["chg_pct"] == round((1051.41 / 1081.81 - 1) * 100, 2)  # -2.81


def test_dashboard_market_breadth(client):
    """dashboard 新增 market_breadth（向后兼容：只加字段不删字段）。"""
    _clear_cache()
    em_ud = _resp(json_data={"data": {"diff": [{"f104": 2100, "f105": 1800, "f106": 300}]}})
    with patch("requests.get",
               side_effect=[_resp(content=_TX_INDEX_BATCH.encode("gbk")),
                            em_ud, _net_down, _net_down, _net_down,
                            _resp(json_data=_ZT_POOL), _resp(json_data=_DT_POOL)]):
        r = client.get("/api/dashboard")
    body = r.json()
    # 旧字段全在（向后兼容断言）
    for k in ("ok", "indices", "updown", "hot_amount", "hot_gainers", "boards"):
        assert k in body
    # 新字段
    assert body["market_breadth"] == {"limit_up_count": 3, "limit_down_count": 1}
    assert body["updown"] == {"up": 2100, "down": 1800, "flat": 300}


def test_dashboard_breadth_fail_degrades_to_null(client):
    """涨停/跌停池全挂：market_breadth 降级 None，其余 dashboard 字段照常。"""
    _clear_cache()
    em_ud = _resp(json_data={"data": {"diff": [{"f104": 2100, "f105": 1800, "f106": 300}]}})
    with patch("requests.get",
               side_effect=[_resp(content=_TX_INDEX_BATCH.encode("gbk")),
                            em_ud, _net_down, _net_down, _net_down,
                            _net_down, _net_down]):
        r = client.get("/api/dashboard")
    assert r.status_code == 200
    body = r.json()
    assert body["market_breadth"] is None
    assert len(body["indices"]) == 6


def test_dashboard_indices_fail_still_200(client):
    """指数源挂：indices 空但 200 不整页报错（现有降级风格保持）。"""
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/dashboard")
    assert r.status_code == 200
    assert r.json()["indices"] == [] and r.json()["market_breadth"] is None


# ---------- /api/limit-up ----------

def test_limit_up_parse_ok(client):
    """涨停池正常解析：p÷1000、成交额亿、连板降序、封板时间 HH:MM、开板次数。"""
    _clear_cache()
    with patch("requests.get",
               side_effect=[_resp(json_data=_ZT_POOL),   # 涨停池
                            _resp(json_data=_ZT_POOL),   # breadth 涨停计数
                            _resp(json_data=_DT_POOL)]):  # breadth 跌停计数
        r = client.get("/api/limit-up")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    items = body["items"]
    assert len(items) == 3
    # 连板数降序
    assert [it["days_on_board"] for it in items] == [4, 3, 1]
    top = items[0]
    assert top["code"] == "000978" and top["name"] == "桂林旅游"
    assert top["price"] == 9.69                                  # 9690 ÷ 1000
    assert top["chg_pct"] == 9.99
    assert top["amount"] == 7.72                                  # 771858384 元 → 亿
    assert top["seal_amount"] == 0.7                              # 封单 70007963 元 → 亿
    assert top["first_seal_time"] == "09:25"                      # fbt 92500
    assert top["last_seal_time"] == "09:38"                       # lbt 93803
    assert top["open_limit_count"] == 1
    assert top["days_ct"] == "4天4板"
    assert top["industry"] == "旅游及景"
    # 同为 3 板时瑞尔特封单额 3.73 亿排在 4 板之后 —— 仅验证排序键存在
    assert items[1]["seal_amount"] == 3.73
    assert body["market_breadth"] == {"limit_up_count": 3, "limit_down_count": 1}

def test_limit_up_tie_break_by_seal_amount(client):
    """同级连板按封单额降序（梯队感）。"""
    _clear_cache()
    pool = {"data": {"pool": [
        {"c": "A", "n": "小封单", "p": 1000, "zdp": 10.0, "amount": 1e8,
         "lbc": 2, "fbt": 92500, "lbt": 92500, "zbc": 0, "fund": 1e7},
        {"c": "B", "n": "大封单", "p": 2000, "zdp": 10.0, "amount": 2e8,
         "lbc": 2, "fbt": 92501, "lbt": 92501, "zbc": 0, "fund": 5e8},
    ]}}
    with patch("requests.get", side_effect=[_resp(json_data=pool),
                                            _resp(json_data=pool), _net_down]):
        r = client.get("/api/limit-up")
    body = r.json()
    assert [it["code"] for it in body["items"]] == ["B", "A"]
    # 跌停挂了置 None，涨停计数不受影响（独立降级）
    assert body["market_breadth"] == {"limit_up_count": 2, "limit_down_count": None}


def test_limit_up_empty_pool(client):
    """空池（非交易日）：200 + items 空数组，不报错。"""
    _clear_cache()
    empty = {"data": {"pool": []}}
    with patch("requests.get", side_effect=[_resp(json_data=empty),
                                            _resp(json_data=empty),
                                            _resp(json_data=empty)]):
        r = client.get("/api/limit-up")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["items"] == []
    assert body["market_breadth"]["limit_up_count"] == 0


def test_limit_up_upstream_fail_502(client):
    """涨停池上游挂：502（涨停 items 是本端点核心，缺失即失败）。"""
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/limit-up")
    assert r.status_code == 502


def test_limit_up_breadth_partial_fail(client):
    """涨停池 OK 但跌停池挂：items 正常、limit_down_count 缺（note 注明）。"""
    _clear_cache()
    with patch("requests.get",
               side_effect=[_resp(json_data=_ZT_POOL),
                            _resp(json_data=_ZT_POOL),   # breadth zt
                            _net_down]):                  # breadth dt 挂
        r = client.get("/api/limit-up")
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) == 3
    assert body["market_breadth"]["limit_up_count"] == 3
    assert "跌停家数暂缺" in body["note"]
