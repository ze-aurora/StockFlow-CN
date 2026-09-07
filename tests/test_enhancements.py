# 增强功能单元测试：结构化裁决 / 自洽性投票 / JSON 解析
import json

from stockflow.agents.managers import (DECISION_SCHEMA_HINT, majority_vote,
                                       parse_decision_json)


def test_parse_decision_json_valid():
    text = ('决策理由：趋势强劲。\n'
            '{"action": "买入", "target_price": 45.5, "confidence": 0.8, '
            '"risk_score": 0.3, "reasoning": "MACD金叉"}')
    d = parse_decision_json(text)
    assert d is not None
    assert d["action"] == "买入"
    assert d["target_price"] == 45.5
    assert d["confidence"] == 0.8
    assert d["risk_score"] == 0.3


def test_parse_decision_json_picks_last_object():
    text = ('{"action": "持有", "confidence": 0.5, "risk_score": 0.5, "reasoning": "旧"}\n'
            '{"action": "卖出", "target_price": 10, "confidence": 0.6, '
            '"risk_score": 0.4, "reasoning": "新"}')
    d = parse_decision_json(text)
    assert d["action"] == "卖出"


def test_parse_decision_json_invalid_action_rejected():
    text = '{"action": "梭哈", "confidence": 0.9, "risk_score": 0.1, "reasoning": "x"}'
    assert parse_decision_json(text) is None


def test_parse_decision_json_clamps_values():
    text = '{"action": "持有", "target_price": 999, "confidence": 5.0, "risk_score": -1, "reasoning": "x"}'
    d = parse_decision_json(text)
    assert d["confidence"] == 1.0
    assert d["risk_score"] == 0.0


def test_parse_decision_json_garbage():
    assert parse_decision_json("完全没有 JSON") is None


def test_majority_vote_clear_majority():
    samples = [
        {"action": "买入", "target_price": 45.0, "confidence": 0.8, "risk_score": 0.3, "reasoning": "a"},
        {"action": "买入", "target_price": 44.0, "confidence": 0.7, "risk_score": 0.4, "reasoning": "b"},
        {"action": "卖出", "target_price": 38.0, "confidence": 0.6, "risk_score": 0.5, "reasoning": "c"},
    ]
    v = majority_vote(samples)
    assert v["action"] == "买入"
    assert v["agreement"] == 2 / 3
    assert v["target_price"] == 44.5  # 中位数


def test_majority_vote_unanimous():
    samples = [{"action": "持有", "target_price": None, "confidence": 0.5,
                "risk_score": 0.5, "reasoning": "x"} for _ in range(3)]
    v = majority_vote(samples)
    assert v["action"] == "持有"
    assert v["agreement"] == 1.0


def test_majority_vote_tie_breaks_by_confidence():
    # 1:1 平票 → 组内平均置信度高者胜
    samples = [
        {"action": "买入", "target_price": 40, "confidence": 0.9, "risk_score": 0.3, "reasoning": "a"},
        {"action": "卖出", "target_price": 30, "confidence": 0.6, "risk_score": 0.4, "reasoning": "b"},
    ]
    v = majority_vote(samples)
    assert v["action"] == "买入"


def test_majority_vote_empty():
    v = majority_vote([])
    assert v["action"] == "持有"
    assert v["agreement"] == 0.0


def test_schema_hint_is_in_prompts():
    # 保证 schema 提示进入风险经理 prompt（由 create_risk_manager 注入）
    from unittest.mock import MagicMock
    from stockflow.agents.managers import create_risk_manager
    llm = MagicMock()
    llm.invoke.side_effect = lambda p: MagicMock(content=json.dumps({
        "action": "买入", "target_price": 45, "confidence": 0.8,
        "risk_score": 0.3, "reasoning": "r"}))
    node = create_risk_manager(llm, {"voting_enabled": False, "structured_decision": True})
    state = {"company_of_interest": "600036", "risk_debate_state": {"history": ""},
             "trader_investment_plan": "买入", }
    node(state)
    sent = llm.invoke.call_args[0][0]
    assert "JSON" in sent
