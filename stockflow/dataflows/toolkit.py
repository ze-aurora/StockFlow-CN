"""Toolkit：LangChain @tool 工具类（参考原项目 agents/utils/agent_utils.py 的 Toolkit 模式）。

每个分析师绑定一个统一工具；工具内部读类级 _config 决定回看天数与缓存 TTL。
"""

from typing import Annotated

from langchain_core.tools import tool

from stockflow.config import DEFAULT_CONFIG


class Toolkit:
    """静态工具类：5 个 @tool 方法供 llm.bind_tools 使用。"""

    _config = DEFAULT_CONFIG.copy()

    @classmethod
    def configure(cls, config: dict) -> None:
        cls._config = config

    @staticmethod
    @tool
    def get_market_regime() -> str:
        """获取当前 A 股市场整体环境：主要指数位置、涨跌家数比例（市场宽度）、趋势度判读。用于判断当前是牛市/熊市/震荡市，决定动量与均值回归证据的权重。裁决与整体判断前应调用。"""
        from stockflow.dataflows.akshare_source import get_market_regime as _get
        return _get()

    @staticmethod
    @tool
    def get_stock_market_data(ticker: Annotated[str, "A 股 6 位代码，如 600036"],
                              trade_date: Annotated[str, "分析日期 YYYY-MM-DD"]
                              ) -> str:
        """获取股票历史行情（前复权日线）与技术指标（MA/MACD/RSI/BOLL/KDJ）。技术面分析必须先调用此工具。"""
        from stockflow.dataflows.akshare_source import get_market_data
        cfg = Toolkit._config
        return get_market_data(ticker, trade_date,
                               lookback_days=cfg.get("data_lookback_days", 365),
                               cache_ttl=cfg.get("cache_ttl_market", 3600))

    @staticmethod
    @tool
    def get_stock_fundamentals(ticker: Annotated[str, "A 股 6 位代码，如 600036"]) -> str:
        """获取股票基本面数据（财务摘要指标 + PE/PB 估值）。基本面分析必须先调用此工具。"""
        from stockflow.dataflows.akshare_source import get_fundamentals
        cfg = Toolkit._config
        return get_fundamentals(ticker, cache_ttl=cfg.get("cache_ttl_fundamentals", 12 * 3600))

    @staticmethod
    @tool
    def get_stock_news(ticker: Annotated[str, "A 股 6 位代码，如 600036"]) -> str:
        """获取股票近期新闻列表（含标题/时间/简单情绪标记）。新闻分析必须先调用此工具。"""
        from stockflow.dataflows.akshare_source import get_news
        cfg = Toolkit._config
        return get_news(ticker, cache_ttl=cfg.get("cache_ttl_news", 4 * 3600))

    @staticmethod
    @tool
    def get_stock_sentiment(ticker: Annotated[str, "A 股 6 位代码，如 600036"]) -> str:
        """获取股票市场情绪摘要（基于新闻关键词的正面/负面统计）。情绪分析必须先调用此工具。"""
        from stockflow.dataflows.akshare_source import get_sentiment
        cfg = Toolkit._config
        return get_sentiment(ticker, cache_ttl=cfg.get("cache_ttl_news", 4 * 3600))
