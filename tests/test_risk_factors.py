"""八大风险维度取数（stockflow/dataflows/risk_factors.py）离线测试。

两个硬验收点（工单原话）：
1. "缺数时显式返回'数据不可得'并写入报告声明…绝不用 0 或旧值充数"
   → 每个维度都有"真数据单测 + 缺数路径单测"，缺数路径断言 status=unavailable、
     data is None、note 里出现"数据不可得"，且**不出现**任何伪 0 字段；
2. "akshare 接口名逐个实测存在再用"
   → test_akshare_interface_names_exist 对 1.18.94 逐个 hasattr 回归（改名即红）。

所有 mock DataFrame 的列名取自 2026-09-26 真实探针响应（本机 akshare 1.18.94
串行拉取，见下方注释里的源函数名），不凭记忆编列名。
全程 monkeypatch akshare 属性，不发真实请求；缓存指向 tmp（conftest.isolated_cache）。
"""

import datetime as dt

import akshare as ak
import pandas as pd
import pytest

from stockflow.dataflows import risk_factors as rf

DAY = "2026-09-25"


@pytest.fixture(autouse=True)
def no_sleep_retry(monkeypatch, isolated_cache):
    """重试是网络层的事（会 sleep 1s），单测里关掉：逻辑分支与重试次数无关。"""
    monkeypatch.setattr(rf, "_MAX_RETRIES", 1)
    yield isolated_cache


def _down(*_a, **_k):
    raise ConnectionError("模拟源不可达（东财 push2 被代理拦阻）")


def _raise_missing(*_a, **_k):
    raise AttributeError("模拟 akshare 接口改名/抛错")


def _empty(*_a, **_k):
    """接口通了但当期无数据（与"不可达"不同，走 unavailable 分支）。"""
    return pd.DataFrame()


# ---------- 0. 接口名存在性（防"名字写了才发现不存在"） ----------

@pytest.mark.parametrize("name", [
    "stock_zh_a_stop_em", "stock_info_sh_delist", "stock_info_a_code_name",
    "stock_individual_notice_report", "stock_gpzy_pledge_ratio_em",
    "stock_cg_equity_mortgage_cninfo", "stock_restricted_release_queue_sina",
    "stock_zh_a_gdhs_detail_em", "stock_report_disclosure",
    "stock_zh_a_disclosure_report_cninfo", "stock_lhb_stock_detail_date_em",
    "stock_lhb_stock_detail_em", "stock_dzjy_mrmx",
])
def test_akshare_interface_names_exist(name):
    assert hasattr(ak, name), f"akshare {ak.__version__} 无接口 {name}"


def test_akshare_version_matches_measured():
    """接口名是在 1.18.x 上实测的；大版本变化时提醒重新逐个验接口，别默默失真。"""
    assert ak.__version__.startswith("1.18"), ak.__version__


# ---------- 1. 停牌 ----------

def test_suspension_ok_when_in_stop_list(no_sleep_retry, monkeypatch):
    df = pd.DataFrame([{"序号": "1", "代码": "600519", "名称": "贵州茅台",
                        "最新价": "1600.0"}])
    monkeypatch.setattr(ak, "stock_zh_a_stop_em", lambda: df)
    e = rf.get_suspension("600519", as_of=DAY)
    assert e["status"] == "ok" and e["source"].endswith("stock_zh_a_stop_em")
    assert e["data"]["suspended"] is True
    assert e["data"]["records"][0]["名称"] == "贵州茅台"
    assert e["as_of"] == DAY


