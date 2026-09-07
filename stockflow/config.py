# StockFlow-CN 配置模块
"""全局配置：默认值、研究深度映射、LLM 提供商常量。"""

import os
from pathlib import Path
from typing import Any, Dict

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_CACHE_DIR = Path(os.environ.get("STOCKFLOW_CACHE_DIR", PROJECT_DIR / ".cache"))
RESULTS_DIR = Path(os.environ.get("STOCKFLOW_RESULTS_DIR", PROJECT_DIR / "results"))

DEFAULT_CONFIG: Dict[str, Any] = {
    # 路径
    "project_dir": str(PROJECT_DIR),
    "data_cache_dir": str(DATA_CACHE_DIR),
    "results_dir": str(RESULTS_DIR),

    # LLM：默认智谱 GLM（OpenAI 兼容协议）
    "llm_provider": os.environ.get("STOCKFLOW_LLM_PROVIDER", "glm"),
    "quick_think_llm": os.environ.get("STOCKFLOW_QUICK_MODEL", "glm-4-flash"),
    "deep_think_llm": os.environ.get("STOCKFLOW_DEEP_MODEL", "glm-4-plus"),
    "backend_url": os.environ.get("STOCKFLOW_BACKEND_URL", "https://open.bigmodel.cn/api/paas/v4/"),
    # OpenAI 兼容备用：provider 改 "openai" 并设置 OPENAI_API_KEY
    "llm_timeout": 180,
    # 温度分层（增强：裁决用低温度保稳定，分析/辩论用较高温度保多样性）
    "temperature_deep": 0.2,
    "temperature_quick": 0.7,
    "llm_max_tokens": 4000,

    # 自洽性投票（增强：最终裁决多次采样多数表决，降低单次偏差）
    "voting_enabled": True,
    "voting_samples": 3,             # 采样次数（奇数）

    # 结构化裁决（增强：风险经理输出 JSON + 校验重试）
    "structured_decision": True,

    # 辩论轮数（发言次数 = 轮数 x 辩手人数）
    "max_debate_rounds": 1,          # 多空辩论：2 x 1 = 2 次发言
    "max_risk_discuss_rounds": 1,    # 风险辩论：3 x 1 = 3 次发言

    # 智能体选择（可子集：market/news/fundamentals/social）
    "selected_analysts": ["market", "news", "fundamentals", "social"],

    # 数据
    "data_lookback_days": 365,        # 行情回看天数
    "cache_ttl_market": 3600,        # 行情缓存 1 小时
    "cache_ttl_news": 4 * 3600,       # 新闻缓存 4 小时
    "cache_ttl_fundamentals": 12 * 3600,  # 基本面缓存 12 小时

    # LangGraph
    "max_recur_limit": 100,

    # 简化记忆（非向量库：把上一次的最终决策文本存 JSON，注入裁决者 prompt）
    "memory_enabled": True,

    # 调试
    "debug": False,
}

# 研究深度（1-5）→ 行为参数映射（参考原项目 research_depth 设计）
RESEARCH_DEPTH_MAP = {
    1: {"max_debate_rounds": 1, "max_risk_discuss_rounds": 1, "memory_enabled": False},   # 快速
    2: {"max_debate_rounds": 1, "max_risk_discuss_rounds": 1, "memory_enabled": True},   # 基础
    3: {"max_debate_rounds": 1, "max_risk_discuss_rounds": 2, "memory_enabled": True},   # 标准
    4: {"max_debate_rounds": 2, "max_risk_discuss_rounds": 2, "memory_enabled": True},   # 深度
    5: {"max_debate_rounds": 3, "max_risk_discuss_rounds": 3, "memory_enabled": True},   # 全面
}

# 提供商 → (环境变量, 默认 base_url)
PROVIDER_ENV = {
    "glm": ("ZHIPU_API_KEY", "https://open.bigmodel.cn/api/paas/v4/"),
    "openai": ("OPENAI_API_KEY", "https://api.openai.com/v1"),
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1"),
    "qwen": ("DASHSCOPE_API_KEY", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
}


def build_config(**overrides: Any) -> Dict[str, Any]:
    """合并默认配置与用户覆盖项，支持 research_depth 快捷参数。"""
    config = DEFAULT_CONFIG.copy()
    depth = overrides.pop("research_depth", None)
    if depth is not None:
        depth = int(depth)
        if depth not in RESEARCH_DEPTH_MAP:
            raise ValueError(f"research_depth 取值 1-5，收到: {depth}")
        config.update(RESEARCH_DEPTH_MAP[depth])
    # selected_analysts 允许覆盖，但需合法
    if "selected_analysts" in overrides:
        valid = {"market", "news", "fundamentals", "social"}
        analysts = list(overrides.pop("selected_analysts"))
        bad = set(analysts) - valid
        if bad:
            raise ValueError(f"未知分析师: {bad}，可选: {valid}")
        if not analysts:
            raise ValueError("selected_analysts 不能为空")
        config["selected_analysts"] = analysts
    config.update(overrides)
    return config
