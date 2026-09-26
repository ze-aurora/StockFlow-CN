# 提示词条款审计落地测试（PROMPT_AUDIT.md R1-R9 + 2 处 akshare 前置代码改动）
"""全程离线：零 LLM 调用、零网络（akshare 接口用 monkeypatch 喂合成 DataFrame）。

三类断言：
1. 解析锚点没坏 —— extract_decision / parse_decision_json 的 最终交易决策 + 0-1 置信度
   + 目标价位 仍然照原样解析（提示词改动的最大风险点）。
2. R1-R9 每条新增条款确实落在它该落的 prompt 里。
3. 明确"不许抄"的东西没被抄进来：乐观/审慎/中性 当动作、confidence 0-100、
   站上/站稳/支撑位/目标价 的逐词禁令。
外加 akshare 两处派生列（现价偏离MA20% / 量比）与估值快照日期的打印与省略规则。
"""
import json
import re
from pathlib import Path

import pandas as pd
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import Runnable

import stockflow.dataflows.akshare_source as src
from stockflow.agents import analysts, managers, researchers, risk_mgmt
from stockflow.agents.managers import (BACKTEST_LESSONS, DECISION_SCHEMA_HINT,
                                       PLAIN_STYLE_RULES, _VALID_ACTIONS)
from stockflow.graph.trading_graph import extract_decision, position_size

AGENT_FILES = {
    "analysts": Path(analysts.__file__),
    "researchers": Path(researchers.__file__),
    "managers": Path(managers.__file__),
    "risk_mgmt": Path(risk_mgmt.__file__),
}


class _CapturingLLM(Runnable):
    """记录每次收到的 prompt 文本，返回一段无害的固定回复（不产生任何请求）。"""

    def __init__(self, reply="（测试用报告）" * 30):
        self.prompts = []
        self.reply = reply

    def bind_tools(self, tools):
        return self

    def invoke(self, input, config=None, **kwargs):
        if isinstance(input, str):
            self.prompts.append(input)
        elif hasattr(input, "messages"):
            self.prompts.append("\n".join(m.content for m in input.messages))
        elif isinstance(input, list):
            self.prompts.append("\n".join(getattr(m, "content", str(m)) for m in input))
        else:
            self.prompts.append(str(input))
        return AIMessage(content=self.reply)


def _analyst_prompt(key: str) -> str:
    """跑一遍分析师节点，拿到它真正发给模型的 system+消息文本。"""
    llm = _CapturingLLM()
    node = analysts.ANALYST_FACTORIES[key](llm)
    state = {"messages": [HumanMessage(content="分析 600036，日期 2026-09-04")],
             "company_of_interest": "600036", "trade_date": "2026-09-04"}
    node(state)
    assert llm.prompts, f"{key} 分析师没有发出 prompt"
    return llm.prompts[0]


def _research_manager_prompt() -> str:
    llm = _CapturingLLM(reply="最终裁决: 持有")
    managers.create_research_manager(llm)({
        "company_of_interest": "600036", "market_report": "x",
        "investment_debate_state": {"history": "Bull Analyst: a"}})
    return llm.prompts[0]


def _trader_prompt() -> str:
    llm = _CapturingLLM(reply="最终交易建议: **持有**")
    managers.create_trader(llm)({"company_of_interest": "600036",
                                 "investment_plan": "最终裁决: 持有"})
    return llm.prompts[0]


def _risk_manager_prompt() -> str:
    llm = _CapturingLLM(reply=json.dumps(
        {"action": "持有", "target_price": None, "confidence": 0.5,
         "risk_score": 0.5, "reasoning": "r"}))
    managers.create_risk_manager(
        llm, {"voting_enabled": False, "structured_decision": True})(
        {"company_of_interest": "600036", "risk_debate_state": {"history": ""},
         "trader_investment_plan": "持有"})
    return llm.prompts[0]


# ---------- 1. 解析锚点（invariant 1）----------

