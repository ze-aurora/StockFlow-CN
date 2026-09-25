# 多空研究员辩论节点（参考原项目 agents/researchers/bull_researcher.py / bear_researcher.py）
"""辩论机制：共享滚动 history + 显式引用对方最新论点（current_response）。"""

from typing import Callable

from langchain_core.language_models.chat_models import BaseChatModel

from stockflow.agents.utils import gather_reports, debate_history_append

COMMON_RULES = (
    "要求：\n"
    "- 必须使用中文；\n"
    "- 直接回应并反驳对方的论点（对话式参与），不能自说自话；\n"
    "- 论点必须引用上方报告中的具体数据/事实支撑；\n"
    "- 每轮只补最有支撑力且有增量价值的 1-3 条论点，新增证据有限时允许只写 1 条；\n"
    "- 相对前面几轮没有新证据时，直接写『本轮暂无新的高质量支撑证据』，不得为凑条数重复展开同一批论据；\n"
    "- 篇幅控制在 300 字以内。"
)


def _make_researcher(llm: BaseChatModel, side: str) -> Callable:
    assert side in ("Bull", "Bear")

    def node(state: dict) -> dict:
        debate = state.get("investment_debate_state") or {}
        reports = gather_reports(state)
        if side == "Bull":
            role = (
                "你是一位看涨分析师，负责为股票 {ticker} 建立强有力的看涨论证。\n"
                "任务：强调增长潜力、竞争优势、积极指标，并反驳看跌论点。"
            ).format(ticker=state.get("company_of_interest", ""))
            opponent = debate.get("current_response", "")
            opponent_label = "看跌分析师上一轮的论点" if opponent else "（对方尚未发言）"
        else:
            role = (
                "你是一位看跌分析师，负责为股票 {ticker} 建立强有力的看跌论证。\n"
                "任务：强调风险、劣势、负面指标，并反驳看涨论点。"
            ).format(ticker=state.get("company_of_interest", ""))
            opponent = debate.get("current_response", "")
            opponent_label = "看涨分析师上一轮的论点" if opponent else "（对方尚未发言）"

        prompt = (
            f"{role}\n\n"
            f"【可参考的分析师报告】\n{reports}\n\n"
            f"【辩论记录（双方历史发言）】\n{debate.get('history', '') or '（尚无发言）'}\n\n"
            f"【{opponent_label}】\n{opponent or '无'}\n\n"
            f"{COMMON_RULES}"
        )
        response = llm.invoke(prompt)
        text = response.content if isinstance(response.content, str) else str(response.content)

        history = debate_history_append(debate.get("history", ""), side, text)
        new_debate = {
            "history": history,
            "current_response": f"{side} Analyst: {text}",
            "count": debate.get("count", 0) + 1,
        }
        return {"investment_debate_state": new_debate}

    node.__name__ = f"{side.lower()}_researcher"
    return node


def create_bull_researcher(llm: BaseChatModel) -> Callable:
    """多头研究员。"""
    return _make_researcher(llm, "Bull")


def create_bear_researcher(llm: BaseChatModel) -> Callable:
    """空头研究员。"""
    return _make_researcher(llm, "Bear")
