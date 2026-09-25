# 分析师节点工厂（参考原项目 agents/analysts/*：闭包工厂 + ReAct 工具小循环）
"""4 个分析师：market / fundamentals / news / social。

模式：ChatPromptTemplate | llm.bind_tools(tools)。
节点返回 {"messages": [ai_msg], "<x>_report": report, "<x>_tool_call_count": count}。
报告由条件边判断（>100 字或无 tool_calls 或计数达上限 → 结束）。
这里节点内不解析报告文本，报告从 AIMessage.content 提取。
"""

from typing import Callable

from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.language_models.chat_models import BaseChatModel

from stockflow.dataflows.toolkit import Toolkit

REPORT_MIN_LEN = 100

# 四个分析师共用的数据纪律（反幻觉：不自行算数、写明实际数据日期、异常字段不入结论）
COMMON_DATA_RULES = (
    "通用纪律：\n"
    "- 工具已经给出的派生列（如现价偏离MA20%、量比）以工具为准，不要自行计算精确数值；\n"
    "- 工具给出的数据截止日期与分析日期不一致时，正文必须写明实际数据日期；\n"
    "- 被工具标记为缺失或口径异常的字段，只能写进数据说明，不得进入结论与风险线索。"
)


def _extract_report(messages: list, min_len: int = REPORT_MIN_LEN) -> str:
    """从消息列表里找最近一条有实质文本内容的 AIMessage 作为报告。"""
    for msg in reversed(messages):
        content = getattr(msg, "content", "")
        if not content:
            continue
        text = content if isinstance(content, str) else str(content)
        if len(text.strip()) >= min_len:
            return text.strip()
    return ""


def _make_analyst(llm: BaseChatModel,
                  role_desc: str,
                  system_extra: str,
                  tool,
                  report_key: str,
                  count_key: str,
                  max_tool_calls: int = 3) -> Callable:
    """通用分析师节点工厂。

    消息隔离（v0.2.4）：每个分析师只看到初始 HumanMessage + 自己的 ReAct 轮次
    （自己的 AIMessage tool_call 与配对的 ToolMessage 完整保留）。
    旧实现把全流水线共享 messages（含前序分析师的定稿报告）喂给后续分析师，
    导致 news/情绪/基本面报告 100% 复制技术面报告（64/64 样本 md5 相同）。

    实现说明：隔离用"位置法"——state 里记录本分析师段在 messages 中的起始索引
    （<count_key>_start）。ToolNode 追加的 ToolMessage 紧跟在本分析师的 tool_call
    AIMessage 之后，属于同一分段，天然被包含；前序分析师的报告位于 start 之前，被排除。
    """
    prompt = ChatPromptTemplate.from_messages([
        ("system", role_desc + "\n" + system_extra + "\n" + COMMON_DATA_RULES),
        MessagesPlaceholder("messages"),
    ])
    chain = prompt | llm.bind_tools([tool])
    start_key = f"{count_key}_start"

    def node(state: dict) -> dict:
        all_messages = list(state.get("messages", []))
        start = state.get(start_key)  # None = 本分析师尚未开过口
        if start is None or start >= len(all_messages):
            start = len(all_messages)  # 首次进入：从当前末尾开始自己的分段
        # 自己的完整 ReAct 上下文 = 初始指令 + 分段内全部消息（AIMessage+ToolMessage 成对）
        messages = all_messages[:1] + all_messages[start:]
        count = state.get(count_key, 0)
        result = chain.invoke({"messages": messages})
        new_messages = all_messages + [result]
        report = _extract_report([result] if not getattr(result, "tool_calls", None) else [])
        update = {"messages": new_messages, count_key: count + 1, start_key: start}
        # 无工具调用 → 报告定稿；有工具调用 → 等下一轮回来看数据再写报告
        if not getattr(result, "tool_calls", None):
            # 数据源如实报告"无数据"的短文本是合法降级（如历史时点无新闻），
            # 不是失败——只要 LLM 确实基于工具结果作答就放行。
            update[report_key] = report if len(report.strip()) >= 30 else "（分析失败：报告过短）"
        elif count + 1 >= max_tool_calls:
            # 达到调用上限：强制把最后内容当报告（防死循环）
            update[report_key] = report or "（数据不足，无法生成完整报告）"
        return update

    node.__name__ = f"analyst_{report_key}"
    return node


def create_market_analyst(llm: BaseChatModel, toolkit=Toolkit):
    """技术面分析师：行情 + 技术指标。"""
    return _make_analyst(
        llm,
        role_desc="你是一位专业的A股技术分析师。你的任务是基于工具返回的行情数据与技术指标（MA/MACD/RSI/BOLL/KDJ），对指定股票进行技术面分析。",
        system_extra=(
            "分析流程：\n"
            "1. 首先调用 get_stock_market_data 工具获取数据（如果没有工具结果就必须先调用）；\n"
            "2. 拿到数据后立即生成报告，不要重复调用工具；\n"
            "3. 报告为中文 Markdown，必须包含章节：价格趋势、技术指标分析、"
            "【关键】现价相对20日均线偏离百分比 + 近5日均量/近20日均量量比（并列展示，"
            "用于识别动量枯竭：偏离>+3% 且量比>1.1 时必须警示）、"
            "60日线方位（趋势判断）、支撑与压力位、技术面结论。\n"
            "注意：单一技术信号在近期均不稳定，结论请综合多指标并明确指出互相矛盾之处。\n"
            "数值纪律：\n"
            "- 工具已算好现价偏离MA20% 与量比，直接引用，正文与表格里的数值必须与工具完全一致；\n"
            "- 写任何大小/高低关系前先按工具真实数值逐项核对，不得写出与真实数值相反的比较式；"
            "拿不准就只逐项列关系，不要做链式排序。\n"
            "货币单位为人民币。不要自创标题格式。"
        ),
        tool=toolkit.get_stock_market_data,
        report_key="market_report",
        count_key="market_tool_call_count",
        max_tool_calls=3,
    )


