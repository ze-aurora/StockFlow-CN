# 个股行情接口套件（/api/kline /api/intraday /api/search /api/snapshot /api/moneyflow）
# 离线 mock 测试：全部 mock requests 网络层，不访问外网。
# mock 样例数据取自 D:\Zcode\stockflow-research\DATA_SOURCES.md 记录的真实响应结构摘录。
import json as _json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from webapp.server import app


@pytest.fixture()
def client():
    return TestClient(app)


def _clear_cache():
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


def _down_then(*responses):
    """腾讯源挂一次，后续响应依次返回（备源降级场景）。"""
    return [ConnectionError("模拟网络断连")] + list(responses)


# ---------- /api/kline ----------

def test_kline_tencent_ok(client):
    """腾讯 fqkline 正常解析（qfqday key，前 6 位固定取，尾部扩展位忽略）。"""
    _clear_cache()
    rows = [
        ["2026-09-08", "1310.000", "1309.300", "1315.000", "1300.000", "30000", "3936000000.00"],
        ["2026-09-09", "1305.010", "1290.880", "1309.300", "1286.680", "32226", "4168500462.00"],
        {"mx_price": "元数据dict，应被跳过"},
    ]
    resp = _resp(json_data={"code": 0, "data": {"sh600519": {"qfqday": rows}}})
    with patch("requests.get", return_value=resp):
        r = client.get("/api/kline/sh600519", params={"period": "day", "limit": 120})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["adjusted"] is True and body["source"] == "tencent"
    assert body["period"] == "day"
    assert len(body["items"]) == 2  # dict 行被跳过
    last = body["items"][-1]
    assert last["date"] == "2026-09-09" and last["open"] == 1305.01 and last["close"] == 1290.88
    assert last["high"] == 1309.3 and last["low"] == 1286.68
    assert last["volume"] == 32226.0 and last["amount"] == 4168500462.0


def test_kline_fallback_sina(client):
    """腾讯挂 → 新浪 getKLineData 降级：adjusted:false 标注不复权。"""
    _clear_cache()
    sina_arr = [
        {"day": "2026-09-08", "open": "1310.000", "high": "1315.000",
         "low": "1300.000", "close": "1309.300", "volume": "3000011"},
        {"day": "2026-09-09", "open": "1305.010", "high": "1309.300",
         "low": "1286.680", "close": "1290.880", "volume": "3222611"},
    ]
    resp = _resp(text="var KLSL=(" + _json.dumps(sina_arr) + ");")
    with patch("requests.get", side_effect=_down_then(resp)):
        r = client.get("/api/kline/sz000001")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["source"] == "sina" and body["adjusted"] is False
    assert body["items"][-1]["close"] == 1290.88 and body["items"][-1]["volume"] == 3222611.0
    assert "不复权" in body["note"]


def test_kline_both_fail_502(client):
    """双源全挂 → 顶层 502 兜底 {detail}，异常原文不回显。"""
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/kline/sh600519")
    assert r.status_code == 502
    assert "获取失败" in r.json()["detail"]
    assert "断连" not in r.json()["detail"]


# ---------- /api/intraday ----------

def test_intraday_tencent_ok(client):
    """腾讯 minute/query：HHMM 价格 累计量 累计额 → 均价 = 额/(量*100)。"""
    _clear_cache()
    resp = _resp(json_data={"code": 0, "data": {"sh600519": {"data": {"data": [
        "0930 1305.01 256 33408256.00",
        "0931 1303.50 917 119679032.00",
    ]}}}})
    with patch("requests.get", return_value=resp):
        r = client.get("/api/intraday/sh600519")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["source"] == "tencent"
    first = body["items"][0]
    assert first["time"] == "09:30" and first["price"] == 1305.01
    assert first["volume"] == 256 and first["avg_price"] == round(33408256.0 / (256 * 100), 3)


def test_intraday_fallback_em(client):
    """腾讯挂 → 东财 trends2 降级（自带均价列 f58）。"""
    _clear_cache()
    trends = ["2026-09-09 09:30,1305.01,1305.01,1305.01,1305.01,256,33408256.00,1305.010"]
    resp = _resp(json_data={"data": {"code": "600519", "name": "贵州茅台",
                                     "trendsTotal": 241, "trends": trends}})
    with patch("requests.get", side_effect=_down_then(resp)):
        r = client.get("/api/intraday/sh600519")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["source"] == "eastmoney"
    it = body["items"][0]
    assert it["time"] == "09:30" and it["price"] == 1305.01
    assert it["avg_price"] == 1305.01 and it["volume"] == 256.0


