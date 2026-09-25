# 裁决与交易节点：研究经理 / 交易员 / 风险经理
"""参考原项目 agents/managers/research_manager.py、agents/trader/trader.py、agents/managers/risk_manager.py。

增强（多智能体提准实践）：
- 风险经理：结构化 JSON 输出（严格 schema + 解析重试）
- 自洽性投票：最终裁决多次采样取多数，降低单次生成偏差
"""

import json
import re
from typing import Callable, List, Optional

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
            "1. 分别列出多头最强的 2-3 条论据与空头最强的 2-3 条论据；\n"
            "2. 写明双方共识；\n"
            "3. 写明分歧根源：是数据解读不同、前提假设不同、时间维度不同，还是利好已被市场定价；\n"
            "4. 作为主持人给出明确裁决：买入、卖出或持有（不允许和稀泥默认持有，必须有理由），"
            "并给出核心依据 3-5 条、关键不确定性 2-4 条、判断失效前提 2-3 条；\n"
            "5. 给交易员一份执行计划，必须包含：投资建议、理由、战略行动、目标价格区间（具体数字）。\n"
            "双方引用的数据口径互相冲突时必须点明冲突，并据此调低置信度。\n"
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
            + PLAIN_STYLE_RULES +
            "必须以一行『最终交易建议: **买入**』（或 **持有** / **卖出**）结尾。使用中文。"
        )
        response = llm.invoke(prompt)
        text = response.content if isinstance(response.content, str) else str(response.content)
        return {"trader_investment_plan": text}

    node.__name__ = "trader"
    return node


DECISION_SCHEMA_HINT = (
    "请在回答正文之后，最后一行输出一个 JSON 对象（必须独占一行，不要用代码块包裹）：\n"
    '{"action": "买入|持有|卖出", "target_price": 数字或null, '
    '"confidence": 0到1的小数, "risk_score": 0到1的小数, "reasoning": "一句话理由"}'
)

# 回测教训（240 样本实测：30 股 × 2026-05~08 8 个时点；警惕小样本结论）
BACKTEST_LESSONS = (
    "【历史回测教训（240 样本实测，务必纳入考量）】\n"
    "- 单一技术信号均不稳定：追涨动量 5 日方向准确率约 49%（薄利），"
    "均值回归（超跌买入）在扩量验证后失效（约 34%）——两者都曾在小样本里'看起来很准'。\n"
    "- 实测稳健的只有一个信号：动量枯竭 —— 偏离 20 日线 +3% 以上且放量（量比>1.1）的股票，"
    "后续 5 日平均跑输约 2-4%。给'卖出'建议时优先检查这个组合。\n"
    "- 市场风格在 4 个月内切换了两次（6 月弱势见底 → 7-8 月趋势修复 → 8 月末冲高回落）。"
    "请先判断当前处于哪种市况，再决定动量与均值回归证据的权重。\n"
    "- 决策时请显式检查：①现价偏离 20 日线百分比与量比；②60 日线上/下方；"
    "③这两个信号是否一致。信号矛盾时降低置信度并倾向'持有'。\n"
    "【硬性纪律（历史错误复盘得出，违反即大概率亏损，必须执行）】\n"
    "- 禁止左侧抄底：股价处于下行趋势（60 日线下方且 20 日线方向向下）时，"
    "'超卖/RSI 低位/跌幅已深'都不构成买入理由。此时买入建议只允许在"
    "出现右侧确认后给出——收盘价放量站上 10 日线且当日量比>1.2；否则只能'持有'或'卖出'。\n"
    "- 禁止追深跌补刀：前 20 日跌幅超过 10% 的股票，'折价'不是买入理由，"
    "下跌动能衰竭需要时间确认，倾向'持有'等待企稳。\n"
    "- 看不清就持有：'持有'从不产生反向错误；出手（买入/卖出）必须有至少两条互相印证的证据。"
)

_VALID_ACTIONS = ("买入", "持有", "卖出")

# 表达与降级纪律：白话、有长度上限；两个解析锚点必须原样保留，缺材料也只降级正文
PLAIN_STYLE_RULES = (
    "表达与降级：\n"
    "- 结论段像跟朋友解释那样写，60-100 字，专业术语后补一句白话；\n"
    "- 正文控制在 500-800 字以内，不要越写越长；\n"
    "- 关键材料缺失或数据超时：整篇降级为『现在关键信息还不够完整』并写明缺什么，不得拼成完整判断；"
    "但定位决策的那一行（『最终交易决策/建议: **买入**』）仍必须给出，材料不足时动作写持有。\n"
)