def create_fundamentals_analyst(llm: BaseChatModel, toolkit=Toolkit):
    """基本面分析师：财务 + 估值。"""
    return _make_analyst(
        llm,
        role_desc="你是一位专业的A股基本面分析师。你的任务是基于工具返回的财务摘要与估值指标，评估公司基本面。",
        system_extra=(
            "分析流程：\n"
            "1. 首先调用 get_stock_fundamentals 工具获取数据（没有工具结果就必须先调用）；\n"
            "2. 拿到数据后立即生成报告，不要重复调用工具；\n"
            "3. 报告为中文 Markdown，包含章节：财务指标分析、估值水平、成长性、基本面结论。\n"
            "数据纪律：\n"
            "- 工具结果里没有的字段，必须写明『工具结果未提供/该维度仍待验证』，不得用经验值或行业惯例补齐；\n"
            "- 引用估值必须带上工具给出的估值快照日期；快照日期早于分析日期时以工具日期为准；\n"
            "- A股季度财报默认累计口径：不得当作单季数据，不得据此下逐季改善结论，也不得把各季相加。\n"
            "货币单位为人民币。不要自创标题格式。"
        ),
        tool=toolkit.get_stock_fundamentals,
        report_key="fundamentals_report",
        count_key="fundamentals_tool_call_count",
        max_tool_calls=2,
    )


def create_news_analyst(llm: BaseChatModel, toolkit=Toolkit):
    """新闻分析师：个股新闻影响。"""
    return _make_analyst(
        llm,
        role_desc="你是一位专业的A股新闻分析师。你的任务是基于工具返回的个股新闻，评估近期消息面的影响。",
        system_extra=(
            "分析流程：\n"
            "1. 首先调用 get_stock_news 工具获取新闻（没有工具结果就必须先调用）；\n"
            "2. 拿到数据后立即生成报告，不要重复调用工具；\n"
            "3. 报告为中文 Markdown，包含章节：重要新闻解读、利好与利空因素、消息面结论。\n"
            "数据纪律：\n"
            "- 同一事件被转载、转述或跟进报道的，合并成一条核心事件再解读，不得按条数累加成多个利好/利空；\n"
            "- 只有标题、时间、来源时，不得补造金额、比例或监管结论；材料不足就写材料不足；\n"
            "- 方向互相冲突的，必须写明冲突点以及为什么不能下更强的结论。\n"
            "货币单位为人民币。不要自创标题格式。"
        ),
        tool=toolkit.get_stock_news,
        report_key="news_report",
        count_key="news_tool_call_count",
        max_tool_calls=2,
    )


def create_social_analyst(llm: BaseChatModel, toolkit=Toolkit):
    """市场情绪分析师（简版：基于新闻关键词情绪统计）。"""
    return _make_analyst(
        llm,
        role_desc="你是一位专业的A股市场情绪分析师。你的任务是基于工具返回的市场情绪摘要，评估当前市场对该股票的情绪倾向。",
        system_extra=(
            "分析流程：\n"
            "1. 首先调用 get_stock_sentiment 工具获取情绪数据（没有工具结果就必须先调用）；\n"
            "2. 拿到数据后立即生成报告，不要重复调用工具；\n"
            "3. 报告为中文 Markdown，包含章节：情绪指标解读、情绪趋势判断、情绪面结论。\n"
            "数据纪律：\n"
            "- 若工具说明情绪结果来自新闻关键词回退摘要，本节开头必须写明，后文不得出现KOL、散户、机构、社区分层表述；\n"
            "- 只有快照或近 7 天数据时，禁止写持续升温、连续多日改善、情绪已经反转这类趋势判断；\n"
            "- 正负信号并存时必须写明冲突点与结论强度限制，至少点明一项限制因素。\n"
            "货币单位为人民币。不要自创标题格式。"
        ),
        tool=toolkit.get_stock_sentiment,
        report_key="sentiment_report",
        count_key="social_tool_call_count",
        max_tool_calls=2,
    )


ANALYST_FACTORIES = {
    "market": create_market_analyst,
    "fundamentals": create_fundamentals_analyst,
    "news": create_news_analyst,
    "social": create_social_analyst,
}

ANALYST_LABELS = {
    "market": "Market Analyst",
    "fundamentals": "Fundamentals Analyst",
    "news": "News Analyst",
    "social": "Social Analyst",
}