def test_extract_decision_anchor_still_parses():
    """真实末行决策文本（风险经理定稿样式）：动作/置信度/目标价位全部照旧解析。"""
    text = ("最终交易决策: 买入\n"
            "决策理由: 现价偏离MA20 +2.35%、量比 1.18，趋势与基本面互相印证。\n"
            "目标价位: 45.6\n置信度: 0.78\n风险评分: 0.35\n"
            "风险提示：注意大盘系统性风险\n"
            '{"action": "买入", "target_price": 45.6, "confidence": 0.78, '
            '"risk_score": 0.35, "reasoning": "趋势与基本面共振"}')
    d = extract_decision(text, "600036")
    assert d["action"] == "买入"
    assert d["target_price"] == pytest.approx(45.6)
    assert d["confidence"] == pytest.approx(0.78)      # 仍是 0-1，不是 0-100
    assert d["risk_score"] == pytest.approx(0.35)
    assert position_size(d).startswith("标准仓位")      # 0.78 → 标准档，没被钳成重仓


def test_extract_decision_survives_degraded_report():
    """R7 的"整篇降级"条款生效后，那行锚点仍必须被解析到（缺材料时动作写持有）。"""
    text = ("最终交易决策: 持有\n"
            "现在关键信息还不够完整：估值快照与成交量数据本次均未提供，"
            "缺少可核验的量比，因此不拼成完整判断。")
    d = extract_decision(text, "600036")
    assert d["action"] == "持有"


def test_banned_action_vocabulary_absent_from_prompts():
    """归档生产版把动作改成 乐观/审慎/中性 —— 那会打断解析，绝对不许进来。"""
    assert _VALID_ACTIONS == ("买入", "持有", "卖出")
    assert '"action": "买入|持有|卖出"' in DECISION_SCHEMA_HINT
    assert "0到1的小数" in DECISION_SCHEMA_HINT
    for name, path in AGENT_FILES.items():
        s = path.read_text(encoding="utf-8")
        assert not re.search(r"(action|动作|决策|建议|裁决)[^\n]{0,14}(乐观|审慎)", s), name
        assert not re.search(r"(统一使用|只能取|仅限)[^\n]{0,16}(乐观|审慎|中性)", s), name
        assert not re.search(r"置信度[^\n]{0,12}(0\s*[-~到至]\s*100|100\s*分)", s), name

    # 渲染后的裁决/交易 prompt：动作三值与 0-1 置信度仍在（invariant 1 的正向断言）
    assert "买入" in _research_manager_prompt() and "卖出" in _research_manager_prompt()
    for p in (_trader_prompt(), _risk_manager_prompt()):
        assert "买入" in p and "持有" in p and "卖出" in p
        assert "0 到 1" in p or "0-1" in p or "0到1" in p
        assert not re.search(r"(统一使用|只能取)[^\n]{0,16}(乐观|审慎|中性)", p)


def test_no_word_level_prohibitions_imported():
    """R3/R4 明确剔除的逐词禁令：不得出现在四个 agent 文件里（BACKTEST_LESSONS 要用"站上"）。"""
    ban = re.compile(r"(不得|禁止|不能|不允许)[^。\n]{0,14}(站上|站稳|支撑位|压力位|目标价)")
    for name, path in AGENT_FILES.items():
        s = path.read_text(encoding="utf-8")
        assert not ban.findall(s), f"{name} 混入逐词禁令: {ban.findall(s)}"
    assert "放量站上 10 日线" in BACKTEST_LESSONS      # 原样保留（invariant 3）
    assert "支撑与压力位" in _analyst_prompt("market")  # 报告仍给价位（invariant 4）


def test_no_api_key_leak_instructions():
    """纯文本安全：新增条款里不得出现任何 key 形状或"回显密钥"指令。"""
    for path in AGENT_FILES.values():
        s = path.read_text(encoding="utf-8")
        assert not re.search(r"sk-[A-Za-z0-9]{8,}", s), path.name
        assert "api_key" not in s.lower().replace("apikey", ""), path.name


# ---------- 2. R1-R9 条款落点 ----------

def test_r8_r9_common_rules_in_every_analyst():
    """R8（派生列以工具为准）+ R9（实际数据日期 / 异常字段不入结论）落在公共段。"""
    for key in ("market", "fundamentals", "news", "social"):
        p = _analyst_prompt(key)
        assert "不要自行计算精确数值" in p, key
        assert "实际数据日期" in p, key
        assert "不得进入结论与风险线索" in p, key


def test_r1_social_clauses():
    p = _analyst_prompt("social")
    assert "新闻关键词回退摘要" in p
    assert "KOL、散户、机构、社区分层" in p
    assert "持续升温" in p and "情绪已经反转" in p
    assert "至少点明一项限制因素" in p


