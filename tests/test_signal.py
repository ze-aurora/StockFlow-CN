# 信号提取单元测试（无 LLM）
from stockflow.graph.trading_graph import extract_decision


def test_extract_buy_with_all_fields():
    text = ("最终交易决策: **买入**\n"
            "决策理由：技术面强势，MACD 金叉。\n"
            "目标价位: 45.80 元\n置信度: 0.85\n风险评分: 0.30")
    d = extract_decision(text, "600036")
    assert d["action"] == "买入"
    assert d["target_price"] == 45.80
    assert d["confidence"] == 0.85
    assert d["risk_score"] == 0.30


def test_extract_sell():
    text = "最终交易建议: 卖出。目标价位 12.5，置信度 0.6，风险评分 0.8"
    d = extract_decision(text, "000001")
    assert d["action"] == "卖出"
    assert d["target_price"] == 12.5


def test_english_action_mapped():
    text = "最终交易决策: BUY\n目标价位 100"
    d = extract_decision(text, "600519")
    assert d["action"] == "买入"


def test_defaults_when_garbage():
    d = extract_decision("完全无关的文本", "300750")
    assert d["action"] == "持有"
    assert d["target_price"] is None
    assert d["confidence"] == 0.7
    assert d["risk_score"] == 0.5


def test_empty_text():
    d = extract_decision("", "")
    assert d["action"] == "持有"


def test_fallback_first_action_word():
    text = "经过分析，我们建议买入该股票。目标价位: 33.2"
    d = extract_decision(text, "600036")
    assert d["action"] == "买入"


def test_confidence_clamped():
    text = "最终交易决策: 持有\n置信度: 5.0"
    d = extract_decision(text, "600036")
    assert d["confidence"] == 1.0
