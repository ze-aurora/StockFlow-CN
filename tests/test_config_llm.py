# 配置与 LLM 工厂单元测试
import pytest

from stockflow.config import DEFAULT_CONFIG, build_config
from stockflow.llm import LLMConfigError, create_llm


def test_build_config_depth_overrides():
    c = build_config(research_depth=4)
    assert c["max_debate_rounds"] == 2
    assert c["max_risk_discuss_rounds"] == 2
    assert c["memory_enabled"] is True


def test_build_config_depth1_disables_memory():
    c = build_config(research_depth=1)
    assert c["memory_enabled"] is False


def test_build_config_invalid_depth():
    with pytest.raises(ValueError):
        build_config(research_depth=9)


def test_build_config_invalid_analyst():
    with pytest.raises(ValueError):
        build_config(selected_analysts=["astrology"])


def test_build_config_empty_analysts():
    with pytest.raises(ValueError):
        build_config(selected_analysts=[])


def test_default_config_sanity():
    assert DEFAULT_CONFIG["max_debate_rounds"] >= 1
    assert set(DEFAULT_CONFIG["selected_analysts"]) == {"market", "news", "fundamentals", "social"}


def test_create_llm_missing_key(monkeypatch):
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(LLMConfigError):
        create_llm("glm", "quick")


def test_create_llm_glm_with_key(monkeypatch):
    monkeypatch.setenv("ZHIPU_API_KEY", "test-key-123")
    llm = create_llm("glm", "quick")
    assert llm.model_name == "glm-4-flash"
    deep = create_llm("glm", "deep")
    assert deep.model_name == "glm-4-plus"


def test_create_llm_provider_alias(monkeypatch):
    monkeypatch.setenv("ZHIPU_API_KEY", "k")
    llm = create_llm("zhipu", "quick")  # 别名归一
    assert llm.model_name == "glm-4-flash"


def test_create_llm_unknown_provider():
    with pytest.raises(LLMConfigError):
        create_llm("nonexistent", "quick")
