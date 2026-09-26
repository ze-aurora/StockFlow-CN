"""八大风险维度取数（全部走 akshare 免费接口，零余额也能跑）。

维度：停牌、ST/退市风险、股权质押、限售解禁、股东户数变化、审计意见、
      龙虎榜、大宗交易。

诚实口径（沿用已落地的"缺数必须声明/不编造/写数据日期"条款，改动前必读）：
- 每个维度返回统一信封（envelope），status 只有三种：
    ok          取到了可判读的数据（含"名单里确实没有这只"这种确证性阴性，
                必须在 note 里写清"能证明什么、不能证明什么"）
    unavailable 接口不可达/返回空/字段缺失 → data 为 None，note 写明"数据不可得"
                与原因；**绝不用 0、空列表或上一期旧值冒充**
    error       取数过程抛异常（含 akshare 改名）→ 同样 data=None，note 带异常摘要
- 单维度失败只影响该维度：collect_risk_factors 逐维度 try/except，整条链不断。
- 接口名逐个实测存在于 akshare 1.18.94 后才写进来（test_risk_factors.py 里有
  hasattr 回归测试兜底）。东财 push2 域在被本机代理拦阻时会走 unavailable 分支，
  这不是 bug，报告里会如实写"数据不可得"。

并发纪律：东财/akshare 限流教训在前，collect 的线程池上限 _MAX_WORKERS=2
（工单允许 ≤4，这里取更保守值），且每个维度内部的多次请求一律串行。

缓存：走 stockflow.dataflows.cache.cached()，key 前缀 risk:<维度>:<代码>，
     由 webapp/ops.py 的 SNAPSHOT_PREFIXES 白名单管辖（可被 /api/cache/cleanup 清）。
"""

from __future__ import annotations

import datetime as dt
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional

import pandas as pd

from stockflow.dataflows.cache import cached

logger = logging.getLogger("stockflow")

STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"
STATUS_ERROR = "error"
UNAVAILABLE_TEXT = "数据不可得"

# 工单允许 ≤4 并发，实测东财限流后取更保守的 2
_MAX_WORKERS = 2
_MAX_RETRIES = 2


def _ak():
    """惰性取 akshare（测试用 monkeypatch.setattr(ak, ...) 打桩接口）。"""
    import akshare as ak
    return ak


def _norm_symbol(symbol: str) -> str:
    from stockflow.dataflows.akshare_source import _norm_symbol as _n
    return _n(symbol)


def _today() -> str:
    return dt.date.today().isoformat()


def _compact(date_iso: str) -> str:
    return str(date_iso).replace("-", "")


def _code_of(value) -> str:
    """各种数据源的代码列（600519 / 600519.SH / '600519 '）统一成 6 位。"""
    s = str(value).strip().lower()
    for p in ("sh", "sz", "bj"):
        if s.startswith(p):
            s = s[len(p):]
    return s.split(".")[0].zfill(6)


def _col(df: pd.DataFrame, *names):
    """按候选列名取列（akshare 各源列名不统一），取不到返回 None。"""
    for n in names:
        if n in df.columns:
            return df[n]
    return None


def _rows(df: pd.DataFrame, limit: int = 20) -> list:
    """DataFrame → 可 JSON 序列化的记录列表（NaN → None，不伪装成 0）。"""
    out = []
    for rec in df.head(limit).to_dict("records"):
        out.append({str(k): (None if pd.isna(v) else str(v)) for k, v in rec.items()})
    return out


def _envelope(key: str, title: str, source: str, status: str,
              data=None, note: str = "", as_of: Optional[str] = None) -> dict:
    return {"key": key, "dimension": title, "source": source, "status": status,
            "as_of": as_of or _today(), "data": data, "note": note}


def _fail_fast(fn: Callable[[], dict], key: str, title: str, source: str,
               as_of: str) -> dict:
    """单维度异常 → error 信封，不往上抛（工单：单维度失败不阻断整条链）。"""
    try:
        return fn()
    except Exception as exc:                      # noqa: BLE001 —— 必须兜住所有源异常
        logger.warning("风险维度 %s 取数失败: %s", key, str(exc)[:120])
        return _envelope(key, title, source, STATUS_ERROR, as_of=as_of,
                         note=f"{UNAVAILABLE_TEXT}：取数异常 "
                              f"{type(exc).__name__}: {str(exc)[:80]}")