def test_r2_fundamentals_clauses():
    p = _analyst_prompt("fundamentals")
    assert "工具结果未提供/该维度仍待验证" in p
    assert "估值快照日期" in p
    assert "累计口径" in p and "逐季改善" in p


def test_r3_news_clauses():
    p = _analyst_prompt("news")
    assert "合并成一条核心事件" in p
    assert "不得补造金额" in p
    assert "必须写明冲突点" in p


def test_r4_market_clauses():
    p = _analyst_prompt("market")
    assert "现价偏离MA20" in p
    assert "正文与表格里的数值必须与工具完全一致" in p
    assert "不得写出与真实数值相反的比较式" in p


def test_r5_debate_incremental_rules():
    assert "1-3 条论点" in researchers.COMMON_RULES
    assert "本轮暂无新的高质量支撑证据" in researchers.COMMON_RULES
    assert "300 字以内" in researchers.COMMON_RULES     # 原约束保留
    assert "弱证据" in risk_mgmt.RISK_COMMON_RULES
    assert "本轮暂无新的高质量支撑证据" in risk_mgmt.RISK_COMMON_RULES
    # invariant 2：辩论轮次仍是散文 + 原前缀，没有引入 JSON
    assert "JSON" not in researchers.COMMON_RULES
    assert "json" not in risk_mgmt.RISK_COMMON_RULES


def test_r5_debate_prefix_and_prose_intact():
    """server._parse_debate 依赖 'Bull/Bear Analyst:' 前缀 + 纯正文（不得改成 JSON）。"""
    llm = _CapturingLLM(reply="看涨分析师：MA20 上方且量比 1.18。")
    state = {"company_of_interest": "600036",
             "investment_debate_state": {"history": "", "current_response": ""},
             "market_report": "MA20 上方"}
    out = researchers.create_bull_researcher(llm)(state)
    new_debate = out["investment_debate_state"]
    assert new_debate["current_response"].startswith("Bull Analyst: ")
    assert "Bull Analyst:" in new_debate["history"]
    assert "{" not in new_debate["history"]

    llm2 = _CapturingLLM(reply="保守派：先承认上行，但量价证据不足。")
    r_state = {"company_of_interest": "600036",
               "trader_investment_plan": "买入", "risk_debate_state": {"history": ""}}
    r_out = risk_mgmt.create_safe_debator(llm2)(r_state)
    assert r_out["risk_debate_state"]["current_safe_response"] == \
        "保守派：先承认上行，但量价证据不足。"
    assert "Safe Analyst:" in r_out["risk_debate_state"]["history"]


def test_r6_research_manager_five_questions():
    p = _research_manager_prompt()
    assert "多头最强的 2-3 条论据" in p and "空头最强的 2-3 条论据" in p
    assert "写明双方共识" in p
    assert "分歧根源" in p and "利好已被市场定价" in p
    assert "关键不确定性 2-4 条" in p and "判断失效前提 2-3 条" in p
    assert "口径互相冲突时必须点明冲突" in p
    assert "『最终裁决: 买入/卖出/持有』" in p          # 锚点原样
    assert "目标价格区间（具体数字）" in p              # 价位仍要（invariant 4）


def test_r7_trader_and_risk_manager_style_caps():
    llm = _CapturingLLM(reply="最终交易建议: **买入**")
    managers.create_trader(llm)({"company_of_interest": "600036", "investment_plan": "持有"})
    p = llm.prompts[0]
    assert "60-100 字" in p and "500-800 字" in p
    assert "现在关键信息还不够完整" in p
    assert "最终交易建议: **买入**" in p               # 锚点未被白话化吃掉
    assert "目标价位（具体数字，人民币）" in p

    llm2 = _CapturingLLM(reply=json.dumps(
        {"action": "持有", "target_price": None, "confidence": 0.5,
         "risk_score": 0.5, "reasoning": "r"}))
    node = managers.create_risk_manager(
        llm2, {"voting_enabled": False, "structured_decision": True})
    node({"company_of_interest": "600036", "risk_debate_state": {"history": ""},
          "trader_investment_plan": "买入"})
    rp = llm2.prompts[0]
    assert PLAIN_STYLE_RULES.split("\n")[1].strip(" -") in rp   # 白话/长度上限进了裁决 prompt
    assert "置信度（0-1）" in rp                                # 仍是 0-1
    assert "最终交易决策: 买入" in rp                           # 锚点原样
    assert DECISION_SCHEMA_HINT in rp