def parse_decision_json(text: str) -> Optional[dict]:
    """从裁决文本中提取最后一个 JSON 对象并校验字段。失败返回 None。"""
    candidates = re.findall(r"\{[^{}]*\}", text, re.DOTALL)
    for raw in reversed(candidates):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        action = obj.get("action")
        if action not in _VALID_ACTIONS:
            continue
        conf = obj.get("confidence", 0.5)
        risk = obj.get("risk_score", 0.5)
        try:
            conf = min(max(float(conf), 0.0), 1.0)
            risk = min(max(float(risk), 0.0), 1.0)
        except (TypeError, ValueError):
            continue
        price = obj.get("target_price")
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        return {
            "action": action,
            "target_price": price,
            "confidence": conf,
            "risk_score": risk,
            "reasoning": str(obj.get("reasoning", ""))[:300],
        }
    return None


def majority_vote(samples: List[dict]) -> dict:
    """自洽性投票：对多次采样的裁决做多数表决，返回投票结果与一致率。

    action 取众数；数值字段取中位数（抗单次异常）；一致率 = 众数占比。
    平票时按 票数 > confidence > 风险低 顺序选。
    """
    if not samples:
        return {"action": "持有", "target_price": None, "confidence": 0.5,
                "risk_score": 0.5, "reasoning": "（无有效采样）", "agreement": 0.0}
    counts: dict = {}
    for s in samples:
        counts[s["action"]] = counts.get(s["action"], 0) + 1
    # 排序：票数降序 → 组内平均置信度降序 → 平均风险升序
    def group_key(action):
        group = [s for s in samples if s["action"] == action]
        avg_conf = sum(s["confidence"] for s in group) / len(group)
        avg_risk = sum(s["risk_score"] for s in group) / len(group)
        return (-len(group), -avg_conf, avg_risk)
    best = sorted(counts.keys(), key=group_key)[0]
    group = [s for s in samples if s["action"] == best]

    def median(vals):
        vals = sorted(vals)
        n = len(vals)
        return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    prices = [s["target_price"] for s in group if s["target_price"] is not None]
    reasoning = max(group, key=lambda s: s["confidence"])["reasoning"]
    return {
        "action": best,
        "target_price": median(prices) if prices else None,
        "confidence": median([s["confidence"] for s in group]),
        "risk_score": median([s["risk_score"] for s in group]),
        "reasoning": reasoning,
        "agreement": len(group) / len(samples),
    }