def _retry(fn: Callable[[], Optional[pd.DataFrame]]):
    """网络抖动/限流重试（默认 2 次，间隔 1s）；仍失败返回 None。"""
    import time
    for attempt in range(_MAX_RETRIES):
        try:
            df = fn()
            if df is not None and len(df):
                return df
        except Exception as exc:                  # noqa: BLE001
            logger.debug("风险维度接口重试 %s: %s", type(exc).__name__, str(exc)[:80])
        if attempt < _MAX_RETRIES - 1:
            time.sleep(1.0)
    return None


# ---------- 1. 停牌 ----------

SUSPENSION_SOURCE = "akshare.stock_zh_a_stop_em / stock_info_sh_delist"


def get_suspension(symbol: str, as_of: Optional[str] = None,
                   cache_ttl: int = 1800) -> dict:
    """停牌与暂停上市：东财停复牌清单优先，回落上交所暂停上市/退市名单。

    两条源都不可达时返回 unavailable——日内临时停牌状态查不到就是查不到，
    不许写"未停牌"。
    """
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_zh_a_stop_em())
        if df is not None:
            codes = _col(df, "代码", "股票代码")
            if codes is not None:
                hit = df[codes.map(_code_of) == sym]
                return _envelope("suspension", "停牌", "akshare.stock_zh_a_stop_em",
                                 STATUS_OK, as_of=day,
                                 data={"suspended": bool(len(hit)),
                                       "records": _rows(hit, 5)},
                                 note="东财停复牌清单：命中即在停牌/曾停牌，"
                                      "未命中表示该清单当前无此股的停牌记录")
        # 回落：交易所暂停上市/退市名单（只覆盖上交所，且是"暂停上市"级别）
        df = _retry(lambda: ak.stock_info_sh_delist(symbol="全部"))
        if df is not None and sym.startswith(("6", "9")):
            codes = _col(df, "公司代码", "股票代码")
            if codes is not None:
                hit = df[codes.map(_code_of) == sym]
                return _envelope("suspension", "停牌", "akshare.stock_info_sh_delist",
                                 STATUS_OK, as_of=day,
                                 data={"suspended": False, "in_delist_list": bool(len(hit)),
                                       "records": _rows(hit, 5)},
                                 note="口径较宽：上交所暂停上市/退市名单**不含**日内临时停牌，"
                                      "只能证明该股未被暂停上市/退市")
        return _envelope("suspension", "停牌", SUSPENSION_SOURCE, STATUS_UNAVAILABLE,
                         as_of=day,
                         note=f"{UNAVAILABLE_TEXT}：东财停复牌清单不可达（多为代理/限流），"
                              "上交所名单也未覆盖该股所在交易所，停牌状态不作判断")

    return cached(f"risk:suspension:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "suspension", "停牌",
                                     SUSPENSION_SOURCE, day))


# ---------- 2. ST / 退市风险 ----------

ST_SOURCE = "akshare.stock_info_a_code_name + stock_info_sh_delist"