def test_clauses_reach_the_risk_debates_and_reports_once():
    """防重复粘贴：公共纪律只出现一次（她按调用付费）。"""
    p = _analyst_prompt("market")
    assert p.count("不要自行计算精确数值") == 1
    assert p.count("实际数据日期") == 1


# ---------- 3. akshare 两处前置代码改动 ----------

def _ohlcv(n=25, volume=None, close_value=None):
    """合成 OHLCV：默认 24 根 10.0 + 最后一根 10.5，成交量末 5 根含一个零量日。"""
    close = pd.Series([10.0] * (n - 1) + [close_value if close_value is not None else 10.5])
    vol = volume if volume is not None else [1000.0] * (n - 5) + [0.0] + [1000.0] * 4
    return pd.DataFrame({"close": close, "open": close, "high": close + 0.2,
                         "low": close - 0.2, "volume": pd.Series(vol, dtype=float)})


def test_derived_metrics_values_and_rounding():
    from stockflow.dataflows.indicators import attach_all_indicators
    df = attach_all_indicators(_ohlcv())
    m = src._derived_metrics(df)
    # MA20 = (19*10.0 + 10.5)/20 = 10.025 → 现价 10.5 → +4.7382% → 打印 +4.74
    assert m["ma20_gap"] == pytest.approx(4.738154613466339)
    assert f"{m['ma20_gap']:+.2f}" == "+4.74"
    # 末 5 根均量 = (0+1000*4)/5 = 800；末 20 根均量 = (0+1000*19)/20 = 950 → 0.8421
    assert m["vol_ratio"] == pytest.approx(800 / 950)
    assert f"{m['vol_ratio']:.2f}" == "0.84"


def test_derived_metrics_omits_instead_of_printing_nan():
    """缺列 / 全零量 / 样本不足 / 无 close：一律返回 None（对应整行省略）。"""
    z = _ohlcv(volume=[0.0] * 25)
    assert src._derived_metrics(z)["vol_ratio"] is None          # 分母为 0
    assert src._derived_metrics(z)["ma20_gap"] is not None
    no_vol = _ohlcv().drop(columns=["volume"])
    assert src._derived_metrics(no_vol)["vol_ratio"] is None      # 缺列
    assert src._derived_metrics(_ohlcv(n=5))["vol_ratio"] is None  # 样本不足 20
    assert src._derived_metrics(pd.DataFrame({"high": [1, 2]}))["ma20_gap"] is None
    assert src._derived_metrics(pd.DataFrame()) == {"ma20_gap": None, "vol_ratio": None}
    bad = _ohlcv(close_value=float("nan"))
    assert src._derived_metrics(bad)["ma20_gap"] is None           # 末价 NaN


def test_get_market_data_prints_derived_columns(monkeypatch, isolated_cache):
    """端到端（仍离线）：东财接口用合成 K 线替身，输出里必须带上算好的两列。

    isolated_cache：clear() 落在 tmp 目录，不清她真实 .cache。
    """
    import akshare as ak
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    n = 30
    close = [10.0] * (n - 1) + [10.5]
    df = pd.DataFrame({
        "日期": pd.date_range("2026-07-01", periods=n).strftime("%Y-%m-%d"),
        "开盘": close, "收盘": close, "最高": [c + 0.2 for c in close],
        "最低": [c - 0.2 for c in close],
        "成交量": [1000.0] * (n - 5) + [0.0] + [1000.0] * 4,
        "成交额": [1e7] * n})
    monkeypatch.setattr(ak, "stock_zh_a_hist", lambda **k: df)
    text = src.get_market_data("600999", "2026-09-04", cache_ttl=0)

    assert "现价偏离MA20(%) = +4.74" in text          # MA20=10.025, 现价 10.5
    assert "量比(近5日均量/近20日均量) = 0.84" in text  # 800/950
    assert "工具已算好" in text
    assert "nan" not in text and "inf" not in text
    get_cache().clear()


