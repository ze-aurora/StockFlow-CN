# 条件路由单元测试（无 LLM、无网络）
from langchain_core.messages import AIMessage, ToolMessage

from stockflow.graph.conditional import ConditionalLogic


def _msgs_with_pending_tool_call():
    """模拟 ToolNode 之后的消息序列：Human → AI(tool_calls) → ToolMessage。"""
    ai = AIMessage(content="")
    ai.tool_calls = [{"name": "get_stock_market_data", "args": {}, "id": "c1"}]
    return [AIMessage(content="请分析"), ai, ToolMessage(content="数据", tool_call_id="c1")]


def _msgs_without_tool_call():
    return [AIMessage(content="请分析"), AIMessage(content="报告正文……")]


def test_analyst_done_when_report_long_enough():
    logic = ConditionalLogic(max_debate_rounds=1, max_risk_discuss_rounds=1)
    state = {"market_report": "x" * 200, "market_tool_call_count": 1,
             "messages": _msgs_with_pending_tool_call()}
    assert logic.should_continue_analyst(state, "market", "tools_market", "NEXT") == "NEXT"


def test_analyst_loops_when_tool_calls_pending():
    logic = ConditionalLogic()
    state = {"market_report": "", "market_tool_call_count": 1,
             "messages": _msgs_with_pending_tool_call()}
    assert logic.should_continue_analyst(state, "market", "tools_market", "NEXT") == "tools_market"


def test_analyst_done_when_no_pending_tool_call():
    """LLM 已产出报告（无 tool_calls）→ 直接进入下一个节点。"""
    logic = ConditionalLogic()
    state = {"market_report": "", "market_tool_call_count": 1,
             "messages": _msgs_without_tool_call()}
    assert logic.should_continue_analyst(state, "market", "tools_market", "NEXT") == "NEXT"


def test_analyst_force_exit_at_max_calls():
    logic = ConditionalLogic()
    state = {"market_report": "", "market_tool_call_count": 3,
             "messages": _msgs_with_pending_tool_call()}
    assert logic.should_continue_analyst(state, "market", "tools_market", "NEXT") == "NEXT"


def test_debate_alternates_and_ends():
    logic = ConditionalLogic(max_debate_rounds=1)
    # Bull 刚发言 → 轮到 Bear
    s = {"investment_debate_state": {"count": 1, "current_response": "Bull Analyst: ..."}}
    assert logic.should_continue_debate(s) == "Bear Researcher"
    # count 达到 2 x 1 = 2 → 结束进裁决
    s = {"investment_debate_state": {"count": 2, "current_response": "Bear Analyst: ..."}}
    assert logic.should_continue_debate(s) == "Research Manager"
    # Bear 刚发言（未达上限）→ 轮到 Bull
    s = {"investment_debate_state": {"count": 1, "current_response": "Bear Analyst: ..."}}
    assert logic.should_continue_debate(s) == "Bull Researcher"


def test_debate_rounds_multi():
    logic = ConditionalLogic(max_debate_rounds=2)
    s = {"investment_debate_state": {"count": 3, "current_response": "Bear Analyst: x"}}
    assert logic.should_continue_debate(s) == "Bull Researcher"
    s = {"investment_debate_state": {"count": 4, "current_response": "Bear Analyst: x"}}
    assert logic.should_continue_debate(s) == "Research Manager"


def test_risk_rotation_and_end():
    logic = ConditionalLogic(max_risk_discuss_rounds=1)
    s = {"risk_debate_state": {"count": 1, "latest_speaker": "Risky"}}
    assert logic.should_continue_risk(s) == "Safe Analyst"
    s = {"risk_debate_state": {"count": 2, "latest_speaker": "Safe"}}
    assert logic.should_continue_risk(s) == "Neutral Analyst"
    s = {"risk_debate_state": {"count": 3, "latest_speaker": "Neutral"}}
    assert logic.should_continue_risk(s) == "Risk Judge"


def test_risk_rounds_two():
    logic = ConditionalLogic(max_risk_discuss_rounds=2)
    s = {"risk_debate_state": {"count": 4, "latest_speaker": "Neutral"}}
    assert logic.should_continue_risk(s) == "Risky Analyst"  # 4 < 6 继续
    s = {"risk_debate_state": {"count": 6, "latest_speaker": "Neutral"}}
    assert logic.should_continue_risk(s) == "Risk Judge"