def get_st_risk(symbol: str, as_of: Optional[str] = None,
                cache_ttl: int = 6 * 3600) -> dict:
    """ST/*ST/退市标识：全市场代码-名称表里股名自带（确定性最高），
    再叠加交易所暂停上市/退市名单与"风险提示"公告（补充证据）。
    """
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_info_a_code_name())
        if df is None:
            return _envelope("st_risk", "ST/退市风险", "akshare.stock_info_a_code_name",
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：全市场代码名称表不可达")
        codes = _col(df, "code", "代码", "股票代码")
        names = _col(df, "name", "名称", "股票简称")
        if codes is None or names is None:
            return _envelope("st_risk", "ST/退市风险", "akshare.stock_info_a_code_name",
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：代码名称表列名变化，无法定位名称列")
        hit = df[codes.map(_code_of) == sym]
        if not len(hit):
            return _envelope("st_risk", "ST/退市风险", "akshare.stock_info_a_code_name",
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：全市场表中查无 {sym}（可能已退市或代码有误）")
        name = str(hit.iloc[0][names.name])
        flagged = name.startswith(("*ST", "ST")) or "退" in name
        data = {"name": name, "st_flag": flagged, "delist_list": None}
        note = f"股票简称 {name}：{'带 ST/退市标识' if flagged else '当前无 ST/退市标识'}"
        # 补充证据（各自可缺，缺了不改变上面的确定性结论）
        try:
            dl = ak.stock_info_sh_delist(symbol="全部")
            dc = _col(dl, "公司代码", "股票代码")
            if dc is not None:
                data["delist_list"] = bool(len(dl[dc.map(_code_of) == sym]))
                if data["delist_list"]:
                    note += "；已列入上交所暂停上市/退市名单"
        except Exception:                         # noqa: BLE001
            data["delist_list"] = None
        try:
            nr = ak.stock_individual_notice_report(security=sym, symbol="风险提示",
                                                   begin_date=_compact(day)[:6] + "0101",
                                                   end_date=_compact(day))
            data["risk_notice_titles"] = _rows(nr, 5) if nr is not None and len(nr) else []
            if data["risk_notice_titles"]:
                note += f"；近一年风险提示公告 {len(data['risk_notice_titles'])} 条起"
        except Exception:                         # noqa: BLE001
            data["risk_notice_titles"] = None
        return _envelope("st_risk", "ST/退市风险", ST_SOURCE, STATUS_OK,
                         as_of=day, data=data, note=note)

    return cached(f"risk:st_risk:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "st_risk", "ST/退市风险", ST_SOURCE, day))


# ---------- 3. 股权质押 ----------

PLEDGE_SOURCE = "akshare.stock_gpzy_pledge_ratio_em + stock_cg_equity_mortgage_cninfo"


def _recent_fridays(day_iso: str, count: int = 3) -> list:
    d = dt.date.fromisoformat(day_iso)
    d -= dt.timedelta(days=(d.weekday() - 4) % 7)       # 回退到最近的周五（含当天）
    return [(d - dt.timedelta(days=7 * i)).strftime("%Y%m%d") for i in range(count)]


def _half_year_ends(day_iso: str) -> list:
    y = dt.date.fromisoformat(day_iso).year
    cand = [f"{y - 1}0630", f"{y}0630", f"{y - 1}1231", f"{y}1231"]
    return [c for c in cand if c <= _compact(day_iso)][-2:]


def get_pledge(symbol: str, as_of: Optional[str] = None,
               cache_ttl: int = 12 * 3600) -> dict:
    """股权质押：东财周度质押比例榜（在榜=有质押，比例即风险刻度），
    回落巨潮质押公告（累计质押占总股本比例）。
    """
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        for date in _recent_fridays(day):
            df = _retry(lambda d=date: ak.stock_gpzy_pledge_ratio_em(date=d))
            if df is None:
                continue
            codes = _col(df, "股票代码", "代码")
            if codes is None:
                continue
            hit = df[codes.map(_code_of) == sym]
            ratio = None
            if len(hit):
                rc = _col(hit, "质押比例")
                ratio = float(rc.iloc[0]) if rc is not None else None
            return _envelope("pledge", "股权质押", "akshare.stock_gpzy_pledge_ratio_em",
                             STATUS_OK, as_of=day,
                             data={"period": date, "pledged": bool(len(hit)),
                                   "pledge_ratio_pct": ratio,
                                   "records": _rows(hit, 3)},
                             note=f"截至 {date} 的周度质押榜：{'在榜' if len(hit) else '不在榜'}"
                                  "（不在榜仅表示该期无质押比例披露记录，不等于绝对无质押）")
        # 回落：巨潮质押公告（按半年统计日）
        for date in _half_year_ends(day):
            df = _retry(lambda d=date: ak.stock_cg_equity_mortgage_cninfo(date=d))
            if df is None:
                continue
            codes = _col(df, "股票代码", "证券代码")
            if codes is None:
                continue
            hit = df[codes.map(_code_of) == sym]
            return _envelope("pledge", "股权质押", "akshare.stock_cg_equity_mortgage_cninfo",
                             STATUS_OK, as_of=day,
                             data={"period": date, "pledged": bool(len(hit)),
                                   "pledge_ratio_pct": None, "records": _rows(hit, 5)},
                             note=f"巨潮 {date} 质押公告：{'有披露' if len(hit) else '无披露记录'}"
                                  "（口径为公告条目，非全市场质押比例排名）")
        return _envelope("pledge", "股权质押", PLEDGE_SOURCE, STATUS_UNAVAILABLE,
                         as_of=day,
                         note=f"{UNAVAILABLE_TEXT}：东财周度质押榜与巨潮质押公告均未返回数据，"
                              "质押风险本节不作判断（不得以 0 代替）")

    return cached(f"risk:pledge:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "pledge", "股权质押", PLEDGE_SOURCE, day))


# ---------- 4. 限售解禁 ----------

RELEASE_SOURCE = "akshare.stock_restricted_release_queue_sina"


def get_restricted_release(symbol: str, as_of: Optional[str] = None,
                           window_days: int = 180, cache_ttl: int = 12 * 3600) -> dict:
    """限售解禁：新浪解禁队列，给出未来 window_days 天内的批次与最近一次已解禁。"""
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_restricted_release_queue_sina(symbol=sym))
        if df is None:
            return _envelope("restricted_release", "限售解禁", RELEASE_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：新浪解禁队列无返回（新股或源不可达），"
                                  "解禁压力不作判断")
        dcol = _col(df, "解禁日期")
        if dcol is None:
            return _envelope("restricted_release", "限售解禁", RELEASE_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：解禁表列名变化，无法定位解禁日期列")
        dated = df.assign(_d=pd.to_datetime(dcol, errors="coerce")).dropna(subset=["_d"])
        day_ts = pd.Timestamp(day)
        horizon = day_ts + pd.Timedelta(days=window_days)
        upcoming = dated[(dated["_d"] >= day_ts) & (dated["_d"] <= horizon)]
        past = dated[dated["_d"] < day_ts].sort_values("_d", ascending=False)
        return _envelope("restricted_release", "限售解禁", RELEASE_SOURCE, STATUS_OK,
                         as_of=day,
                         data={"upcoming_count": int(len(upcoming)),
                               "upcoming": _rows(upcoming, 10),
                               "last_released": _rows(past.head(1), 1),
                               "window_days": window_days},
                         note=f"未来 {window_days} 天解禁批次 {len(upcoming)} 起"
                              "（数量单位以接口原样为准：解禁数量=万股、市值=亿元）")

    return cached(f"risk:restricted_release:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "restricted_release", "限售解禁",
                                     RELEASE_SOURCE, day))


# ---------- 5. 股东户数变化 ----------

GDHS_SOURCE = "akshare.stock_zh_a_gdhs_detail_em"


def get_shareholder_count(symbol: str, as_of: Optional[str] = None,
                          periods: int = 4, cache_ttl: int = 12 * 3600) -> dict:
    """股东户数变化：户数减少=筹码集中，户数激增=分散/接盘。"""
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_zh_a_gdhs_detail_em(symbol=sym))
        if df is None:
            return _envelope("shareholder_count", "股东户数变化", GDHS_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：东财股东户数明细无返回，不作判断")
        dcol = _col(df, "股东户数统计截止日", "统计截止日")
        if dcol is None:
            return _envelope("shareholder_count", "股东户数变化", GDHS_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：股东户数表列名变化，无法定位截止日列")
        dated = df.assign(_d=pd.to_datetime(dcol, errors="coerce")).dropna(subset=["_d"])
        dated = dated[dated["_d"] <= pd.Timestamp(day)].sort_values("_d", ascending=False)
        if not len(dated):
            return _envelope("shareholder_count", "股东户数变化", GDHS_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：{day} 及之前无股东户数记录")
        recent = dated.head(periods)
        first = recent.iloc[0]
        return _envelope("shareholder_count", "股东户数变化", GDHS_SOURCE, STATUS_OK,
                         as_of=day,
                         data={"latest": {
                             "截止日": str(first.get("股东户数统计截止日")),
                             "股东户数": str(first.get("股东户数-本次")),
                             "增减比例%": str(first.get("股东户数-增减比例")),
                             "户均持股市值": str(first.get("户均持股市值"))},
                             "records": _rows(recent, periods)},
                         note=f"最近 {len(recent)} 期股东户数（按截止日倒序）；"
                              "增减比例为负=筹码集中，为正=持股分散")

    return cached(f"risk:shareholder_count:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "shareholder_count", "股东户数变化",
                                     GDHS_SOURCE, day))


# ---------- 6. 审计意见 ----------

AUDIT_SOURCE = "akshare.stock_report_disclosure + stock_zh_a_disclosure_report_cninfo"


def _latest_annual_period(day_iso: str) -> str:
    y = dt.date.fromisoformat(day_iso).year
    return f"{y - 1}年报"


def get_audit_opinion(symbol: str, as_of: Optional[str] = None,
                      cache_ttl: int = 24 * 3600) -> dict:
    """审计意见：akshare 1.18.94 **没有**返回意见类型（标准无保留/保留/否定/无法表示）
    的免费接口，因此本维度只做两件有实据的事：
      a) 定期报告是否按期披露（首次预约 vs 实际披露，延期本身即风险信号）；
      b) 巨潮"审计"类公告标题清单（证明审计报告存在与其披露日期）。
    意见类型固定返回 None 并在 note 里写明不可得——绝不由 LLM 猜一个"标准无保留"。
    """
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        period = _latest_annual_period(day)
        schedule = None
        try:
            df = _retry(lambda: ak.stock_report_disclosure(market="沪深京", period=period))
        except Exception:                         # noqa: BLE001
            df = None
        if df is not None:
            codes = _col(df, "股票代码", "代码")
            if codes is not None:
                hit = df[codes.map(_code_of) == sym]
                if len(hit):
                    r = hit.iloc[0].to_dict()
                    booked, actual = r.get("首次预约"), r.get("实际披露")
                    schedule = {"period": period,
                                "booked": None if pd.isna(booked) else str(booked),
                                "actual": None if pd.isna(actual) else str(actual)}
                    if schedule["actual"] and schedule["booked"]:
                        delay = (pd.Timestamp(schedule["actual"])
                                 - pd.Timestamp(schedule["booked"])).days
                        schedule["delay_days"] = delay if delay > 0 else 0
        titles = None
        try:
            # 实测（akshare 1.18.94）：market 传"上海"会让 cninfo 返回结构对不上而抛
            # TypeError，只有 market="沪深京" + category="" 可用（2026-09-26 探针）。
            cn = ak.stock_zh_a_disclosure_report_cninfo(
                symbol=sym, market="沪深京", keyword="审计", category="",
                start_date=_compact(day)[:4] + "0101", end_date=_compact(day))
            if cn is not None and len(cn):
                keep = [c for c in ("简称", "公告标题", "公告时间") if c in cn.columns]
                titles = [{k: str(v).replace("<em>", "").replace("</em>", "")
                           for k, v in rec.items()}
                          for rec in cn[keep].head(8).to_dict("records")]
        except Exception:                         # noqa: BLE001
            titles = None
        if schedule is None and not titles:
            return _envelope("audit_opinion", "审计意见", AUDIT_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：定期报告披露时间表与巨潮审计公告均无返回")
        note = (f"意见类型（标准无保留/保留/否定/无法表示）{UNAVAILABLE_TEXT}"
                "——akshare 1.18.94 无对应免费接口，本项不得由模型推测；"
                "此处只提供披露时点与审计报告公告清单作为间接证据")
        return _envelope("audit_opinion", "审计意见", AUDIT_SOURCE, STATUS_OK,
                         as_of=day, data={"disclosure": schedule,
                                          "audit_report_titles": titles,
                                          "opinion_type": None},
                         note=note)

    return cached(f"risk:audit_opinion:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "audit_opinion", "审计意见",
                                     AUDIT_SOURCE, day))


# ---------- 7. 龙虎榜 ----------

LHB_SOURCE = "akshare.stock_lhb_stock_detail_date_em + stock_lhb_stock_detail_em"


def get_lhb(symbol: str, as_of: Optional[str] = None, window_days: int = 90,
            cache_ttl: int = 6 * 3600) -> dict:
    """龙虎榜：先取该股上榜日期清单（单次请求），再对窗口内最近的 ≤2 个日期取买卖席位明细。"""
    sym = _norm_symbol(symbol)
    day = as_of or _today()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_lhb_stock_detail_date_em(symbol=sym))
        if df is None:
            return _envelope("lhb", "龙虎榜", "akshare.stock_lhb_stock_detail_date_em",
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：龙虎榜上榜日期清单无返回")
        dcol = _col(df, "交易日", "日期")
        if dcol is None:
            return _envelope("lhb", "龙虎榜", "akshare.stock_lhb_stock_detail_date_em",
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：龙虎榜日期表列名变化")
        dated = [str(v)[:10] for v in dcol.tolist() if str(v)[:10] <= day]
        dated.sort(reverse=True)
        start = (dt.date.fromisoformat(day) - dt.timedelta(days=window_days)).isoformat()
        recent = [d for d in dated if d >= start]
        detail = []
        for d in recent[:2]:                       # 明细每次一个请求，串行且限量
            try:
                for flag in ("买入", "卖出"):
                    sub = ak.stock_lhb_stock_detail_em(symbol=sym, date=d, flag=flag)
                    if sub is not None and len(sub):
                        detail.append({"date": d, "flag": flag, "rows": _rows(sub, 6)})
            except Exception as exc:              # noqa: BLE001
                logger.debug("龙虎榜明细缺失 %s %s: %s", sym, d, str(exc)[:60])
        return _envelope("lhb", "龙虎榜", LHB_SOURCE, STATUS_OK, as_of=day,
                         data={"window_days": window_days,
                               "on_list_dates": recent,
                               "total_history": len(dated),
                               "details": detail},
                         note=f"近 {window_days} 天龙虎榜上榜 {len(recent)} 次"
                              + ("（明细已取最近 2 个交易日的买卖席位）" if detail
                                 else "；无近期上榜即无席位数据"))

    return cached(f"risk:lhb:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "lhb", "龙虎榜", LHB_SOURCE, day))


# ---------- 8. 大宗交易 ----------

BLOCK_SOURCE = "akshare.stock_dzjy_mrmx"


def get_block_trade(symbol: str, as_of: Optional[str] = None, window_days: int = 90,
                    cache_ttl: int = 6 * 3600) -> dict:
    """大宗交易：东财每日明细全表按代码过滤（折溢价率是核心信号）。"""
    sym = _norm_symbol(symbol)
    day = as_of or _today()
    start = (dt.date.fromisoformat(day) - dt.timedelta(days=window_days)).isoformat()

    def fetch() -> dict:
        ak = _ak()
        df = _retry(lambda: ak.stock_dzjy_mrmx(symbol="A股", start_date=_compact(start),
                                               end_date=_compact(day)))
        if df is None:
            return _envelope("block_trade", "大宗交易", BLOCK_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：大宗交易明细无返回（源不可达或区间无数据）")
        codes = _col(df, "证券代码", "股票代码")
        if codes is None:
            return _envelope("block_trade", "大宗交易", BLOCK_SOURCE,
                             STATUS_UNAVAILABLE, as_of=day,
                             note=f"{UNAVAILABLE_TEXT}：大宗交易表列名变化")
        hit = df[codes.map(_code_of) == sym]
        dcol = _col(hit, "交易日期")
        if dcol is not None and len(hit):
            hit = hit.assign(_d=pd.to_datetime(dcol, errors="coerce"))
            hit = hit.sort_values("_d", ascending=False).drop(columns=["_d"])
        premium = _col(hit, "折溢率")
        avg_premium = None
        if premium is not None and len(premium):
            vals = pd.to_numeric(premium, errors="coerce").dropna()
            if len(vals):
                avg_premium = round(float(vals.mean()) * 100, 2)   # → 百分比
        return _envelope("block_trade", "大宗交易", BLOCK_SOURCE, STATUS_OK, as_of=day,
                         data={"window_days": window_days, "count": int(len(hit)),
                               "avg_premium_pct": avg_premium,
                               "records": _rows(hit, 10)},
                         note=f"近 {window_days} 天大宗交易 {len(hit)} 笔"
                              + (f"，平均折溢价 {avg_premium}%" if avg_premium is not None
                                 else "") + "（折价成交常被视为抛压信号）")

    return cached(f"risk:block_trade:{sym}:{day}", cache_ttl,
                  lambda: _fail_fast(fetch, "block_trade", "大宗交易", BLOCK_SOURCE, day))


FETCHERS: list[tuple[str, str, Callable]] = [
    ("suspension", "停牌", get_suspension),
    ("st_risk", "ST/退市风险", get_st_risk),
    ("pledge", "股权质押", get_pledge),
    ("restricted_release", "限售解禁", get_restricted_release),
    ("shareholder_count", "股东户数变化", get_shareholder_count),
    ("audit_opinion", "审计意见", get_audit_opinion),
    ("lhb", "龙虎榜", get_lhb),
    ("block_trade", "大宗交易", get_block_trade),
]


def collect_risk_factors(symbol: str, as_of: Optional[str] = None,
                         dimensions: Optional[list] = None) -> dict:
    """8 维度并发体检（线程上限 _MAX_WORKERS=2）；任何维度异常都不影响其它维度。"""
    sym = _norm_symbol(symbol)
    day = as_of or _today()
    wanted = [f for f in FETCHERS if dimensions is None or f[0] in dimensions]
    results: dict = {}
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futures = {pool.submit(fn, sym, day): key for key, _title, fn in wanted}
        for fut in as_completed(futures):
            key = futures[fut]
            try:
                results[key] = fut.result()
            except Exception as exc:              # noqa: BLE001
                title = dict((k, t) for k, t, _ in wanted)[key]
                logger.warning("风险维度 %s 并发取数异常: %s", key, str(exc)[:120])
                results[key] = _envelope(key, title, "akshare", STATUS_ERROR, as_of=day,
                                         note=f"{UNAVAILABLE_TEXT}：并发取数异常 "
                                              f"{type(exc).__name__}: {str(exc)[:80]}")
    ordered = [results[k] for k, _t, _f in wanted if k in results]
    summary = {s: sum(1 for e in ordered if e["status"] == s)
               for s in (STATUS_OK, STATUS_UNAVAILABLE, STATUS_ERROR)}
    return {"symbol": sym, "as_of": day, "dimensions": ordered, "summary": summary,
            "text": format_risk_factors(ordered)}


def format_risk_factors(envelopes: list) -> str:
    """信封 → 供 LLM 引用的中文文本块。缺数维度必须显式声明，不许留白。"""
    lines = ["【风险维度体检（akshare 免费接口，数据日期见各节）】"]
    for e in envelopes:
        head = f"### {e['dimension']}｜状态：{e['status']}"
        if e["status"] != STATUS_OK:
            lines += [head, f"- {e['note']}", ""]
            continue
        lines.append(f"{head}｜来源：{e['source']}｜数据日期：{e['as_of']}")
        data = e.get("data")
        if isinstance(data, dict):
            for k, v in data.items():
                if k == "records" and isinstance(v, list):
                    continue
                if v is None:
                    lines.append(f"- {k}：{UNAVAILABLE_TEXT}")
                else:
                    lines.append(f"- {k}：{v}")
        lines.append(f"- 说明：{e['note']}")
        lines.append("")
    lines.append("（以上标注「数据不可得」的项，分析时不得推测、"
                 "不得用 0 或上一期旧值代替。）")
    return "\n".join(lines).rstrip()