def test_get_market_data_omits_lines_on_bad_volume(monkeypatch):
    """全零成交量 + 缺成交量列两种畸形输入：只省略量比行，绝不打印 nan/inf。"""
    import akshare as ak
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()

    n = 25
    close = [10.0] * (n - 1) + [10.5]
    base = {"日期": pd.date_range("2026-07-01", periods=n).strftime("%Y-%m-%d"),
            "开盘": close, "收盘": close, "最高": [c + 0.2 for c in close],
            "最低": [c - 0.2 for c in close], "成交额": [1e7] * n}
    zero = pd.DataFrame({**base, "成交量": [0.0] * n})
    monkeypatch.setattr(ak, "stock_zh_a_hist", lambda **k: zero)
    t1 = src.get_market_data("600998", "2026-09-04", cache_ttl=0)
    assert "现价偏离MA20(%) = +4.74" in t1            # 另一项照常给
    assert "无法计算" in t1 and "nan" not in t1 and "inf" not in t1

    novol = pd.DataFrame(base)
    monkeypatch.setattr(ak, "stock_zh_a_hist", lambda **k: novol)
    t2 = src.get_market_data("600997", "2026-09-04", cache_ttl=0)
    assert "量比" in t2 and "nan" not in t2 and "inf" not in t2
    assert "不得自行估算" in t2
    get_cache().clear()


def _val_df():
    """估值快照：末行 PE 缺失（NaN），日期 2026-09-04。"""
    return pd.DataFrame({"trade_date": ["2026-09-01", "2026-09-02", "2026-09-04"],
                         "pe_ttm": [8.1, 8.3, float("nan")],
                         "pb": [0.95, 0.96, 0.9824],
                         "dv_ttm": [2.1, 2.2, 2.53],
                         "total_mv": [1200.0, 1210.0, 1234.5]})


def test_valuation_snapshot_lines():
    lines = src._valuation_snapshot_lines(_val_df())
    joined = "\n".join(lines)
    assert "快照日期(估值行实际日期)=2026-09-04" in joined   # R2 的可执行前提
    assert "PE_TTM" not in joined                          # NaN 字段整字段省略
    assert "PB=0.98" in joined and "股息率=2.53%" in joined
    assert "nan" not in joined
    assert "nan" not in lines[1] and "-" not in lines[1]   # 缺值字段整项省略，不留 '-'
    assert src._valuation_snapshot_lines(pd.DataFrame()) == []
    # 整行全空：只留一行缺失说明，不输出 nan
    empty = src._valuation_snapshot_lines(
        pd.DataFrame({"pe_ttm": [None], "pb": [None], "dv_ttm": [None], "total_mv": [None]}))
    assert len(empty) == 1 and "工具结果未提供" in empty[0] and "nan" not in empty[0]


def test_get_fundamentals_prints_valuation_row_date(monkeypatch):
    """估值源为东财 stock_value_em（中文列名，经 _normalize_valuation_em 归一）。
    历史 bug：原调 stock_a_indicator_lg，akshare 1.18.94 已移除该函数，估值恒缺失。
    """
    import akshare as ak
    from stockflow.dataflows.cache import get_cache
    get_cache().clear()
    fin = pd.DataFrame({"选项": ["常用指标"] * 2,
                        "指标": ["营业总收入", "净利润"],
                        "20260630": [1.0e9, 2.0e8],
                        "20251231": [1.8e9, 3.5e8]})
    val_em = pd.DataFrame({  # 源侧真实列名/单位（总市值为元）
        "数据日期": ["2026-09-01", "2026-09-02", "2026-09-04"],
        "PE(TTM)": [8.1, 8.3, float("nan")],
        "市净率": [0.95, 0.96, 0.9824],
        "总市值": [1200e8, 1210e8, 1234.5e8]})
    monkeypatch.setattr(ak, "stock_financial_abstract", lambda **k: fin, raising=False)
    monkeypatch.setattr(ak, "stock_value_em", lambda **k: val_em, raising=False)
    text = src.get_fundamentals("600996", cache_ttl=0)
    assert "【最新估值指标】" in text
    assert "快照日期(估值行实际日期)=2026-09-04" in text
    assert "PE_TTM" not in text and "PB=0.98" in text
    assert "总市值(亿)=1234.50" in text               # 元 → 亿换算在适配器完成
    assert "nan" not in text and "inf" not in text

    # 估值源整体失效（返回空表/抛异常）→ 显式声明回退，不许静默
    monkeypatch.setattr(ak, "stock_value_em", lambda **k: pd.DataFrame(), raising=False)
    get_cache().clear()
    t2 = src.get_fundamentals("600995", cache_ttl=0)
    assert "数据源说明" in t2 and "估值指标本次未取到" in t2
    get_cache().clear()
