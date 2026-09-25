# 风险辩手节点（参考原项目 agents/risk_mgmt/：激进/保守/中性三方轮转辩论）
"""共同输入：交易员方案 + 4 报告 + 辩论 history + 另外两方的最新论点。"""

from typing import Callable

from langchain_core.language_models.chat_models import BaseChatModel

from stockflow.agents.utils import gather_reports, debate_history_append

RISK_COMMON_RULES = (
    "要求：\n"
    "- 必须使用中文，对话式参与，直接回应并反驳另外两位辩手的观点；\n"
    "- 论点必须引用交易方案或报告中的具体事实；\n"
    "- 每轮只补有增量价值的 1-3 条论点，无新增时直接写『本轮暂无新的高质量支撑证据』，不得重复已有论据；\n"
    "- 只找到弱证据的新角度，必须写成待验证，不得借它放大结论强度；\n"
    "- 篇幅控制在 250 字以内。"
)


def _make_risk_debator(llm: BaseChatModel, side: str, role_desc: str, others: tuple) -> Callable:
    """side: 'Risky'|'Safe'|'Neutral'; others: 另外两方的 (state_key, 中文名)。"""
    response_key = {"Risky": "current_risky_response",
                    "Safe": "current_safe_response",
                    "Neutral": "current_neutral_response"}[side]

    def node(state: dict) -> dict:
        debate = state.get("risk_debate_state") or {}
        reports = gather_reports(state)
        other_views = []
        for key, label in others:
            view = debate.get(key, "")
            if view:
                other_views.append(f"【{label}的最新观点】\n{view}")
        others_text = "\n\n".join(other_views) if other_views else "（另外两位辩手尚未发言）"

        prompt = (
            f"{role_desc}\n\n"
            f"【待评估的交易方案】\n{state.get('trader_investment_plan', '')}\n\n"
            f"【分析师报告】\n{reports}\n\n"
            f"【辩论记录】\n{debate.get('history', '') or '（尚无发言）'}\n\n"
            f"{others_text}\n\n{RISK_COMMON_RULES}"
        )
        response = llm.invoke(prompt)
        text = response.content if isinstance(response.content, str) else str(response.content)

        history = debate_history_append(debate.get("history", ""), side, text)
        new_debate = {
            "history": history,
            "latest_speaker": side,
            response_key: text,
            # 保留另外两方的 response 字段
            "current_risky_response": debate.get("current_risky_response", ""),
            "current_safe_response": debate.get("current_safe_response", ""),
            "current_neutral_response": debate.get("current_neutral_response", ""),
            "count": debate.get("count", 0) + 1,
        }
        new_debate[response_key] = text
        return {"risk_debate_state": new_debate}

    node.__name__ = f"risk_{side.lower()}_debator"
    return node


def create_risky_debator(llm: BaseChatModel) -> Callable:
    """激进辩手：倡导高回报、愿意承担高风险。"""
    return _make_risk_debator(
        llm, "Risky",
        "你是一位激进的交易风险分析师，主张追逐高回报，认为适度承担高风险是获取超额收益的必要代价。",
        others=(("current_safe_response", "保守派"), ("current_neutral_response", "中立派")),
    )


def create_safe_debator(llm: BaseChatModel) -> Callable:
    """保守辩手：资产安全第一，厌恶波动。"""
    return _make_risk_debator(
        llm, "Safe",
        "你是一位保守的交易风险分析师，主张保护资产、控制回撤，对任何高风险操作保持警惕。",
        others=(("current_risky_response", "激进派"), ("current_neutral_response", "中立派")),
    )


def create_neutral_debator(llm: BaseChatModel) -> Callable:
    """中性辩手：平衡收益与风险。"""
    return _make_risk_debator(
        llm, "Neutral",
        "你是一位中立的风险分析师，主张在收益与风险之间取得平衡，依据数据给出均衡建议。",
        others=(("current_risky_response", "激进派"), ("current_safe_response", "保守派")),
    )
