# 风险维度体检接线测试（阶段 5）
"""体检块从取数层一路到报告/辩论/trace/进度：这一堆测试守的是"接线"本身。

工单要求：缺数时显式返回"数据不可得"**并写入报告声明**。所以断言的重点不是
数字对不对（那是 test_risk_factors.py 的活），而是：
1. gather_reports 把块带给研究经理、多空双方和三位风险辩手（一处改动覆盖 6 个节点）；
2. 整体取数抛异常时 propagate 不中断，且报告里留下一条"没查成"的声明；
3. 步骤名注册 → 进度流和 /api/.../trace 能看到这一环；
4. Markdown 导出单列一节，且不在"分析师报告"里重复出现。
全程离线：不碰 akshare，不碰 LLM。
"""
import pytest
from datetime import datetime
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

import webapp.server as server_mod
from stockflow.agents import managers, researchers, risk_mgmt
from stockflow.agents.utils import gather_reports
from stockflow.dataflows import risk_factors as rf
from stockflow.graph.trading_graph import TradingGraph

RISK_BLOCK = ("【风险维度体检（akshare 免费接口，数据日期见各节）】\n"
              "### 股权质押｜状态：unavailable\n"
              "- 数据不可得：接口未返回该期数据\n"
              "（以上标注「数据不可得」的项，分析时不得推测、不得用 0 或上一期旧值代替。）")


class _Capture(Runnable):
    def __init__(self, reply="收到。"):
        self.prompts = []
        self.reply = reply

    def bind_tools(self, tools):
        return self

    def invoke(self, input, config=None, **kwargs):
        self.prompts.append(input if isinstance(input, str) else str(input))
        return AIMessage(content=self.reply)


def _state(**over):
    base = {"company_of_interest": "600036", "trade_date": "2026-09-25",
            "market_report": "技术面：MA 多头排列。", "fundamentals_report": "PE 8.5",
            "news_report": "无重大公告。", "sentiment_report": "情绪得分 0.2",
            "risk_factors_report": RISK_BLOCK,
            "investment_debate_state": {"history": "Bull Analyst: 看多"},
            "risk_debate_state": {"history": "", "current_risky_response": "激进",
                                  "current_safe_response": "保守",
                                  "current_neutral_response": "中立"},
            "trader_investment_plan": "最终交易建议: 持有",
            "investment_plan": "最终裁决: 持有"}
    base.update(over)
    return base


# ---------- 1. gather_reports ----------

def test_gather_reports_carries_risk_block():
    out = gather_reports(_state())
    assert "### 技术面分析报告" in out          # 原 4 节没被挤掉
    assert "【风险维度体检" in out
    assert "数据不可得" in out
    assert "不得用 0 或上一期旧值代替" in out     # 声明原文进了 prompt


def test_gather_reports_without_risk_block_unchanged():
    out = gather_reports(_state(risk_factors_report=""))
    assert "风险维度体检" not in out
    assert out.count("###") == 4


def test_gather_reports_empty_state():
    assert gather_reports({}) == "（分析师报告尚未生成）"


# ---------- 2. 六个下游节点的 prompt 都拿到块 ----------

@pytest.mark.parametrize("maker,key", [
    (researchers.create_bull_researcher, "investment_debate_state"),
    (researchers.create_bear_researcher, "investment_debate_state"),
    (managers.create_research_manager, "investment_debate_state"),
    (risk_mgmt.create_risky_debator, "risk_debate_state"),
    (risk_mgmt.create_safe_debator, "risk_debate_state"),
    (risk_mgmt.create_neutral_debator, "risk_debate_state"),
])
def test_downstream_prompts_include_declaration(maker, key):
    llm = _Capture()
    maker(llm)(_state())
    assert len(llm.prompts) == 1
    assert "数据不可得" in llm.prompts[0]
    assert "【风险维度体检" in llm.prompts[0]


# ---------- 3. propagate 侧的 fail-open ----------

def _graph(tmp_path):
    from stockflow.config import build_config
    cfg = build_config()
    cfg["data_cache_dir"] = str(tmp_path / "cache")
    return TradingGraph(config=cfg, llm_quick=_Capture(), llm_deep=_Capture(),
                        save_results=False)


def test_risk_factors_happy_path_returns_text(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "collect_risk_factors", lambda *a, **k: {"text": RISK_BLOCK})
    assert "风险维度体检" in _graph(tmp_path)._risk_factors("600036", "2026-09-25")


