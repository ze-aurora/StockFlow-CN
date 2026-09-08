# 条件路由（参考原项目 graph/conditional_logic.py）
"""全部路由判断集中在此：分析师 ReAct 循环、多空辩论轮转、风险辩论轮转。"""

REPORT_MIN_LEN = 100

# 每个分析师的最大工具调用次数（达到即强制结束）
ANALYST_MAX_TOOL_CALLS = {
    "market": 3,
    "fundamentals": 2,
    "news": 2,
    "social": 2,
}

ANALYST_REPORT_KEY = {
    "market": "market_report",
    "fundamentals": "fundamentals_report",
    "news": "news_report",
    "social": "sentiment_report",
}
ANALYST_COUNT_KEY = {
    "market": "market_tool_call_count",
    "fundamentals": "fundamentals_tool_call_count",
    "news": "news_tool_call_count",
    "social": "social_tool_call_count",
}


class ConditionalLogic:
    def __init__(self, max_debate_rounds: int = 1, max_risk_discuss_rounds: int = 1):
        self.max_debate_rounds = max(1, int(max_debate_rounds))
        self.max_risk_discuss_rounds = max(1, int(max_risk_discuss_rounds))

    def should_continue_analyst(self, state: dict, analyst: str,
                                tool_node: str, next_node: str) -> str:
        """分析师 ReAct 循环：有 tool_calls 且未达上限 → 回分析师节点；否则 → 下一个节点。

        注意：ToolNode 执行后 messages 末尾是 ToolMessage，需检查最后一条 AIMessage。
        消息隔离（v0.2.4）：只检查本分析师分段内的消息（start 索引之后），
        避免误读到前序分析师的报告/tool_call。
        """
        report = state.get(ANALYST_REPORT_KEY[analyst], "")
        if report and len(report.strip()) > REPORT_MIN_LEN:
            return next_node
        count = state.get(ANALYST_COUNT_KEY[analyst], 0)
        if count >= ANALYST_MAX_TOOL_CALLS[analyst]:
            return next_node
        start = state.get(f"{ANALYST_COUNT_KEY[analyst]}_start") or 0
        segment = state.get("messages", [])[start:]
        last_ai = next((m for m in reversed(segment)
                        if type(m).__name__ == "AIMessage"), None)
        if last_ai is not None and getattr(last_ai, "tool_calls", None):
            return tool_node
        return next_node

    def should_continue_debate(self, state: dict) -> str:
        """多空辩论：发言数达到 2 x 轮数 → Research Manager；否则轮换到对方。"""
        debate = state.get("investment_debate_state") or {}
        if debate.get("count", 0) >= 2 * self.max_debate_rounds:
            return "Research Manager"
        current = debate.get("current_response", "")
        return "Bear Researcher" if current.startswith("Bull") else "Bull Researcher"

    def should_continue_risk(self, state: dict) -> str:
        """风险辩论：发言数达到 3 x 轮数 → Risk Judge；否则 Risky→Safe→Neutral 循环。"""
        debate = state.get("risk_debate_state") or {}
        if debate.get("count", 0) >= 3 * self.max_risk_discuss_rounds:
            return "Risk Judge"
        next_map = {"Risky": "Safe Analyst", "Safe": "Neutral Analyst", "Neutral": "Risky Analyst"}
        return next_map.get(debate.get("latest_speaker", ""), "Risky Analyst")
