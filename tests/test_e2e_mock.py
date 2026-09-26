# 端到端测试：mock LLM + mock 数据源，验证整条多智能体流水线
"""不消耗 API key、不访问网络。验证：
- 图能从 START 走到 END
- 4 份分析师报告生成
- 多空辩论 count = 2 x 轮数
- 风险辩论 count = 3 x 轮数
- 最终决策文本 + 结构化信号
"""
import time
from unittest.mock import MagicMock

from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from stockflow import TradingGraph
from stockflow.config import build_config


class _FakeChain:
    """prompt | FakeLLM 的替代：先跑 prompt 模板再喂给 LLM。"""

    def __init__(self, prompt, llm):
        self.prompt = prompt
        self.llm = llm

    def invoke(self, input, config=None, **kwargs):
        rendered = self.prompt.invoke(input)
        return self.llm.invoke(rendered)

    def __or__(self, other):
        return _FakeChain(self, other)


class FakeLLM(Runnable):
    """按调用内容返回固定剧本的 LLM 替身。

    实现 langchain Runnable 协议（invoke + __or__），使 `prompt | llm.bind_tools(...)`
    与 `llm.invoke(str)` 两种用法都能工作。

    - 带 tools 参数的调用（分析师 ReAct）：第 1 次返回 tool_calls，第 2 次返回报告文本
    - invoke(str)（辩论/裁决）：按关键词返回对应发言
    """

    def __init__(self, name="fake"):
        self.name = name
        self.calls = []
        self.bound_tools = None
        self.is_bound = False

    # ---- Runnable 协议（分析师 chain: prompt | llm.bind_tools(...)）----
    def __or__(self, other):
        return _FakeChain(self, other)

    def bind_tools(self, tools):
        bound = FakeLLM(self.name)
        bound.bound_tools = tools
        bound.is_bound = True
        return bound

    def invoke(self, input, config=None, **kwargs):
        self.calls.append(input)

        if getattr(self, "is_bound", False):
            return self._analyst_reply()

        if isinstance(input, str):
            return AIMessage(content=self._script_reply(input))
        rendered = self.prompt_invoke_text(input)
        return AIMessage(content=self._script_reply(rendered))

    @staticmethod
    def prompt_invoke_text(input):
        """辩论/裁决节点用 f-string 直接 llm.invoke(prompt_str)，原样返回。"""
        if isinstance(input, str):
            return input
        if hasattr(input, "to_string"):
            return input.to_string()
        return str(input)

    def _analyst_reply(self, input=None):
        self._analyst_stage = getattr(self, "_analyst_stage", 0)
        self._analyst_stage += 1
        # 第奇数次请求工具；偶数次直接出报告（含收尾轮）
        if self._analyst_stage % 2 == 1:
            return self._request_tool()
        return self._final_report()

    def _request_tool(self):
        tool_name = (self.bound_tools[0].name
                     if getattr(self, "bound_tools", None) else "get_stock_market_data")
        args = {"ticker": "600036"}
        if "market_data" in tool_name:
            args["trade_date"] = "2026-09-04"
        msg = AIMessage(content="")
        msg.tool_calls = [{"name": tool_name, "args": args, "id": "call_1"}]
        return msg

    @staticmethod
    def _final_report():
        return AIMessage(content="## 技术面分析报告\n" + "MA 呈多头排列，MACD 金叉。" * 15)

    def _script_reply(self, prompt: str) -> str:
        # 顺序很重要：后出现的角色关键词可能包含先出现角色的字样（如交易员 prompt
        # 引用"投资组合经理的裁决"），所以从流程最末端的角色往前匹配
        if "风险管理委员会主席" in prompt:
            # 模拟增强版风险经理：正文 + 末行 JSON（动作稳定，置信度带小波动）
            conf = 0.74 + (time.time() % 1) * 0.02  # 0.74~0.76
            return (f"最终交易决策: 买入\n决策理由：趋势与基本面共振。\n目标价位: 45.0\n"
                    f"置信度: {conf:.2f}\n风险评分: 0.35\n风险提示：注意大盘系统性风险。\n"
                    f'{{"action": "买入", "target_price": 45.0, "confidence": {conf:.2f}, '
                    f'"risk_score": 0.35, "reasoning": "趋势与基本面共振"}}')
        if "制定交易计划" in prompt:  # 交易员 system prompt 的独有短语
            return ("投资建议：分批建仓。\n目标价位: 45.0\n置信度: 0.75\n风险评分: 0.35\n"
                    "推理：估值合理。\n最终交易建议: **买入**")
        if "投资组合经理和多空辩论的主持人" in prompt:  # 研究经理 system prompt 的独有短语
            return ("最终裁决: 买入\n目标价格区间: 40-46 元。理由：多空辩论中多头论证更充分。")
        if "看涨分析师" in prompt or "看跌分析师" in prompt:
            side = "看涨" if "看涨分析师" in prompt else "看跌"
            return f"作为{side}分析师，我认为该股票基本面{('强劲' if side == '看涨' else '疲软')}，" \
                   f"MA 指标{('多头排列' if side == '看涨' else '空头排列')}，应当" \
                   f"{'积极布局' if side == '看涨' else '回避风险'}。"
        if "激进的交易风险分析师" in prompt:
            return "激进派：当前波动率机会大于风险，应重仓。"
        if "保守的交易风险分析师" in prompt:
            return "保守派：市场不确定性高，建议轻仓并设置止损。"
        if "中立的风险分析师" in prompt:
            return "中立派：建议均衡仓位，动态跟踪。"
        return "收到。"


