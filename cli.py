# 交互式 CLI（参考原项目 cli/main.py 的交互问卷，大幅简化）
"""用法: python cli.py analyze"""

import datetime as dt
import sys

from dotenv import load_dotenv

load_dotenv()

ANALYST_OPTIONS = {
    "market": "技术面分析",
    "news": "新闻分析",
    "fundamentals": "基本面分析",
    "social": "市场情绪",
}
DEPTH_OPTIONS = {
    "1": ("快速", "1轮辩论，最快最省"),
    "2": ("基础", "1轮辩论+记忆"),
    "3": ("标准", "多空1轮+风险2轮（默认）"),
    "4": ("深度", "多空2轮+风险2轮"),
    "5": ("全面", "多空3轮+风险3轮"),
}


def ask(prompt: str, default: str = "") -> str:
    suffix = f"（回车默认 {default}）: " if default else ": "
    answer = input(prompt + suffix).strip()
    return answer or default


def cmd_analyze():
    print("=" * 60)
    print("StockFlow-CN 多智能体 A 股分析")
    print("=" * 60)

    ticker = ask("股票代码（6 位数字，如 600036）", "600036")
    date = ask("分析日期 YYYY-MM-DD", dt.date.today().isoformat())

    print("\n选择分析师（逗号分隔编号，回车全选）:")
    keys = list(ANALYST_OPTIONS)
    for i, k in enumerate(keys, 1):
        print(f"  {i}. {ANALYST_OPTIONS[k]} ({k})")
    raw = ask("分析师", "1,2,3,4")
    try:
        idxs = [int(x) for x in raw.replace("，", ",").split(",") if x.strip()]
        analysts = [keys[i - 1] for i in idxs if 1 <= i <= len(keys)]
    except ValueError:
        analysts = keys
    if not analysts:
        analysts = keys

    print("\n研究深度:")
    for k, (name, desc) in DEPTH_OPTIONS.items():
        print(f"  {k}. {name} — {desc}")
    depth = ask("深度", "3")

    print(f"\n开始分析 {ticker} @ {date}（分析师: {analysts}，深度: {DEPTH_OPTIONS.get(depth, ('标准',))[0]}）...\n")

    from stockflow import TradingGraph

    ta = TradingGraph(research_depth=depth, selected_analysts=analysts, debug=True)
    state, decision = ta.propagate(ticker, date)

    print("\n" + "=" * 60)
    print("【多空辩论节选】")
    print(state.get("investment_debate_state", {}).get("history", "")[:600])
    print("\n【风险辩论节选】")
    print(state.get("risk_debate_state", {}).get("history", "")[:600])
    print("\n【最终决策文本】")
    print(state.get("final_trade_decision", "")[:800])
    print("\n" + "=" * 60)
    print("结构化决策:")
    for k, v in decision.items():
        print(f"  {k}: {v}")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "analyze":
        cmd_analyze()
    else:
        print("用法: python cli.py analyze")


if __name__ == "__main__":
    main()
