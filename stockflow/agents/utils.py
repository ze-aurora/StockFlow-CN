# 智能体通用工具（参考原项目 agents/utils/agent_utils.py）
"""辩论 history 管理、报告读取辅助。"""


def debate_history_append(history: str, speaker: str, response: str) -> str:
    """把一方发言追加到共享辩论 history。"""
    return f"{history}\n{speaker} Analyst: {response}".strip()


def gather_reports(state: dict) -> str:
    """拼接 4 份分析师报告为一段文本（供辩论/裁决节点注入 prompt）。"""
    sections = []
    mapping = [
        ("技术面分析报告", "market_report"),
        ("基本面分析报告", "fundamentals_report"),
        ("新闻分析报告", "news_report"),
        ("市场情绪报告", "sentiment_report"),
    ]
    for label, key in mapping:
        report = state.get(key, "")
        if report:
            sections.append(f"### {label}\n{report}")
    if not sections:
        return "（分析师报告尚未生成）"
    return "\n\n".join(sections)