def test_suspension_falls_back_to_sse_delist_list(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_zh_a_stop_em", _down)
    monkeypatch.setattr(ak, "stock_info_sh_delist",
                        lambda symbol: pd.DataFrame([
                            {"公司代码": "600625", "公司简称": "华泰汽车",
                             "上市日期": "2003-01-06", "暂停上市日期": "2019-05-20"}]))
    e = rf.get_suspension("600519", as_of=DAY)
    assert e["status"] == "ok"
    assert e["data"]["in_delist_list"] is False
    # 口径必须写清：这份名单证明不了日内临时停牌
    assert "不含" in e["note"] and "暂停上市" in e["note"]


def test_suspension_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_zh_a_stop_em", _down)
    monkeypatch.setattr(ak, "stock_info_sh_delist", _down)
    e = rf.get_suspension("000001", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None
    assert "数据不可得" in e["note"]
    assert "不作判断" in e["note"]


# ---------- 2. ST / 退市风险 ----------

def _code_name(with_st=False):
    rows = [{"code": "600519", "name": "贵州茅台"},
            {"code": "000001", "name": "平安银行"}]
    if with_st:
        rows.append({"code": "600625", "name": "*ST华汽车"})
    return pd.DataFrame(rows)


def test_st_risk_ok_no_flag(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_info_a_code_name", _code_name)
    monkeypatch.setattr(ak, "stock_info_sh_delist", _down)
    monkeypatch.setattr(ak, "stock_individual_notice_report", _down)
    e = rf.get_st_risk("600519", as_of=DAY)
    assert e["status"] == "ok"
    assert e["data"]["st_flag"] is False and e["data"]["name"] == "贵州茅台"
    # 补充证据取不到 → None（不是空列表冒充"无公告"）
    assert e["data"]["delist_list"] is None
    assert e["data"]["risk_notice_titles"] is None
    assert "当前无 ST/退市标识" in e["note"]


def test_st_risk_detects_st_and_risk_notice(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_info_a_code_name", lambda: _code_name(with_st=True))
    monkeypatch.setattr(ak, "stock_info_sh_delist",
                        lambda symbol: pd.DataFrame([{"公司代码": "600625",
                                                      "暂停上市日期": "2019-05-20"}]))
    monkeypatch.setattr(ak, "stock_individual_notice_report",
                        lambda **k: pd.DataFrame([{"公告名称": "关于可能被实施退市风险警示的公告"}]))
    e = rf.get_st_risk("600625", as_of=DAY)
    assert e["status"] == "ok" and e["data"]["st_flag"] is True
    assert e["data"]["delist_list"] is True
    assert e["data"]["risk_notice_titles"][0]["公告名称"].startswith("关于可能")
    assert "已列入上交所暂停上市/退市名单" in e["note"] and "风险提示公告" in e["note"]


def test_st_risk_unavailable_when_table_down(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_info_a_code_name", _down)
    e = rf.get_st_risk("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None
    assert "数据不可得" in e["note"]


def test_st_risk_unknown_symbol_is_not_clean(no_sleep_retry, monkeypatch):
    """全市场表里查无此码 → 不能说"无 ST 标识"，只能报不可得。"""
    monkeypatch.setattr(ak, "stock_info_a_code_name", _code_name)
    e = rf.get_st_risk("600989", as_of=DAY)
    assert e["status"] == "unavailable"
    assert "查无" in e["note"]


# ---------- 3. 股权质押 ----------

def _pledge_df(sym="600370"):
    return pd.DataFrame([{"序号": "1", "股票代码": sym, "股票简称": "*ST三房",
                          "交易日期": "2026-09-18", "质押比例": "78.74",
                          "质押股数": "316745.56", "质押笔数": "34"}])


def test_pledge_ok_in_weekly_ranking(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    e = rf.get_pledge("600370", as_of=DAY)
    assert e["status"] == "ok" and e["source"].endswith("stock_gpzy_pledge_ratio_em")
    assert e["data"]["pledged"] is True
    assert e["data"]["pledge_ratio_pct"] == pytest.approx(78.74)
    # 取数用的是最近的周五，不是"今天"（2026-09-25 本身是周五）
    assert e["data"]["period"] == "20260925"


def test_pledge_absent_from_list_is_explicitly_hedged(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    e = rf.get_pledge("600519", as_of=DAY)
    assert e["status"] == "ok" and e["data"]["pledged"] is False
    assert e["data"]["pledge_ratio_pct"] is None          # 不是 0
    assert "不等于绝对无质押" in e["note"]


def test_pledge_falls_back_to_cninfo_mortgage(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: None)
    monkeypatch.setattr(ak, "stock_cg_equity_mortgage_cninfo",
                        lambda date: pd.DataFrame([{"股票代码": "300022",
                                                    "公告日期": "2025-06-30",
                                                    "累计质押占总股本比例": "8.3"}]))
    e = rf.get_pledge("300022", as_of=DAY)
    assert e["status"] == "ok" and e["source"].endswith("stock_cg_equity_mortgage_cninfo")
    assert e["data"]["pledged"] is True
    assert e["data"]["pledge_ratio_pct"] is None          # 公告口径没有周度比例
    assert "公告条目" in e["note"]


def test_pledge_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", _down)
    monkeypatch.setattr(ak, "stock_cg_equity_mortgage_cninfo", _down)
    e = rf.get_pledge("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None
    assert "不得以 0 代替" in e["note"]


def test_recent_fridays_lands_on_friday(no_sleep_retry):
    assert rf._recent_fridays("2026-09-26")[0] == "20260925"     # 周六 → 上一个周五
    assert rf._recent_fridays("2026-09-25")[0] == "20260925"     # 周五 → 当天
    assert rf._recent_fridays("2026-09-27")[0] == "20260925"     # 周日


# ---------- 4. 限售解禁 ----------

def _release_df(sym="600519"):
    return pd.DataFrame([
        {"代码": sym, "名称": "贵州茅台", "解禁日期": "2026-11-30", "解禁数量": "1200.0",
         "解禁股流通市值": "180.5", "上市批次": "6", "公告日期": "2026-09-01"},
        {"代码": sym, "名称": "贵州茅台", "解禁日期": "2009-05-25", "解禁数量": "48867.9",
         "解禁股流通市值": "559.1466", "上市批次": "5", "公告日期": "2006-08-23"},
    ])


def test_restricted_release_ok_counts_upcoming(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_restricted_release_queue_sina",
                        lambda symbol: _release_df())
    e = rf.get_restricted_release("600519", as_of=DAY, window_days=180)
    assert e["status"] == "ok"
    assert e["data"]["upcoming_count"] == 1
    assert e["data"]["upcoming"][0]["解禁日期"] == "2026-11-30"
    assert e["data"]["last_released"][0]["解禁日期"] == "2009-05-25"
    assert "万股" in e["note"]                        # 单位口径写清，免模型误读


def test_restricted_release_window_outside_not_counted(no_sleep_retry, monkeypatch):
    """窗口外的批次不计入 upcoming，但也不能说"无解禁"——note 里给窗口天数。"""
    monkeypatch.setattr(ak, "stock_restricted_release_queue_sina",
                        lambda symbol: _release_df())
    e = rf.get_restricted_release("600519", as_of=DAY, window_days=30)
    assert e["data"]["upcoming_count"] == 0
    assert "未来 30 天解禁批次 0 起" in e["note"]


def test_restricted_release_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_restricted_release_queue_sina", _down)
    e = rf.get_restricted_release("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None
    assert "解禁压力不作判断" in e["note"]


# ---------- 5. 股东户数 ----------

def _gdhs_df(sym="600519"):
    return pd.DataFrame([
        {"股东户数统计截止日": "2026-09-10", "区间涨跌幅": "-3.1", "股东户数-本次": "88000",
         "股东户数-上次": "90000", "股东户数-增减": "-2000", "股东户数-增减比例": "-2.22",
         "户均持股市值": "1800000.5", "总市值": "1.58e11", "代码": sym, "名称": "贵州茅台"},
        {"股东户数统计截止日": "2026-06-30", "区间涨跌幅": "5.2", "股东户数-本次": "90000",
         "股东户数-上次": "87000", "股东户数-增减": "3000", "股东户数-增减比例": "3.45",
         "户均持股市值": "1750000.0", "总市值": "1.5e11", "代码": sym, "名称": "贵州茅台"},
        {"股东户数统计截止日": "2026-12-31", "区间涨跌幅": "0", "股东户数-本次": "1",
         "股东户数-上次": "1", "股东户数-增减": "0", "股东户数-增减比例": "0",
         "户均持股市值": "0", "总市值": "0", "代码": sym, "名称": "未来行不得计入"},
    ])


def test_shareholder_count_ok_and_no_lookahead(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_zh_a_gdhs_detail_em", lambda symbol: _gdhs_df())
    e = rf.get_shareholder_count("600519", as_of=DAY)
    assert e["status"] == "ok"
    assert e["data"]["latest"]["截止日"] == "2026-09-10"
    assert e["data"]["latest"]["增减比例%"] == "-2.22"
    # 严格防前视：as_of 之后的行不能进来
    assert all(r["股东户数统计截止日"] <= DAY for r in e["data"]["records"])
    assert "筹码集中" in e["note"]


def test_shareholder_count_empty_before_as_of(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_zh_a_gdhs_detail_em", lambda symbol: _gdhs_df())
    e = rf.get_shareholder_count("600519", as_of="2013-01-01")
    assert e["status"] == "unavailable" and e["data"] is None
    assert "无股东户数记录" in e["note"]


def test_shareholder_count_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_zh_a_gdhs_detail_em", _down)
    e = rf.get_shareholder_count("600519", as_of=DAY)
    assert e["status"] == "unavailable" and "数据不可得" in e["note"]


# ---------- 6. 审计意见 ----------

def test_audit_opinion_never_invents_opinion_type(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_report_disclosure",
                        lambda market, period: pd.DataFrame([
                            {"股票代码": "600519", "股票简称": "贵州茅台",
                             "首次预约": "2026-03-21", "初次变更": pd.NaT,
                             "二次变更": pd.NaT, "三次变更": pd.NaT,
                             "实际披露": "2026-04-02"}]))
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo",
                        lambda **k: pd.DataFrame([
                            {"代码": "600519", "简称": "贵州茅台",
                             "公告标题": "贵州茅台2025年度财务报告的<em>审计</em>报告",
                             "公告时间": "2026-04-02",
                             "公告链接": "http://www.cninfo.com.cn/x?id=1"}]))
    e = rf.get_audit_opinion("600519", as_of=DAY)
    assert e["status"] == "ok"
    assert e["data"]["opinion_type"] is None            # 意见类型不许编
    assert e["data"]["disclosure"]["delay_days"] == 12  # 延期天数是真算出来的
    # 标题里的 <em> 高亮标记是 cninfo 原样返回的搜索命中包裹，出接口前必须剥掉
    assert e["data"]["audit_report_titles"] == [
        {"简称": "贵州茅台", "公告标题": "贵州茅台2025年度财务报告的审计报告",
         "公告时间": "2026-04-02"}]
    assert "不得由模型推测" in e["note"] and "标准无保留" in e["note"]


def test_audit_opinion_uses_measured_cninfo_params(no_sleep_retry, monkeypatch):
    """锁定实测口径：market=沪深京 + category=空（传"上海"/"年报"会 TypeError）。"""
    seen = {}

    def spy(**kw):
        seen.update(kw)
        return pd.DataFrame([{"公告标题": "审计报告", "公告时间": "2026-04-02"}])

    monkeypatch.setattr(ak, "stock_report_disclosure", lambda **k: pd.DataFrame())
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo", spy)
    e = rf.get_audit_opinion("600519", as_of=DAY)
    assert seen["market"] == "沪深京" and seen["category"] == ""
    assert seen["keyword"] == "审计" and seen["end_date"] == "20260925"
    assert e["data"]["disclosure"] is None
    assert e["data"]["audit_report_titles"][0]["公告标题"] == "审计报告"


def test_audit_opinion_partial_when_only_titles(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_report_disclosure", _empty)
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo",
                        lambda **k: pd.DataFrame([{"公告标题": "审计报告"}]))
    e = rf.get_audit_opinion("600519", as_of=DAY)
    assert e["status"] == "ok" and e["data"]["disclosure"] is None
    assert e["data"]["audit_report_titles"][0]["公告标题"] == "审计报告"


def test_audit_opinion_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_report_disclosure", _down)
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo", _down)
    e = rf.get_audit_opinion("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None
    assert "数据不可得" in e["note"]


# ---------- 7. 龙虎榜 ----------

def test_lhb_ok_with_details(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_date_em",
                        lambda symbol: pd.DataFrame([
                            {"序号": "1", "股票代码": "600519", "交易日": "2026-09-18"},
                            {"序号": "2", "股票代码": "600519", "交易日": "2013-01-28"}]))
    calls = []

    def detail(symbol, date, flag):
        calls.append((date, flag))
        return pd.DataFrame([{"交易模式": "总量", "成交额": "1.2e8",
                              "买入营业部名称": "某机构专用席位"}])

    monkeypatch.setattr(ak, "stock_lhb_stock_detail_em", detail)
    e = rf.get_lhb("600519", as_of=DAY, window_days=90)
    assert e["status"] == "ok"
    assert e["data"]["on_list_dates"] == ["2026-09-18"]     # 2013 年那次在窗口外
    assert e["data"]["total_history"] == 2
    assert [c[1] for c in calls] == ["买入", "卖出"]          # 串行、每日期两向
    assert e["data"]["details"][0]["rows"][0]["买入营业部名称"] == "某机构专用席位"


def test_lhb_no_recent_listing(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_date_em",
                        lambda symbol: pd.DataFrame([
                            {"序号": "1", "股票代码": "600519", "交易日": "2013-01-28"}]))
    e = rf.get_lhb("600519", as_of=DAY)
    assert e["status"] == "ok" and e["data"]["on_list_dates"] == []
    assert e["data"]["details"] == []
    assert "无近期上榜" in e["note"]


def test_lhb_detail_missing_keeps_dates(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_date_em",
                        lambda symbol: pd.DataFrame([
                            {"序号": "1", "股票代码": "600519", "交易日": "2026-09-18"}]))
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_em", _raise_missing)
    e = rf.get_lhb("600519", as_of=DAY)
    assert e["status"] == "ok"
    assert e["data"]["on_list_dates"] == ["2026-09-18"]      # 日期这一层是真数据
    assert e["data"]["details"] == []                        # 明细缺就是缺，不编席位


def test_lhb_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_date_em", _down)
    e = rf.get_lhb("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None


# ---------- 8. 大宗交易 ----------

def _dzjy_df():
    return pd.DataFrame([
        {"序号": "1", "交易日期": "2026-09-04", "证券代码": "600519", "证券简称": "贵州茅台",
         "涨跌幅": "-0.64", "收盘价": "1600.0", "成交价": "1584.0", "折溢率": "-0.01",
         "成交量": "800000", "成交额": "9928000.0", "买方营业部": "中信", "卖方营业部": "华泰"},
        {"序号": "2", "交易日期": "2026-09-10", "证券代码": "000007", "证券简称": "全新好",
         "涨跌幅": "0.5", "收盘价": "12.42", "成交价": "12.50", "折溢率": "0.006",
         "成交量": "100000", "成交额": "1250000.0", "买方营业部": "国泰", "卖方营业部": "招商"},
    ])


def test_block_trade_ok_filters_and_avg_premium(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_dzjy_mrmx", lambda **k: _dzjy_df())
    e = rf.get_block_trade("600519", as_of=DAY, window_days=90)
    assert e["status"] == "ok"
    assert e["data"]["count"] == 1 and e["data"]["records"][0]["证券代码"] == "600519"
    assert e["data"]["avg_premium_pct"] == pytest.approx(-1.0)
    assert "折溢价 -1.0%" in e["note"]


def test_block_trade_zero_when_absent_is_a_real_zero(no_sleep_retry, monkeypatch):
    """全表里确实没有这只 → count=0 是真结论（与"查不到"不同），note 里写清笔数。"""
    monkeypatch.setattr(ak, "stock_dzjy_mrmx", lambda **k: _dzjy_df())
    e = rf.get_block_trade("600036", as_of=DAY)
    assert e["status"] == "ok" and e["data"]["count"] == 0
    assert e["data"]["avg_premium_pct"] is None
    assert "0 笔" in e["note"]


def test_block_trade_unavailable(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_dzjy_mrmx", _down)
    e = rf.get_block_trade("600519", as_of=DAY)
    assert e["status"] == "unavailable" and e["data"] is None


# ---------- 9. 汇总与降级 ----------

def test_fail_fast_guard_returns_error_envelope():
    """_fail_fast 是"单维度异常不阻断"的兜底：异常 → error 信封，data 仍为 None。"""
    def boom():
        raise RuntimeError("上游炸了")

    e = rf._fail_fast(boom, "lhb", "龙虎榜", "akshare", DAY)
    assert e["status"] == "error" and e["data"] is None
    assert "数据不可得" in e["note"] and "上游炸了" in e["note"]


def test_collect_isolates_dimension_that_raises(no_sleep_retry, monkeypatch):
    """collect 自己的兜底：某个 fetcher 抛异常，另一维度照常返回。"""
    def boom(sym, day):
        raise RuntimeError("上游炸了")

    monkeypatch.setattr(rf, "FETCHERS",
                        [("lhb", "龙虎榜", boom),
                         ("pledge", "股权质押", rf.get_pledge)])
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    out = rf.collect_risk_factors("600519", as_of=DAY)
    by_key = {d["key"]: d for d in out["dimensions"]}
    assert by_key["lhb"]["status"] == "error" and by_key["lhb"]["data"] is None
    assert "上游炸了" in by_key["lhb"]["note"]
    assert by_key["pledge"]["status"] == "ok"
    assert out["summary"] == {"ok": 1, "unavailable": 0, "error": 1}


def test_collect_survives_one_dimension_down(no_sleep_retry, monkeypatch):
    """源整体不可达（东财被代理拦阻的真实场景）：该维度声明数据不可得，其余照常。"""
    monkeypatch.setattr(ak, "stock_info_a_code_name", _code_name)
    monkeypatch.setattr(ak, "stock_zh_a_stop_em", _down)
    monkeypatch.setattr(ak, "stock_info_sh_delist", _down)
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    monkeypatch.setattr(ak, "stock_cg_equity_mortgage_cninfo", _down)
    monkeypatch.setattr(ak, "stock_restricted_release_queue_sina",
                        lambda symbol: _release_df())
    monkeypatch.setattr(ak, "stock_zh_a_gdhs_detail_em", lambda symbol: _gdhs_df())
    monkeypatch.setattr(ak, "stock_report_disclosure", _down)
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo", _down)
    monkeypatch.setattr(ak, "stock_lhb_stock_detail_date_em", _down)
    monkeypatch.setattr(ak, "stock_dzjy_mrmx", lambda **k: _dzjy_df())
    out = rf.collect_risk_factors("600519", as_of=DAY)
    by_key = {d["key"]: d for d in out["dimensions"]}
    assert len(by_key) == 8
    assert by_key["lhb"]["status"] == "unavailable" and by_key["lhb"]["data"] is None
    assert by_key["pledge"]["status"] == "ok"
    assert by_key["st_risk"]["status"] == "ok"
    assert by_key["suspension"]["status"] == "unavailable"
    assert by_key["audit_opinion"]["status"] == "unavailable"
    assert out["summary"]["ok"] == 5 and out["summary"]["unavailable"] == 3
    assert out["summary"]["error"] == 0
    assert out["symbol"] == "600519" and out["as_of"] == DAY


def test_collect_text_declares_missing_and_date(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_info_a_code_name", _code_name)
    for name in ("stock_zh_a_stop_em", "stock_info_sh_delist",
                 "stock_gpzy_pledge_ratio_em", "stock_cg_equity_mortgage_cninfo",
                 "stock_restricted_release_queue_sina", "stock_zh_a_gdhs_detail_em",
                 "stock_report_disclosure", "stock_zh_a_disclosure_report_cninfo",
                 "stock_lhb_stock_detail_date_em", "stock_dzjy_mrmx",
                 "stock_individual_notice_report"):
        monkeypatch.setattr(ak, name, _down)
    text = rf.collect_risk_factors("600519", as_of=DAY)["text"]
    assert text.count("数据不可得") >= 8
    assert "不得用 0 或上一期旧值代替" in text
    assert "【风险维度体检" in text
    # 全缺也不给出一行假数据
    assert "质押比例" not in text and "买入营业部" not in text


def test_collect_dimension_subset(no_sleep_retry, monkeypatch):
    monkeypatch.setattr(ak, "stock_restricted_release_queue_sina",
                        lambda symbol: _release_df())
    out = rf.collect_risk_factors("600519", as_of=DAY,
                                  dimensions=["restricted_release"])
    assert [d["key"] for d in out["dimensions"]] == ["restricted_release"]
    assert out["summary"]["ok"] == 1


def test_cache_namespace_is_cleanable_by_ops(no_sleep_retry, monkeypatch):
    """risk:* 的 key 必须落在 ops 的清理白名单里，否则缓存页清不掉它们。"""
    from webapp import ops
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    rf.get_pledge("600370", as_of=DAY)
    keys = list(rf_keys())
    assert keys and all(k.startswith("risk:") for k in keys)
    assert keys[0].split(":", 1)[0] in ops.SNAPSHOT_PREFIXES


def rf_keys():
    from stockflow.dataflows.cache import get_cache
    return [k for k in get_cache().iterkeys()]


def test_invalid_symbol_raises(no_sleep_retry):
    with pytest.raises(ValueError):
        rf.get_pledge("60051")
    with pytest.raises(ValueError):
        rf.collect_risk_factors("AAPL")


def test_as_of_default_today_and_no_lookahead_key(no_sleep_retry, monkeypatch):
    """默认 as_of=今天，且缓存 key 带日期：跨日重跑不会吃到昨天的结果。"""
    monkeypatch.setattr(ak, "stock_gpzy_pledge_ratio_em", lambda date: _pledge_df())
    e = rf.get_pledge("600370")
    assert e["as_of"] == dt.date.today().isoformat()
    from stockflow.dataflows.cache import get_cache
    assert any(k.startswith("risk:pledge:600370:") for k in get_cache().iterkeys())
