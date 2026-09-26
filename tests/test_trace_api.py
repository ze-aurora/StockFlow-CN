"""分析链路追踪接口（/api/tasks/{task_id}/trace）离线测试。

核心验收点（工单原话："缺的字段返回 null，造假数据二条打回"）：
- 已存在的字段（步骤名、时刻、原始返回正文、总耗时）如实从落盘报告提取；
- 未持久化的字段（prompt / tokens / 旧报告缺时刻的 duration_ms）必须是 null，
  且绝不能出现 0 或空串冒充；
- 鉴权与 /api/report 同构（token 不符 404、未完成 409）。

报告目录用 monkeypatch 指到 tmp_path（SF_REPORT_DIR），不碰真实 data/reports/。
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp import server as server_mod
from webapp import trace

TOKEN = "tok-trace-test-00000001"
OTHER = "tok-trace-other-00000002"

REPORTS = {
    "market_report": "# 技术面\nRSI 33.14",
    "fundamentals_report": "- PE_TTM：18.99",
    "news_report": "新闻两条",
    "sentiment_report": "正面词 3 负面词 1",
    "investment_plan": "### 多头论据",
    "trader_investment_plan": "最终交易建议: **持有**",
    "final_trade_decision": "最终交易决策: 持有\n置信度: 0.70",
}


def _mk_task(task_id, steps=None, status="done", token=TOKEN):
    task = {
        "token": token, "status": status, "ticker": "600519",
        "trade_date": "2026-09-26",
        "created_at": "2026-09-26T04:10:00",
        "finished_at": "2026-09-26T04:15:36",
        "decision": {"action": "持有", "confidence": 0.7},
        "reports": dict(REPORTS),
        "debate": {"invest": [{"side": "Bull", "round": 1, "text": "多头发言"}],
                   "risk": [{"side": "Safe", "round": 1, "text": "保守方发言"}]},
        "steps": steps if steps is not None else [],
    }
    server_mod._TASKS[task_id] = task
    return task


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SF_REPORT_DIR", str(tmp_path))
    for tok in (TOKEN, OTHER):
        server_mod._SESSIONS[tok] = {"llm": None, "history": [],
                                     "created_at": __import__("datetime").datetime.now()}
    app = FastAPI()
    app.include_router(trace.router)
    client = TestClient(app)
    yield client, tmp_path
    server_mod._TASKS.clear()
    for tok in (TOKEN, OTHER):
        server_mod._SESSIONS.pop(tok, None)


def _steps():
    return [
        {"key": "market_report", "name": "📈 市场分析师", "at": "04:10:05",
         "at_iso": "2026-09-26T04:10:05"},
        {"key": "fundamentals_report", "name": "💰 基本面分析师", "at": "04:11:05",
         "at_iso": "2026-09-26T04:11:05"},
        {"key": "final_trade_decision", "name": "👔 风险经理（最终裁决）", "at": "04:15:00",
         "at_iso": "2026-09-26T04:15:00"},
        {"key": "final_decision_structured", "name": "🗳 自洽性投票", "at": "04:15:20",
         "at_iso": "2026-09-26T04:15:20"},
    ]


# ---------- 1. 真实字段如实提取 ----------

def test_trace_extracts_real_steps_and_durations(env):
    client, _ = env
    _mk_task("t1", steps=_steps())
    body = client.get("/api/tasks/t1/trace", params={"token": TOKEN}).json()

    assert body["task_id"] == "t1" and body["ticker"] == "600519"
    assert body["total_duration_ms"] == (5 * 60 + 36) * 1000   # 04:10:00 → 04:15:36
    names = [s["name"] for s in body["steps"]]
    assert names == ["📈 市场分析师", "💰 基本面分析师", "👔 风险经理（最终裁决）", "🗳 自洽性投票"]
    durs = [s["duration_ms"] for s in body["steps"]]
    assert durs[0] == 60_000                 # 下一环节 - 本环节
    assert durs[1] == 235_000
    assert durs[2] == 20_000
    assert durs[3] == 16_000                 # 末环节 → finished_at
    # 原始返回逐字回传，不截断不加工
    assert body["steps"][0]["raw_output"] == REPORTS["market_report"]
    assert body["steps"][1]["raw_output"] == REPORTS["fundamentals_report"]
    assert body["debate"]["invest"][0]["raw_output"] == "多头发言"
    assert body["debate"]["risk"][0]["side"] == "Safe"


def test_trace_missing_report_body_is_null_not_empty(env):
    client, _ = env
    _mk_task("t2", steps=_steps())
    body = client.get("/api/tasks/t2/trace", params={"token": TOKEN}).json()
    # 投票环节没有报告正文（结构上不存在）→ None，不给空串冒充
    last = body["steps"][-1]
    assert last["key"] == "final_decision_structured"
    assert last["raw_output"] is None


# ---------- 2. 缺字段一律 null，绝不伪造 ----------

def test_trace_never_fabricates_tokens_and_prompts(env):
    client, _ = env
    _mk_task("t3", steps=_steps())
    body = client.get("/api/tasks/t3/trace", params={"token": TOKEN}).json()
    rows = body["steps"] + body["debate"]["invest"] + body["debate"]["risk"]
    for row in rows:
        assert row["tokens"] is None, row
        assert row["prompt"] is None, row
    assert "null" in body["note"]


def test_trace_old_report_without_steps(env):
    """旧报告（本次改动之前落盘，没有 steps 时刻）：步骤与耗时都 null/空，不硬造。"""
    client, tmp_path = env
    task = _mk_task("t4", steps=[])
    path = server_mod._save_report("t4", task)
    assert path is not None
    server_mod._TASKS.clear()               # 只留磁盘，模拟进程重启
    body = client.get("/api/tasks/t4/trace", params={"token": TOKEN}).json()
    assert body["steps"] == []
    assert body["total_duration_ms"] == (5 * 60 + 36) * 1000   # created/finished 在旧文件里也有
    assert body["debate"]["invest"][0]["duration_ms"] is None


def test_trace_negative_duration_returns_null(env):
    client, _ = env
    steps = [{"key": "market_report", "name": "x", "at": "00:00:00",
              "at_iso": "2026-09-26T04:16:00"}]   # 晚于 finished_at（时钟异常）
    _mk_task("t5", steps=steps)
    body = client.get("/api/tasks/t5/trace", params={"token": TOKEN}).json()
    assert body["steps"][0]["duration_ms"] is None
    # 总耗时取任务自身的 created→finished，与单个环节的时钟异常无关
    assert body["total_duration_ms"] == (5 * 60 + 36) * 1000


def test_trace_negative_total_returns_null(env):
    """finished_at 早于 created_at（时钟回拨）→ 总耗时也 null，不报负数。"""
    client, _ = env
    task = _mk_task("t5b")
    task["created_at"] = "2026-09-26T04:20:00"
    body = client.get("/api/tasks/t5b/trace", params={"token": TOKEN}).json()
    assert body["total_duration_ms"] is None


# ---------- 3. 鉴权与错误码（与 /api/report 同构） ----------

def test_trace_token_and_status_errors(env):
    client, _ = env
    _mk_task("t6", steps=_steps())
    assert client.get("/api/tasks/t6/trace", params={"token": OTHER}).status_code == 404
    assert client.get("/api/tasks/nope/trace", params={"token": TOKEN}).status_code == 404
    assert client.get("/api/tasks/t6/trace").status_code == 422
    assert client.get("/api/tasks/t6/trace", params={"token": "bogus"}).status_code == 404
    _mk_task("t7", status="running")
    assert client.get("/api/tasks/t7/trace", params={"token": TOKEN}).status_code == 409


def test_trace_alias_path_equivalent(env):
    client, _ = env
    _mk_task("t8", steps=_steps())
    a = client.get(f"/api/tasks/{TOKEN}/t8/trace").json()
    b = client.get("/api/tasks/t8/trace", params={"token": TOKEN}).json()
    assert a == b


def test_trace_writes_through_saved_steps(env, tmp_path):
    """_run_analysis 新增的 at_iso 必须随报告落盘，否则 trace 永远算不出耗时。"""
    client, _ = env
    task = _mk_task("t9", steps=_steps())
    path = server_mod._save_report("t9", task)
    import json
    from pathlib import Path
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["steps"][0]["at_iso"] == "2026-09-26T04:10:05"
    assert set(payload.keys()) >= {"task_id", "reports", "debate", "steps", "decision"}
    # 白名单：payload 里绝不能出现 llm/api_key
    assert "llm" not in payload and "api_key" not in json.dumps(payload)
