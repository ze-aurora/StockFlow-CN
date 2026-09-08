"""LLM 客户端工厂：OpenAI 兼容协议统一接入（参考原项目 llm_clients/factory.py 简化版）。

quick 档给分析师/辩手/交易员（高频便宜），deep 档给两个裁决点（质量优先）。
支持 glm / openai / deepseek / qwen 四个 OpenAI 兼容提供商。
"""

import os
from typing import Optional

from langchain_core.language_models.chat_models import BaseChatModel

from stockflow.config import PROVIDER_ENV


class LLMConfigError(RuntimeError):
    """LLM 配置缺失（通常是 API key 未设置）。"""


def _resolve_provider(provider: str) -> str:
    p = (provider or "glm").strip().lower()
    aliases = {"zhipu": "glm", "智谱": "glm", "dashscope": "qwen", "alibaba": "qwen"}
    return aliases.get(p, p)


def create_llm(provider: str = "glm",
               tier: str = "quick",
               model: Optional[str] = None,
               config: Optional[dict] = None,
               api_key: Optional[str] = None,
               base_url: Optional[str] = None) -> BaseChatModel:
    """按提供商与档位创建 LangChain Chat 模型。

    tier: "quick"（默认 glm-4-flash）或 "deep"（默认 glm-4-plus）。
    model 显式传入时优先；其次取 config 里的 quick/deep_think_llm。

    api_key/base_url 显式传入时优先（多用户 Web 模式：每个用户自己的 key
    仅在本次请求内存中使用，不落盘、不缓存到进程全局）。
    """
    from langchain_openai import ChatOpenAI

    config = config or {}
    p = _resolve_provider(provider)
    if p not in PROVIDER_ENV:
        raise LLMConfigError(f"不支持的 LLM 提供商: {provider!r}，可选: {list(PROVIDER_ENV)}")

    env_var, default_base = PROVIDER_ENV[p]
    api_key = api_key or config.get("api_key") or os.environ.get(env_var, "")
    if not api_key:
        raise LLMConfigError(
            f"未设置环境变量 {env_var}。请在项目根目录创建 .env 文件写入 {env_var}=你的API密钥"
            f"（智谱 API key 可在 https://open.bigmodel.cn 免费申请）")

    base_url = base_url or config.get("backend_url") or default_base
    if model is None:
        model = config.get("quick_think_llm" if tier == "quick" else "deep_think_llm",
                           "glm-4-flash" if tier == "quick" else "glm-4-plus")

    # 温度分层：裁决点（deep）低温度保稳定，分析/辩手（quick）较高温度保多样性
    if tier == "deep":
        temperature = config.get("temperature_deep", 0.2)
    else:
        temperature = config.get("temperature_quick", config.get("llm_temperature", 0.7))

    return ChatOpenAI(
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=temperature,
        max_tokens=config.get("llm_max_tokens", 4000),
        timeout=config.get("llm_timeout", 180),
    )