def test_intraday_both_fail_502(client):
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/intraday/sh600519")
    assert r.status_code == 502
    assert "获取失败" in r.json()["detail"]


# ---------- /api/search ----------

def test_search_tencent_ok(client):
    r"""腾讯 smartbox：v_hint 按 ^ 分条、~ split、名称 \u 转义还原。"""
    _clear_cache()
    body_txt = 'v_hint="sh~600519~\\u8d35\\u5dde\\u8305\\u53f0~gzmt~GP-A^sh~601857~\\u4e2d\\u56fd\\u77f3\\u6cb9~zgsy~GP-A^"'
    resp = _resp(text=body_txt)
    with patch("requests.get", return_value=resp):
        r = client.get("/api/search", params={"q": "贵州茅"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["source"] == "tencent"
    assert len(body["items"]) == 2
    assert body["items"][0] == {"code": "sh600519", "name": "贵州茅台",
                                "market": "sh", "type": "GP-A"}
    assert body["items"][1]["code"] == "sh601857" and body["items"][1]["name"] == "中国石油"


def test_search_fallback_sina(client):
    """腾讯挂 → 新浪 suggest3：var info="名称,11,代码,sh代码,..."（GBK 编码，服务端按 GBK 解码）。"""
    _clear_cache()
    raw = 'var info="工商银行,11,601398,sh601398,工商银行,,工商银行,99,1,ESG,,";'
    resp = _resp(content=raw.encode("gbk"))
    with patch("requests.get", side_effect=_down_then(resp)):
        r = client.get("/api/search", params={"q": "工商"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["source"] == "sina"
    assert body["items"][0]["code"] == "sh601398"
    assert body["items"][0]["name"] == "工商银行"
    assert body["items"][0]["market"] == "sh"


def test_search_empty_q_returns_empty(client):
    """q 为空 → 直接 []（不打网络）。"""
    r = client.get("/api/search", params={"q": ""})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "q": "", "items": []}


def test_search_limit_10(client):
    """限前 10 条。"""
    _clear_cache()
    entries = "^".join(f"sz~{30000 + i}~name{i}~pinyin{i}~GP-A" for i in range(15))
    resp = _resp(text=f'v_hint="{entries}"')
    with patch("requests.get", return_value=resp):
        r = client.get("/api/search", params={"q": "x"})
    assert r.status_code == 200
    assert len(r.json()["items"]) == 10


# ---------- /api/snapshot ----------

def _qt_payload():
    """构造 qt.gtimg.cn 88 字段响应（字段位表见 DATA_SOURCES 1.4，GBK 编码）。"""
    f = ["" for _ in range(88)]
    f[1], f[2], f[3], f[4], f[5] = "贵州茅台", "600519", "1290.88", "1309.30", "1305.01"
    f[6], f[7], f[8] = "32226", "14307", "17919"
    # 买一~买五 价格/量交替 [9..18]
    for i in range(5):
        f[9 + i * 2], f[10 + i * 2] = str(1290.86 - i * 0.05), str(i + 1)
    # 卖一~卖五 [19..28]
    for i in range(5):
        f[19 + i * 2], f[20 + i * 2] = str(1290.88 + i * 0.02), str(i + 67)
    f[30] = "20260909161436"
    f[31], f[32], f[33], f[34] = "-18.42", "-1.41", "1309.30", "1286.68"
    f[35] = "1290.88/32226/4168500462"
    f[36], f[37], f[38], f[39] = "32226", "416850", "0.26", "19.82"
    f[43], f[44], f[45], f[46] = "1.73", "16137.05", "16137.05", "6.42"
    f[47], f[48], f[49] = "1440.23", "1178.37", "1.28"
    f[51], f[52], f[53] = "1293.52", "18.12", "19.60"
    f[60], f[61] = " A", "GP-A"
    return "v_sh600519=\"" + "~".join(f) + "\";"


def test_snapshot_ok(client):
    """腾讯 qt 88 字段一发 → 结构化快照（含五档/涨跌停/量比/PE/PB/市值）。"""
    _clear_cache()
    resp = _resp(content=_qt_payload().encode("gbk"))
    with patch("requests.get", return_value=resp):
        r = client.get("/api/snapshot/sh600519")
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True and b["name"] == "贵州茅台" and b["market"] == "A"
    assert b["price"] == 1290.88 and b["prev_close"] == 1309.30 and b["open"] == 1305.01
    assert b["change"] == -18.42 and b["change_pct"] == -1.41
    assert b["high"] == 1309.30 and b["low"] == 1286.68
    assert b["volume"] == 32226.0 and b["amount"] == 416850.0
    assert b["turnover_pct"] == 0.26 and b["volume_ratio"] == 1.28
    assert b["pe_ttm"] == 19.82 and b["pb"] == 6.42
    assert b["total_mv"] == 16137.05 and b["float_mv"] == 16137.05
    assert b["limit_up"] == 1440.23 and b["limit_down"] == 1178.37
    assert b["bid"]["p1"] == 1290.86 and b["bid"]["q1"] == 1.0
    assert b["ask"]["p1"] == 1290.88 and b["ask"]["q1"] == 67.0
    assert b["time"] == "20260909161436"
    # 五档结构完整：p1..p5 + q1..q5
    assert all(f"p{i}" in b["bid"] and f"q{i}" in b["bid"] for i in range(1, 6))
    assert all(f"p{i}" in b["ask"] and f"q{i}" in b["ask"] for i in range(1, 6))


def test_snapshot_bj_prefix(client):
    """北交所代码：bj 前缀规则（4/8 开头 → bj，不是 sh/sz）。"""
    _clear_cache()
    f = ["" for _ in range(88)]
    f[1], f[2], f[3], f[4] = "万达轴承", "920002", "52.02", "51.50"
    f[31], f[32] = "0.52", "1.01"
    f[36], f[37], f[38], f[39] = "1000", "5200", "1.20", "25.00"
    f[47], f[48], f[49] = "60.00", "45.00", "1.50"
    f[60] = " BJ"
    body = "v_bj920002=\"" + "~".join(f) + "\";"
    resp = _resp(content=body.encode("gbk"))
    with patch("requests.get", return_value=resp):
        r = client.get("/api/snapshot/920002")   # 不带前缀也应归一化为 bj
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True and b["code"] == "bj920002" and b["name"] == "万达轴承"
    assert b["price"] == 52.02


def test_snapshot_upstream_fail_502(client):
    """腾讯 qt 挂 → 502 兜底，异常原文不回显。"""
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/snapshot/sh600519")
    assert r.status_code == 502
    assert "获取失败" in r.json()["detail"]
    assert "断连" not in r.json()["detail"]


# ---------- /api/moneyflow ----------

_EM_FFLOW_ROW = ("2026-09-09,-277123472.0,-68489.0,277191968.0,-138407152.0,"
                 "-138716320.0,-6.65,-0.00,6.65,-3.32,-3.33,1290.88,-1.41,0.00,0.00")


def test_moneyflow_ok(client):
    """东财 fflow/daykline：主力/超大单(=主力-大单)/大单/中单/小单 + 占比 + 收盘/涨跌。"""
    _clear_cache()
    resp = _resp(json_data={"data": {"klines": [_EM_FFLOW_ROW]}})
    with patch("requests.get", return_value=resp):
        r = client.get("/api/moneyflow/sh600519")
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True
    it = b["items"][0]
    assert it["date"] == "2026-09-09"
    assert it["main_net"] == -277123472.0        # 主力净流入(元)
    assert it["super_net"] == -277123472.0 - (-138407152.0)  # 超大单 = 主力-大单
    assert it["big_net"] == -138407152.0
    assert it["mid_net"] == 277191968.0 and it["small_net"] == -68489.0
    assert it["main_pct"] == -6.65 and it["close"] == 1290.88 and it["chg_pct"] == -1.41


def test_moneyflow_invalid_code_400(client):
    """非法代码 → 400。"""
    r = client.get("/api/moneyflow/abc")
    assert r.status_code == 400
    assert "不是有效的" in r.json()["detail"]


def test_moneyflow_fail_502(client):
    """东财挂 → 502 兜底（唯一源，无备源）。"""
    _clear_cache()
    with patch("requests.get", side_effect=_net_down):
        r = client.get("/api/moneyflow/sh600519")
    assert r.status_code == 502
    assert "获取失败" in r.json()["detail"]
