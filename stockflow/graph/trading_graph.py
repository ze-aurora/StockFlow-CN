# LangGraph 图组装（参考原项目 graph/setup.py + trading_graph.py 合并简化版）
"""TradingGraph：对外唯一入口。

用法:
    from stockflow import TradingGraph
    graph = TradingGraph()            # 默认配置（读 .env / 环境变量）
    state, decision = graph.propagate("600036", "2026-09-04")
"""

import datetime as dt
import json
import logging
from typing import Any, Callable, Dict, Optional, Tuple

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from stockflow.agents.analysts import ANALYST_FACTORIES, ANALYST_LABELS
from stockflow.agents.managers import (create_research_manager, create_risk_manager,
                                       create_trader)
from stockflow.agents.researchers import create_bear_researcher, create_bull_researcher
from stockflow.agents.risk_mgmt import (create_neutral_debator, create_risky_debator,
                                        create_safe_debator)
from stockflow.agents.state import AgentState
from stockflow.config import RESULTS_DIR, build_config
from stockflow.dataflows.toolkit import Toolkit
from stockflow.graph.conditional import ConditionalLogic
from stockflow.llm import create_llm

logger = logging.getLogger("stockflow")


class TradingGraph:
    """多智能体交易分析图：分析师 → 多空辩论 → 研究经理 → 交易员 → 风险辩论 → 风险经理。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None, debug: bool = False,
                 llm_quick=None, llm_deep=None, save_results: bool = True, **overrides):
        self.config = build_config(**overrides) if config is None else dict(config)
        if debug:
            self.config["debug"] = True
        # Web 多用户模式传 False：分析结果不写任何磁盘（用户数据只在内存）
        self._do_save = save_results
        Toolkit.configure(self.config)

        # quick/deep 双模型（测试可注入 mock）
        provider = self.config.get("llm_provider", "glm")
        self.quick_llm = llm_quick if llm_quick is not None else create_llm(provider, "quick", config=self.config)
        self.deep_llm = llm_deep if llm_deep is not None else create_llm(provider, "deep", config=self.config)

        self.conditional = ConditionalLogic(
            max_debate_rounds=self.config.get("max_debate_rounds", 1),
            max_risk_discuss_rounds=self.config.get("max_risk_discuss_rounds", 1),
        )
        self.graph = self._build_graph()

    # ---------- 图构建 ----------

    def _build_graph(self):
        workflow = StateGraph(AgentState)
        selected = self.config.get("selected_analysts",
                                  ["market", "news", "fundamentals", "social"])
        if not selected:
            raise ValueError("selected_analysts 不能为空")

        # 分析师节点 + 各自的 ToolNode
        tool_nodes = {}
        for name in selected:
            factory = ANALYST_FACTORIES[name]
            label = ANALYST_LABELS[name]
            workflow.add_node(label, factory(self.quick_llm, Toolkit))
            tool = getattr(Toolkit, {
                "market": "get_stock_market_data",
                "fundamentals": "get_stock_fundamentals",
                "news": "get_stock_news",
                "social": "get_stock_sentiment",
            }[name])
            tool_node_name = f"tools_{name}"
            tool_nodes[name] = tool_node_name
            workflow.add_node(tool_node_name, ToolNode([tool]))

        # 辩论与裁决节点
        workflow.add_node("Bull Researcher", create_bull_researcher(self.quick_llm))
        workflow.add_node("Bear Researcher", create_bear_researcher(self.quick_llm))
        workflow.add_node("Research Manager", create_research_manager(self.deep_llm))
        workflow.add_node("Trader", create_trader(self.quick_llm))
        workflow.add_node("Risky Analyst", create_risky_debator(self.quick_llm))
        workflow.add_node("Safe Analyst", create_safe_debator(self.quick_llm))
        workflow.add_node("Neutral Analyst", create_neutral_debator(self.quick_llm))
        workflow.add_node("Risk Judge", create_risk_manager(self.deep_llm, self.config))

        # 边：START → 第一个分析师
        first_label = ANALYST_LABELS[selected[0]]
        workflow.add_edge(START, first_label)

        # 分析师链：analyst --条件边--> {自己的 ToolNode（继续取数）| 下一个节点}
        # ToolNode --直边--> 回到分析师（工具结果喂给 LLM 写报告）
        for i, name in enumerate(selected):
            label = ANALYST_LABELS[name]
            next_label = (ANALYST_LABELS[selected[i + 1]] if i + 1 < len(selected)
                          else "Bull Researcher")
            workflow.add_conditional_edges(
                label,
                lambda state, n=name, t=tool_nodes[name], nx=next_label:
                    self.conditional.should_continue_analyst(state, n, t, nx),
                [tool_nodes[name], next_label],
            )
            workflow.add_edge(tool_nodes[name], label)

        # 多空辩论
        workflow.add_conditional_edges(
            "Bull Researcher", self.conditional.should_continue_debate,
            ["Bull Researcher", "Bear Researcher", "Research Manager"])
        workflow.add_conditional_edges(
            "Bear Researcher", self.conditional.should_continue_debate,
            ["Bull Researcher", "Bear Researcher", "Research Manager"])

        workflow.add_edge("Research Manager", "Trader")
        workflow.add_edge("Trader", "Risky Analyst")

        # 风险辩论（Risky → Safe → Neutral 循环）
        for node_name in ("Risky Analyst", "Safe Analyst", "Neutral Analyst"):
            workflow.add_conditional_edges(
                node_name, self.conditional.should_continue_risk,
                ["Risky Analyst", "Safe Analyst", "Neutral Analyst", "Risk Judge"])

        workflow.add_edge("Risk Judge", END)
        return workflow.compile()

    # ---------- 执行 ----------

    def _initial_state(self, ticker: str, trade_date: str) -> dict:
        date = dt.date.fromisoformat(trade_date)
        return {
            "messages": [HumanMessage(
                content=f"请对A股 {ticker} 进行全面分析，分析日期为 {trade_date}")],
            "company_of_interest": ticker,
            "trade_date": trade_date,
            "market_report": "", "news_report": "", "fundamentals_report": "",
            "sentiment_report": "",
            "risk_factors_report": "",
            "market_tool_call_count": 0, "news_tool_call_count": 0,
            "fundamentals_tool_call_count": 0, "social_tool_call_count": 0,
            "investment_debate_state": {"history": "", "current_response": "", "count": 0},
            "investment_plan": "",
            "trader_investment_plan": "",
            "risk_debate_state": {"history": "", "latest_speaker": "",
                                  "current_risky_response": "",
                                  "current_safe_response": "",
                                  "current_neutral_response": "", "count": 0},
            "final_trade_decision": "",
            "final_decision_structured": {},
        }

    def propagate(self, ticker: str, trade_date: Optional[str] = None) -> Tuple[dict, dict]:
        """执行完整分析，返回 (final_state, decision)。"""
        if trade_date is None:
            trade_date = dt.date.today().isoformat()
        trade_date = dt.date.fromisoformat(trade_date).isoformat()
        init = self._initial_state(ticker, trade_date)
        init["risk_factors_report"] = self._risk_factors(ticker, trade_date)

        final_state = {}
        config = {"recursion_limit": self.config.get("max_recur_limit", 100)}
        # 进度回调：stream 每步吐全量 state，节点名从新增/变化的 key 推断。
        # Web 模式用它把"当前智能体"实时推给前端（真实进度而非轮播动画）。
        on_progress = self.config.get("on_progress")
        _PROGRESS_KEYS = (  # 只报告业务里程碑，过滤初始 state 的杂项 key
            "risk_factors_report",
            "market_report", "fundamentals_report", "news_report", "sentiment_report",
            "investment_plan", "trader_investment_plan", "final_trade_decision",
            "final_decision_structured")
        seen_keys = set()
        for chunk in self.graph.stream(init, stream_mode="values", config=config):
            final_state = chunk
            if on_progress:
                new_keys = {k for k in chunk
                            if k not in seen_keys and k in _PROGRESS_KEYS
                            and chunk[k] not in ("", None, {})}
                for k in sorted(new_keys):
                    on_progress(k)
                seen_keys |= new_keys

        # 优先使用风险经理的结构化投票结果（增强），否则正则提取
        structured = final_state.get("final_decision_structured") or {}
        if structured.get("action") in ("买入", "持有", "卖出"):
            decision = {
                "ticker": ticker,
                "action": structured["action"],
                "target_price": structured.get("target_price"),
                "confidence": structured.get("confidence", 0.5),
                "risk_score": structured.get("risk_score", 0.5),
                "reasoning": structured.get("reasoning", ""),
            }
            if "agreement" in structured:
                decision["agreement"] = structured["agreement"]
        else:
            decision = extract_decision(final_state.get("final_trade_decision", ""), ticker)

        # 硬性趋势过滤（v0.2.3）：LLM 逆势抄底是历史回测最大错误源（12 个下跌趋势
        # 中的买入仅 4 中，000858 全部反向）。下行趋势中强制拦截"买入"。
        decision = self._trend_guard(ticker, trade_date, decision)

        # 置信度过滤 + 分级仓位。
        # 注意：绝对 conf 阈值的历史"标定"（64样本 conf>=0.75 → 52.2%）在另一批 32
        # 样本上完全无区分度，反事实检验 conf<0.65 拦截在两批上方向相反（+4pt/-8pt）
        # ——样本内噪声拟合，已回滚为仅打标不改 action；agreement 在投票扰动修复
        # （v0.2.4）后才有区分度。仓位分级仅作参考输出。
        decision["suggested_position"] = position_size(decision)
        if (decision["action"] != "持有"
                and decision.get("confidence", 0.5) < 0.65):
            # 低置信度出手：不改 action（历史验证改了反而更差），只显式标注
            decision["low_confidence_flag"] = True
        if self._do_save:
            self._save_results(ticker, trade_date, final_state, decision)
        return final_state, decision

    def _risk_factors(self, ticker: str, trade_date: str) -> str:
        """8 个风险维度的确定性体检块（不经 LLM，缺数显式声明）。

        取数整体抛异常时返回声明文本而非空串：报告里必须留下"这一栏没做"的记录，
        否则前端与辩论方都无法区分"没风险"和"没查"。
        """
        try:
            from stockflow.dataflows.risk_factors import collect_risk_factors
            return collect_risk_factors(ticker, as_of=trade_date)["text"]
        except Exception as exc:                       # noqa: BLE001
            logger.warning("风险维度体检整体取数失败: %s", str(exc)[:120])
            return ("【风险维度体检（akshare 免费接口）】\n"
                    "- 状态：unavailable\n"
                    "- 数据不可得：本次体检未能完成，"
                    "分析时不得推测、不得用 0 或上一期旧值代替。")

    def _trend_guard(self, ticker: str, trade_date: str, decision: dict) -> dict:
        """下行趋势拦截（回测教训固化）：

        60 日线下方且 20 日线向下（下行趋势）时，'买入'需右侧确认（收盘站上
        10 日线）；未确认则降为'持有'。数据不可得时不动决策（fail-open 保流水线）。
        """
        if decision.get("action") != "买入":
            return decision
        try:
            from stockflow.dataflows.akshare_source import get_market_data
            text = get_market_data(ticker, trade_date, lookback_days=120, cache_ttl=3600)
            # 输出格式: "MA5=39.94  MA10=39.57  MA20=39.13  MA60=38.03" + "60日均线方向: 上行/下行"
            import re
            close_m = re.search(r"MA5=\s*([\d.]+)", text)  # MA5 近似现价（取不到则放弃）
            ma10_m = re.search(r"MA10=\s*([\d.]+)", text)
            ma20_m = re.search(r"MA20=\s*([\d.]+)", text)
            ma60_m = re.search(r"MA60=\s*([\d.]+)", text)
            ma60_dir = re.search(r"60日均线方向[:：]?\s*(上行|下行|走平)", text)
            if not (close_m and ma20_m and ma60_m and ma60_dir):
                return decision
            close, ma10 = float(close_m.group(1)), (float(ma10_m.group(1)) if ma10_m else None)
            ma20, ma60 = float(ma20_m.group(1)), float(ma60_m.group(1))
            # 下行趋势：60日线下方 + 20日线 < 60日线（或 60 日线方向明确下行）
            in_downtrend = (close < ma60) and (ma20 < ma60 or ma60_dir.group(1) == "下行")
            above_ma10 = (ma10 is not None and close >= ma10)
            if in_downtrend and not above_ma10:
                decision["action_original"] = "买入"
                decision["action"] = "持有"
                decision["reasoning"] = ("[趋势拦截：60日线下方且趋势向下，未站上10日线，"
                                         "左侧买入风险高，降为持有] " + decision.get("reasoning", ""))
        except Exception:
            pass  # 数据失败不阻塞决策
        return decision

    def _save_results(self, ticker: str, trade_date: str, state: dict, decision: dict) -> None:
        from pathlib import Path
        out_dir = Path(self.config.get("results_dir", RESULTS_DIR)) / ticker / trade_date
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "decision.json").write_text(
            json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf-8")
        sections = {
            "risk_factors_report": "风险维度体检",
            "market_report": "技术面", "fundamentals_report": "基本面",
            "news_report": "新闻", "sentiment_report": "情绪",
            "investment_plan": "研究经理裁决", "trader_investment_plan": "交易员方案",
            "final_trade_decision": "最终决策",
        }
        for key, label in sections.items():
            text = state.get(key, "")
            if text:
                (out_dir / f"{key}.md").write_text(text, encoding="utf-8")
        if self.config.get("debug"):
            print(f"[StockFlow] 结果已保存到 {out_dir}")


# ---------- 信号提取（参考原项目 graph/signal_processing.py，正则为主） ----------

_ACTION_MAP = {"buy": "买入", "hold": "持有", "sell": "卖出", "避险": "卖出",
               "增持": "买入", "减仓": "卖出", "观望": "持有"}
_VALID = ("买入", "持有", "卖出")


def position_size(decision: dict) -> str:
    """分级仓位建议（回测标定：conf>=0.75 过滤后准确率 52.2%、收益翻正）。

    conf >= 0.80 且一致率 1.0        → 重仓（单票 20-30%）
    conf >= 0.75                     → 标准（10-20%）
    conf >= 0.70                     → 轻仓（5-10%）
    conf <  0.70 或一致率 < 1.0      → 观望（不建议新开仓）
    持有动作不涉及仓位。
    """
    action = decision.get("action")
    if action == "持有":
        return "维持现有仓位（本建议不涉及加减仓）"
    conf = decision.get("confidence", 0.5)
    agree = decision.get("agreement", 1.0)
    if conf < 0.70 or agree < 1.0:
        return "观望（置信度或一致率不足，不建议新开仓）"
    if conf >= 0.80 and agree >= 1.0:
        return "重仓（单票仓位 20%-30%）"
    if conf >= 0.75:
        return "标准仓位（10%-20%）"
    return "轻仓（5%-10%）"


def extract_decision(text: str, ticker: str = "") -> dict:
    """从最终决策文本提取结构化信号；全部失败时默认持有。"""
    import re

    def _safe(fn, default=None):
        try:
            v = fn()
            return default if v is None else v
        except Exception:
            return default

    action = None
    # 优先匹配"最终交易决策/建议: **买入**"这类定稿行
    m = re.search(r"最终(?:交易)?(?:决策|建议)[:：]?\s*\**\s*(买入|持有|卖出|buy|hold|sell)",
                  text, re.IGNORECASE)
    if m:
        action = _ACTION_MAP.get(m.group(1).lower(), m.group(1))
    if action not in _VALID:
        # 兜底：文本中第一个出现的动作词
        for word in ("买入", "卖出", "持有"):
            if word in text:
                action = word
                break
    if action not in _VALID:
        action = "持有"

    price = _safe(lambda: float(re.search(
        r"目标价(?:位|格)?[^0-9]{0,6}([0-9]+(?:\.[0-9]+)?)", text).group(1)))
    confidence = _safe(lambda: min(max(float(re.search(
        r"置信度[^0-9]{0,4}([0-9]*\.?[0-9]+)", text).group(1)), 0.0), 1.0), 0.7)
    risk = _safe(lambda: min(max(float(re.search(
        r"风险(?:评分)?[^0-9]{0,4}([0-9]*\.?[0-9]+)", text).group(1)), 0.0), 1.0), 0.5)

    # 理由：决策行之后的文本截取前 200 字
    reasoning = ""
    m = re.search(r"最终(?:交易)?(?:决策|建议)[:：]?.*", text)
    if m:
        reasoning = m.group(0)[:200]
    if not reasoning:
        reasoning = text[:200] if text else "（无决策文本）"

    return {
        "ticker": ticker,
        "action": action,
        "target_price": price,
        "confidence": confidence,
        "risk_score": risk,
        "reasoning": reasoning.strip(),
    }