def _mock_data_flows(monkeypatch):
    """让 5 个数据接口返回固定文本，绕过 AKShare/腾讯网络调用（含市况工具）。"""
    import stockflow.dataflows.akshare_source as src

    monkeypatch.setattr(src, "get_market_data",
                        lambda *a, **k: "股票 600036 行情数据（mock）\nMA5=45.0")
    monkeypatch.setattr(src, "get_fundamentals",
                        lambda *a, **k: "股票 600036 基本面（mock）\nPE_TTM=8.5")
    monkeypatch.setattr(src, "get_news",
                        lambda *a, **k: "股票 600036 新闻（mock）\n1. [中性] 某公告")
    monkeypatch.setattr(src, "get_sentiment",
                        lambda *a, **k: "股票 600036 情绪（mock）\n情绪得分: 0.20")
    monkeypatch.setattr(src, "get_market_regime",
                        lambda *a, **k: "【A股市场整体环境】(mock)\n市况判读: 震荡市")
    # 风险维度体检走真实 akshare（8 个接口 × 重试），e2e 必须一起替掉
    import stockflow.dataflows.risk_factors as rf
    monkeypatch.setattr(
        rf, "collect_risk_factors",
        lambda *a, **k: {"text": "【风险维度体检（mock）】\n### 停牌｜状态：ok"})


def test_e2e_full_pipeline(monkeypatch, tmp_path):
    _mock_data_flows(monkeypatch)

    quick, deep = FakeLLM("quick"), FakeLLM("deep")
    config = build_config()
    config["data_cache_dir"] = str(tmp_path / "cache")
    config["results_dir"] = str(tmp_path / "results")

    ta = TradingGraph(config=config, llm_quick=quick, llm_deep=quick, debug=True)
    state, decision = ta.propagate("600036", "2026-09-04")

    # 4 份报告都已生成
    for key in ("market_report", "fundamentals_report", "news_report", "sentiment_report"):
        assert state.get(key, "").strip(), f"{key} 为空"

    # 多空辩论恰好 2 次发言（1 轮）
    invest = state["investment_debate_state"]
    assert invest["count"] == 2
    assert "Bull Analyst:" in invest["history"]
    assert "Bear Analyst:" in invest["history"]

    # 风险辩论恰好 3 次发言（1 轮）
    risk = state["risk_debate_state"]
    assert risk["count"] == 3
    assert risk["latest_speaker"] == "Neutral"

    # 研究经理 → 交易员 → 风险经理的产物都在
    assert "最终裁决" in state["investment_plan"]
    assert "最终交易建议" in state["trader_investment_plan"]
    assert "最终交易决策" in state["final_trade_decision"]

    # 结构化信号
    assert decision["action"] == "买入"
    assert decision["target_price"] == 45.0
    assert decision["ticker"] == "600036"

    # 结果落盘
    import json
    from pathlib import Path
    dpath = Path(config["results_dir"]) / "600036" / "2026-09-04" / "decision.json"
    assert dpath.exists()
    saved = json.loads(dpath.read_text(encoding="utf-8"))
    assert saved["action"] == "买入"


def test_e2e_subset_analysts(monkeypatch, tmp_path):
    _mock_data_flows(monkeypatch)
    config = build_config(selected_analysts=["market", "news"])
    config["data_cache_dir"] = str(tmp_path / "cache")
    config["results_dir"] = str(tmp_path / "results")
    ta = TradingGraph(config=config, llm_quick=FakeLLM(), llm_deep=FakeLLM())
    state, decision = ta.propagate("300750", "2026-09-04")
    assert state["market_report"].strip()
    assert state["news_report"].strip()
    assert state["fundamentals_report"] == ""  # 未选的分析师不产出
    assert decision["action"] in ("买入", "持有", "卖出")


def test_e2e_deep_rounds(monkeypatch, tmp_path):
    _mock_data_flows(monkeypatch)
    config = build_config(research_depth=4)  # 多空 2 轮 + 风险 2 轮
    config["data_cache_dir"] = str(tmp_path / "cache")
    config["results_dir"] = str(tmp_path / "results")
    ta = TradingGraph(config=config, llm_quick=FakeLLM(), llm_deep=FakeLLM())
    state, _ = ta.propagate("600036", "2026-09-04")
    assert state["investment_debate_state"]["count"] == 4  # 2 x 2
    assert state["risk_debate_state"]["count"] == 6        # 3 x 2
