# 状态定义（参考 TradingAgents-CN 的 agents/utils/agent_states.py）
"""LangGraph 全局状态与两个辩论子状态。"""

from typing import TypedDict

from langgraph.graph import MessagesState


class InvestDebateState(TypedDict):
    """多空辩论子状态：共享滚动 history + 轮转控制。"""
    history: str            # 双方发言全文（"Bull Analyst: ...\nBear Analyst: ..."）
    current_response: str   # 最新一方发言（路由依据：以 "Bull" 开头则轮到 Bear）
    count: int              # 总发言次数


class RiskDebateState(TypedDict):
    """风险辩论子状态：三辩手轮转。"""
    history: str            # 三方发言全文
    latest_speaker: str     # "Risky" / "Safe" / "Neutral"（路由依据）
    current_risky_response: str
    current_safe_response: str
    current_neutral_response: str
    count: int              # 总发言次数


class AgentState(MessagesState):
    """流水线全局状态。嵌套子状态由节点整体替换（返回新 dict）。"""
    # 输入
    company_of_interest: str
    trade_date: str

    # 第一阶段：4 份分析师报告（Markdown）
    market_report: str
    news_report: str
    fundamentals_report: str
    sentiment_report: str
    # 风险维度体检（确定性取数，不经 LLM）：停牌/ST/质押/解禁/股东户数/审计/龙虎榜/大宗
    risk_factors_report: str
    # 工具调用计数（防 ReAct 死循环）
    market_tool_call_count: int
    news_tool_call_count: int
    fundamentals_tool_call_count: int
    social_tool_call_count: int
    # 各分析师消息分段的起始索引（v0.2.4 消息隔离：分析师只读自己的 ReAct 轮次）
    market_tool_call_count_start: int
    news_tool_call_count_start: int
    fundamentals_tool_call_count_start: int
    social_tool_call_count_start: int

    # 第二阶段：多空辩论 → 研究经理裁决
    investment_debate_state: InvestDebateState
    investment_plan: str        # 研究经理给交易员的计划

    # 第三阶段：交易员计划
    trader_investment_plan: str

    # 第四阶段：风险辩论 → 风险经理最终裁决
    risk_debate_state: RiskDebateState
    final_trade_decision: str
    final_decision_structured: dict    # 风险经理结构化裁决（投票产物，可选）