def test_risk_factors_total_failure_declares_not_blanks(tmp_path, monkeypatch):
    """整体炸（接口全挂/依赖缺失）→ 返回声明文本，不返回空串：
    空串在报告里长得跟"没有这一栏"一模一样，那是最坏的静默失败。"""
    def boom(*a, **k):
        raise RuntimeError("akshare 连接超时")
    monkeypatch.setattr(rf, "collect_risk_factors", boom)
    text = _graph(tmp_path)._risk_factors("600036", "2026-09-25")
    assert "数据不可得" in text
    assert "不得推测" in text


def test_progress_keys_put_checkup_first():
    """体检在 analyst 之前完成，进度顺序即执行顺序；步骤名走 STEP_NAMES 一份表。"""
    import inspect
    src = inspect.getsource(TradingGraph.propagate)
    keys = [k for k in ("risk_factors_report", "market_report", "final_trade_decision")
            if k in src]
    assert keys[0] == "risk_factors_report"
    assert server_mod.STEP_NAMES["risk_factors_report"] == "🩺 风险维度体检"


def test_save_results_section_includes_checkup(tmp_path, monkeypatch):
    import inspect
    assert "risk_factors_report" in inspect.getsource(TradingGraph._save_results)


# ---------- 4. 报告落盘 / Markdown 导出 ----------

def test_report_sections_do_not_duplicate_checkup():
    """体检块单列一节，不能再出现在"分析师报告"循环里（否则同一份数据读两遍）。"""
    assert "risk_factors_report" not in [k for k, _ in server_mod._REPORT_SECTIONS]


def test_markdown_renders_checkup_as_own_section():
    task = {"ticker": "600036", "trade_date": "2026-09-25",
            "decision": {"action": "持有", "confidence": 0.6},
            "reports": {"risk_factors_report": RISK_BLOCK,
                        "market_report": "MA 多头排列。"},
            "debate": {}}
    md = server_mod._report_markdown(task, "t1")
    assert "## 风险维度体检" in md
    assert md.index("## 风险维度体检") < md.index("## 分析师报告")
    assert md.count("【风险维度体检") == 1
    assert "- 数据不可得：接口未返回该期数据" in md


def test_markdown_survives_missing_checkup():
    """老报告（接线之前落盘的）没有这一键：不许抛 KeyError，也不许凭空造一节。"""
    md = server_mod._report_markdown(
        {"ticker": "600036", "reports": {"market_report": "x"}, "debate": {}}, "t2")
    assert "## 风险维度体检" not in md
    assert "## 分析师报告" in md


# ---------- 5. 进度流 / trace 能看到这一环 ----------

def test_trace_exposes_checkup_step_and_raw_output(tmp_path, monkeypatch):
    """体检作为首环进 trace：步骤名来自 STEP_NAMES，raw_output 是块原文（逐字，不截断）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from webapp import trace as trace_mod

    token = "tok-wiring-000000000001"
    monkeypatch.setenv("SF_REPORT_DIR", str(tmp_path))
    server_mod._SESSIONS[token] = {"llm": None, "history": [],
                                   "created_at": datetime(2026, 9, 26)}
    server_mod._TASKS["t3"] = {
        "token": token, "status": "done", "ticker": "600036", "trade_date": "2026-09-25",
        "created_at": "2026-09-26T10:00:00", "finished_at": "2026-09-26T10:02:00",
        "decision": {"action": "持有"}, "reports": {"risk_factors_report": RISK_BLOCK},
        "debate": {},
        "steps": [{"key": "risk_factors_report",
                   "name": server_mod.STEP_NAMES["risk_factors_report"],
                   "at": "10:00:00", "at_iso": "2026-09-26T10:00:00"},
                  {"key": "market_report", "name": "📈 市场分析师", "at": "10:00:37",
                   "at_iso": "2026-09-26T10:00:37"}]}
    try:
        app = FastAPI()
        app.include_router(trace_mod.router)
        body = TestClient(app).get(f"/api/tasks/t3/trace?token={token}")
        assert body.status_code == 200
        steps = body.json()["steps"]
        assert steps[0]["name"] == "🩺 风险维度体检"
        assert steps[0]["raw_output"] == RISK_BLOCK
        assert steps[0]["duration_ms"] == 37000     # 体检取数耗时如实落在首环
        assert steps[0]["tokens"] is None and steps[0]["prompt"] is None
    finally:
        server_mod._TASKS.pop("t3", None)
        server_mod._SESSIONS.pop(token, None)
