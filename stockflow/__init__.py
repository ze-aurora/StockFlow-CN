"""StockFlow-CN：轻量级多智能体 A 股投资分析框架（复刻 TradingAgents-CN 核心架构的简化版）。"""

from stockflow.config import DEFAULT_CONFIG, build_config
from stockflow.graph.trading_graph import TradingGraph, extract_decision

__version__ = "0.1.0"
__all__ = ["TradingGraph", "extract_decision", "DEFAULT_CONFIG", "build_config"]