def create_risk_manager(llm: BaseChatModel, config: Optional[dict] = None) -> Callable:
    """风险经理（deep LLM）：风险管理委员会主席，最终裁决。

    增强：结构化 JSON 输出（末行 schema 约束 + 解析校验重试）
         + 自洽性投票（N 次采样多数表决）。
    """
    config = config or {}
    voting_enabled = config.get("voting_enabled", True)
    n_samples = max(1, int(config.get("voting_samples", 3)))
    structured = config.get("structured_decision", True)

    # 自洽性投票的采样间扰动（v0.2.4）：同 prompt + 低温采样必然全票一致，
    # agreement 恒 1.0 → 投票机制与所有 agreement 相关过滤全部空转。
    # 给每次采样一个不同的裁决视角，制造真实的独立性。
    _SAMPLE_PERSPECTIVES = (
        "【本次采样视角：中性复核】以局外人视角复核全部证据，不预设方向。",
        "【本次采样视角：风险优先】优先证伪——先假设交易方案是错的，找出最强反证后再裁决。",
        "【本次采样视角：趋势优先】优先验证趋势与动量证据是否成立，注意左侧逆势信号的陷阱。",
    )

    def build_prompt(state: dict, perspective: str = "") -> str:
        debate = state.get("risk_debate_state") or {}
        reports = gather_reports(state)
        # 市况感知（增强）：裁决前先看大盘环境，决定动量/均值回归权重
        # 历史时点重放时用 trade_date 截取市况（防前视偏差）
        regime = ""
        if config.get("regime_aware", True):
            try:
                from stockflow.dataflows.akshare_source import get_market_regime
                as_of = state.get("trade_date")
                if not as_of:  # 回测模式必须带日期，缺失即视为配置错误，宁可不给市况也不给实时
                    import logging
                    logging.getLogger("stockflow").warning("regime 注入缺少 trade_date，跳过市况（防前视）")
                else:
                    regime = get_market_regime(as_of=as_of) + "\n"
                    regime = regime.replace("【A股市场整体环境】",
                                             f"【A股市场整体环境（截至 {as_of} 的市况，非实时）】") + "\n"
            except Exception:
                regime = ""
        prompt = (
            f"你是风险管理委员会主席和风险辩论的主持人，正在对股票 {state.get('company_of_interest', '')} 的交易方案做最终裁决。\n\n"
            f"{regime}"
            f"【交易员的方案】\n{state.get('trader_investment_plan', '')}\n\n"
            f"【风险辩论记录（激进/保守/中性三方）】\n{debate.get('history', '') or '（无辩论记录）'}\n\n"
            f"【分析师报告】\n{reports}\n\n"
            f"{perspective}\n"
            "任务：\n"
            "1. 总结三位风险辩手最有力的观点；\n"
            "2. 先结合上方【A股市场整体环境】判断当前市况（趋势市/震荡市/弱市），"
            "再据此决定动量与均值回归类证据的权重；\n"
            "3. 从交易员的原始方案出发进行调整与完善（而非推翻重来）；\n"
            "4. 给出最终交易决策。\n"
            + PLAIN_STYLE_RULES
            + BACKTEST_LESSONS +
            "输出为中文 Markdown，以一行『最终交易决策: 买入』（或 持有 / 卖出）开头，"
            "并包含：决策理由、目标价位、置信度（0-1）、风险评分（0-1）、风险提示。"
        )
        if structured:
            prompt += "\n\n" + DECISION_SCHEMA_HINT
        return prompt

    def sample_once(state: dict, perspective: str = "") -> Optional[dict]:
        """采样一次：调 LLM → 优先解析 JSON，失败则正则提取。"""
        prompt = build_prompt(state, perspective)
        try:
            response = llm.invoke(prompt)
            text = response.content if isinstance(response.content, str) else str(response.content)
        except Exception as e:
            import logging
            logging.getLogger("stockflow").warning("风险经理采样失败: %s", e)
            return None
        parsed = parse_decision_json(text)
        if parsed is None:
            # 降级：从正文用正则提取；置信度尽量从正文提取，不再拍脑袋 0.5
            m = re.search(r"最终交易决策[:：]?\s*\**\s*(买入|持有|卖出)", text)
            if m:
                conf_m = re.search(r"置信度[:：]?\s*(0?\.[0-9]+|[01](?:\.0+)?)", text)
                parsed = {"action": m.group(1), "target_price": None,
                          "confidence": float(conf_m.group(1)) if conf_m else 0.5,
                          "risk_score": 0.5,
                          "reasoning": text[:200], "degraded": True}
            else:
                return None  # 解析彻底失败：跳过本采样（不进投票列表）
        return parsed, text

    def node(state: dict) -> dict:
        n = n_samples if voting_enabled else 1
        parsed_list, texts = [], []
        for i in range(n):
            perspective = (_SAMPLE_PERSPECTIVES[i % len(_SAMPLE_PERSPECTIVES)]
                            if n > 1 else "")
            result = sample_once(state, perspective)
            if result is None:
                continue
            parsed, text = result
            if parsed.get("degraded") and n > 1:
                # 降级解析的样本不参与投票（拍脑袋/半拍脑袋值污染中位数），仅最后兜底
                continue
            parsed_list.append(parsed)
            texts.append(text)

        if parsed_list:
            voted = majority_vote(parsed_list) if len(parsed_list) > 1 else {
                **parsed_list[0], "agreement": 1.0}
            agreement_note = (f"\n\n（本决策由 {len(parsed_list)} 次独立采样投票产生，"
                               f"一致率 {voted['agreement']:.0%}）" if len(parsed_list) > 1 else "")
            summary = (
                f"最终交易决策: {voted['action']}\n"
                f"决策理由: {voted['reasoning']}\n"
                f"目标价位: {voted['target_price'] if voted['target_price'] is not None else '未给出'}\n"
                f"置信度: {voted['confidence']:.2f}\n"
                f"风险评分: {voted['risk_score']:.2f}"
                + agreement_note
            )
            # 把结构化结果挂在状态上（extract_decision 优先读取）
            return {"final_trade_decision": summary,
                    "final_decision_structured": voted}
        # 全部失败：降级持有
        return {"final_trade_decision": (
            "最终交易决策: 持有\n（风险经理裁决失败，按默认降级为持有，请检查 LLM 配置。）")}

    node.__name__ = "risk_manager"
    return node
