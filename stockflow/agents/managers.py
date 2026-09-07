# 裁决与交易节点：研究经理 / 交易员 / 风险经理（均无工具，纯文本进出）
"""参考原项目 agents/managers/research_manager.py、agents/trader/trader.py、agents/managers/risk_manager.py。"""

from typing import Callable

from langchain_core.language_models.chat_models import BaseChatModel

from stockflow.agents.utils import gather_reports


def create_research_manager(llm: BaseChatModel) -> Callable:
    """研究经理（deep LLM）：总结多空辩论 → 给出明确建议与给交易员的计划。"""

    def node(state: dict) -> dict:
        debate = state.get("investment_debate_state") or {}
        reports = gather_reports(state)
        prompt = (
            f"你是投资组合经理和多空辩论的主持人，正在评估股票 {state.get('company_of_interest', '')}。\n\n"
            f"【分析师报告】\n{reports}\n\n"
            f"【多空辩论记录】\n{debate.get('history', '') or '（无辩论记录）'}\n\n"
            "任务：\n"
            "1. 总结多头与空头双方最关键的论点；\n"
            "2. 作为主持人给出明确裁决：买入、卖出或持有（不允许和稀泥默认持有，必须有理由）；\n"
            "3. 给交易员一份执行计划，必须包含：投资建议、理由、战略行动、目标价格区间（具体数字）。\n"
            "输出为中文 Markdown，以『最终裁决: 买入/卖出/持有』一行开头。"
        )
        response = llm.invoke(prompt)
        text = response.content if isinstance(response.content, str) else str(response.content)
        return {"investment_plan": text}

    node.__name__ = "research_manager"
    return node


def create_trader(llm: BaseChatModel) -> Callable:
    """交易员（quick LLM）：基于研究经理的计划出可执行交易方案。"""

    def node(state: dict) -> dict:
        prompt = (
            f"你是一位专业的A股交易员，正在为股票 {state.get('company_of_interest', '')} 制定交易计划。\n\n"
            f"【投资组合经理的裁决与计划】\n{state.get('investment_plan', '')}\n\n"
            "任务：基于上述计划输出交易方案，必须包含 5 要素：\n"
            "1. 投资建议；\n"
            "2. 目标价位（具体数字，人民币）；\n"
            "3. 置信度（0 到 1 的小数）；\n"
            "4. 风险评分（0 到 1 的小数，越高越危险）；\n"
            "5. 详细推理过程。\n"
            "必须以一行『最终交易建议: **买入**』（或 **持有** / **卖出**）结尾。使用中文。"
        )
        response = llm.invoke(prompt)
        text = response.content if isinstance(response.content, str) else str(response.content)
        return {"trader_investment_plan": text}

    node.__name__ = "trader"
    return node


def create_risk_manager(llm: BaseChatModel) -> Callable:
    """风险经理（deep LLM）：风险管理委员会主席，最终裁决。失败降级为持有。"""

    def node(state: dict) -> dict:
        debate = state.get("risk_debate_state") or {}
        reports = gather_reports(state)
        prompt = (
            f"你是风险管理委员会主席和风险辩论的主持人，正在对股票 {state.get('company_of_interest', '')} 的交易方案做最终裁决。\n\n"
            f"【交易员的方案】\n{state.get('trader_investment_plan', '')}\n\n"
            f"【风险辩论记录（激进/保守/中性三方）】\n{debate.get('history', '') or '（无辩论记录）'}\n\n"
            f"【分析师报告】\n{reports}\n\n"
            "任务：\n"
            "1. 总结三位风险辩手最有力的观点；\n"
            "2. 从交易员的原始方案出发进行调整与完善（而非推翻重来）；\n"
            "3. 给出最终交易决策。\n"
            "输出为中文 Markdown，以一行『最终交易决策: 买入』（或 持有 / 卖出）开头，"
            "并包含：决策理由、目标价位、置信度（0-1）、风险评分（0-1）、风险提示。"
        )
        try:
            response = llm.invoke(prompt)
            text = response.content if isinstance(response.content, str) else str(response.content)
        except Exception:
            text = ("最终交易决策: 持有\n（风险经理裁决失败，按默认降级为持有，请检查 LLM 配置。）")
        return {"final_trade_decision": text}

    node.__name__ = "risk_manager"
    return node
