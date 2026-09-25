"""AKShare 数据接口：行情/技术指标、基本面、新闻 —— 全部格式化为中文字符串供 LLM 使用。

参考原项目 dataflows 的门面模式：接口层负责"拉数据 → 算指标 → 格式化文本"。
AKShare 免费无 key；东财接口需要 UA，akshare 已内置处理，失败时降级为空结果。

网络说明：尊重系统代理设置（部分网络环境下东财接口需经代理访问）。
失败时指数退避重试，最终失败则返回"数据缺失"提示文本，流水线不中断。
"""

import datetime as dt
import math
from typing import Optional

import pandas as pd

from stockflow.dataflows.cache import cached
from stockflow.dataflows.indicators import attach_all_indicators


def _fetch_with_retry(fetch_fn, retries: int = 3, delay: float = 2.0):
    """网络重试包装：AKShare 东财接口偶发断连/限流，指数退避重试后仍失败返回 None。"""
    import time
    last_err = None
    for attempt in range(retries):
        try:
            result = fetch_fn()
            if result is not None:
                return result
            last_err = RuntimeError("数据源返回空结果")
        except Exception as e:  # 网络抖动/限流/代理错误统一走重试
            last_err = e
        if attempt < retries - 1:
            time.sleep(delay * (attempt + 1))
    return None


def _norm_symbol(symbol: str) -> str:
    """600036 / 600036.SH / sh600036 → '600036'；校验 6 位 A 股代码。"""
    s = str(symbol).strip().lower()
    for prefix in ("sh", "sz", "bj"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    s = s.split(".")[0]
    if not (len(s) == 6 and s.isdigit()):
        raise ValueError(f"不是有效的 A 股代码: {symbol!r}（示例: 600036）")
    return s


def _trading_date_range(end_date: str, lookback_days: int) -> tuple[str, str]:
    """处理周末：end 落在周六/周日则回退到周五（参考原项目 get_trading_date_range）。"""
    end = dt.date.fromisoformat(end_date)
    while end.weekday() >= 5:
        end -= dt.timedelta(days=1)
    start = end - dt.timedelta(days=lookback_days)
    return start.isoformat(), end.isoformat()


def _fmt(v) -> str:
    """浮点保留 2 位；空值输出 '-'。"""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "-"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def _safe_last(series) -> Optional[float]:
    """取序列末位的浮点值；缺列/空/NaN/inf 一律返回 None（宁可不给行，也不给 nan）。"""
    if series is None or len(series) == 0:
        return None
    v = pd.to_numeric(series, errors="coerce").iloc[-1]
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _derived_metrics(df: pd.DataFrame) -> dict:
    """预计算提示词要求模型引用的派生列：现价偏离MA20(%) 与 量比(近5日均量/近20日均量)。

    存在意义：分析师提示词一直在问这两个数，但工具只给 MA20 绝对值——等于让模型自己做
    算术（容易算错，还会与它自己写的表格打架）。这里用已拉到的数据算好，零新增请求。
    返回 {"ma20_gap": 百分数, "vol_ratio": 倍数}；缺列、样本不足、分母为 0、NaN/inf
    时对应项为 None，调用方据此整行省略。
    """
    out = {"ma20_gap": None, "vol_ratio": None}
    if df is None or df.empty or "close" not in df.columns:
        return out
    close = pd.to_numeric(df["close"], errors="coerce")
    last_close = _safe_last(close)
    if last_close is not None:
        ma20 = _safe_last(df["MA20"]) if "MA20" in df.columns else None
        if ma20 is None and len(close) >= 20:
            ma20 = _safe_last(close.rolling(20).mean())
        if ma20:  # 0 或 None 都直接跳过（除零保护）
            out["ma20_gap"] = (last_close / ma20 - 1) * 100
    if "volume" in df.columns and len(df) >= 20:
        vol = pd.to_numeric(df["volume"], errors="coerce")
        v5 = float(vol.tail(5).mean(skipna=True))
        v20 = float(vol.tail(20).mean(skipna=True))
        if math.isfinite(v5) and math.isfinite(v20) and v20 > 0:
            out["vol_ratio"] = v5 / v20
    return out


# 东财 stock_value_em 中文列 → 内部键（_valuation_snapshot_lines 与 as_of 过滤都按内部键工作）
_VALUATION_EM_RENAME = {"数据日期": "trade_date", "PE(TTM)": "pe_ttm",
                        "市净率": "pb", "总市值": "total_mv"}


def _normalize_valuation_em(df) -> Optional[pd.DataFrame]:
    """东财估值接口（stock_value_em）适配器：列名归一到内部键，失败显式返回 None。

    单位换算：源侧 总市值 为元，内部约定与展示标签「总市值(亿)」为亿元，此处除 1e8。
    该源无股息率，dv_ttm 列缺失时格式化端整字段省略（属预期，不造数）。
    存在意义（防再次静默失效）：日期列或 PE/PB 任一估值列缺失、全部行日期无效时
    返回 None，让调用方走「估值指标本次未取到」的显式声明路径——PE 列丢了却照给
    PB 这种"半截数据"，和这次静默缺 PE 数月是同一类事故，绝不放行。
    """
    if df is None or getattr(df, "empty", True):
        return None
    out = df.rename(columns={c: _VALUATION_EM_RENAME[c] for c in df.columns
                             if c in _VALUATION_EM_RENAME})
    if "trade_date" not in out.columns or not {"pe_ttm", "pb"} <= set(out.columns):
        return None  # 列名漂移：视为源失败，绝不给下游半截数据
    cols = [c for c in ("trade_date", "pe_ttm", "pb", "dv_ttm", "total_mv") if c in out.columns]
    out = out[cols].copy()
    # 日期统一为 'YYYY-MM-DD' 字符串：as_of 过滤按字符串比较，字典序即时序
    out["trade_date"] = pd.to_datetime(out["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    if "total_mv" in out.columns:
        out["total_mv"] = pd.to_numeric(out["total_mv"], errors="coerce") / 1e8
    for col in ("pe_ttm", "pb"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["trade_date"]).sort_values("trade_date").reset_index(drop=True)
    return out if not out.empty else None


def _valuation_snapshot_lines(val: pd.DataFrame) -> list:
    """估值快照行：必须带上所引那一行的实际 trade_date（分析师提示词要求"引估值写数据日期"，
    不打印日期这条规则就不可执行）。缺列/缺值只省略对应字段，不输出 nan。

    返回 ["快照日期(估值行实际日期)=2026-09-04", "PE_TTM=8.51  PB=0.98 ..."]；
    列都在但值全为 NaN 时返回单行『本次估值字段全部缺失』提示（不给空段，免得模型自行补齐）。
    """
    if val is None or val.empty:
        return []
    last = val.iloc[-1]
    raw_date = last.get("trade_date") if "trade_date" in val.columns else None
    try:
        has_date = raw_date is not None and not pd.isna(raw_date)
    except (TypeError, ValueError):
        has_date = False
    date_txt = str(raw_date)[:10] if has_date else "工具未提供"
    fields = []
    for label, key, suffix in (("PE_TTM", "pe_ttm", ""), ("PB", "pb", ""),
                               ("股息率", "dv_ttm", "%"), ("总市值(亿)", "total_mv", "")):
        raw = last.get(key)
        try:
            v = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v):
            continue
        fields.append(f"{label}={v:.2f}{suffix}")
    if not fields:
        return [f"快照日期({date_txt})：本次估值字段全部缺失，请写明『工具结果未提供』"]
    return [f"快照日期(估值行实际日期)={date_txt}", "  ".join(fields)]


def _fetch_ohlc_tencent(s: str, start: str, end: str, retries: int = 3):
    """腾讯行情备用源（web.ifzq.gtimg.cn，免费无 key，直连可达性好）。

    返回与 akshare stock_zh_a_hist 兼容的 DataFrame（中文列名），失败返回 None。
    s 接受 '600036' 或 'sh600036'（兼容调用方传带前缀代码）。
    """
    import requests

    bare = s[2:] if s[:2].lower() in ("sh", "sz", "bj") else s  # 先剥掉调用方可能带的前缀
    symbol = ("sh" if bare.startswith(("6", "9")) else
              "bj" if bare.startswith(("4", "8")) else "sz") + bare
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
           f"param={symbol},day,{start},{end},640,qfq")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    def pull():
        r = requests.get(url, headers=headers, timeout=20)
        r.raise_for_status()
        payload = r.json()
        node = payload.get("data", {}).get(symbol, {})
        rows = node.get("qfqday") or node.get("day")
        if not rows:
            return None
        # 行格式: [日期, 开, 收, 高, 低, 成交量(手), ...]；部分行尾部带非数字元数据
        records = []

        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            rec = {"日期": row[0], "开盘": _num(row[1]), "收盘": _num(row[2]),
                   "最高": _num(row[3]), "最低": _num(row[4]),
                   "成交量": _num(row[5]),
                   "成交额": _num(row[6]) if len(row) > 6 else None}
            if rec["开盘"] is None or rec["收盘"] is None:
                continue
            records.append(rec)
        df = pd.DataFrame(records)
        return df if not df.empty else None

    return _fetch_with_retry(pull, retries=retries)


def get_market_data(symbol: str, end_date: str, lookback_days: int = 365,
                    cache_ttl: int = 3600) -> str:
    """拉取前复权日线 → 追加技术指标 → 输出近 10 日行情 + 多时间框架 + 背离检测（中文）。

    增强（参考多智能体金融框架提准实践）：
    - 多时间框架分析：1D/5D/20D/60D 四个窗口的趋势对比
    - 量价背离检测：价格新高/新低但成交量萎缩时自动警示
    """
    s = _norm_symbol(symbol)
    start, end = _trading_date_range(end_date, lookback_days)
    key = f"market:{s}:{end}:{lookback_days}"

    def fetch() -> str:
        import akshare as ak  # 延迟导入：无网络/未安装时仅影响本函数

        def pull_eastmoney():
            df = ak.stock_zh_a_hist(symbol=s, period="daily",
                                    start_date=start.replace("-", ""),
                                    end_date=end.replace("-", ""), adjust="qfq")
            if df is None or df.empty:
                return None
            return df

        df = _fetch_with_retry(pull_eastmoney, retries=2)
        source_tag = "东方财富"
        if df is None:
            # 备用源：腾讯行情（部分网络环境东财接口被阻断，腾讯直连可达）
            try:
                df = _fetch_ohlc_tencent(s, start, end)
                source_tag = "腾讯行情"
            except Exception:
                df = None
        if df is None:
            return ("股票 {s} 行情数据暂时无法获取（东财与腾讯数据源均连接失败，"
                    "请检查网络/代理），请基于已有信息谨慎判断。".format(s=s))
        df = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                                "最高": "high", "最低": "low", "成交量": "volume",
                                "成交额": "amount", "换手率": "turnover"})
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        df = attach_all_indicators(df)
        recent = df.tail(10)

        lines = [f"股票 {s} 行情数据（前复权，数据源：{source_tag}，截至 {end}，共 {len(df)} 个交易日）",
                 "", "【近 10 个交易日行情】"]
        header = "日期        开盘    收盘    最高    最低    涨跌幅%  成交额(万元)  换手率%"
        lines.append(header)
        prev_close = None
        for _, row in recent.iterrows():
            if prev_close is not None:
                chg = (row["close"] - prev_close) / prev_close * 100
            else:
                chg = row.get("涨跌幅", None)
                if chg is None or pd.isna(chg):
                    chg = 0.0
            amt = row.get("amount", None)
            amt_w = f"{amt / 1e4:.1f}" if amt is not None and not pd.isna(amt) else "-"
            lines.append(
                f"{row['date'].date()}  {_fmt(row['open'])}  {_fmt(row['close'])}  "
                f"{_fmt(row['high'])}  {_fmt(row['low'])}  {_fmt(chg)}  "
                f"{amt_w}  {_fmt(row.get('turnover'))}")
            prev_close = row["close"]

        last = df.iloc[-1]
        # 派生列预计算（分析师提示词要的偏离%与量比，工具算好，别让模型自己开算术）
        derived = _derived_metrics(df)
        lines += ["", "【最新技术指标】"]
        lines.append(f"MA5={_fmt(last['MA5'])}  MA10={_fmt(last['MA10'])}  "
                     f"MA20={_fmt(last['MA20'])}  MA60={_fmt(last['MA60'])}")
        if derived["ma20_gap"] is not None:
            lines.append(f"现价偏离MA20(%) = {derived['ma20_gap']:+.2f}（工具已算好，直接引用）")
        lines.append(f"MACD: DIF={_fmt(last['DIF'])}  DEA={_fmt(last['DEA'])}  柱={_fmt(last['MACD'])}")
        lines.append(f"RSI14={_fmt(last['RSI14'])}")
        lines.append(f"BOLL: 上轨={_fmt(last['BOLL_UP'])} 中轨={_fmt(last['BOLL_MID'])} 下轨={_fmt(last['BOLL_LOW'])}")
        lines.append(f"KDJ: K={_fmt(last['K'])}  D={_fmt(last['D'])}  J={_fmt(last['J'])}")

        close = df["close"]
        if len(close) >= 60:
            lines += ["", "【阶段涨跌幅（多时间框架）】",
                      f"近1日 {_fmt((close.iloc[-1] / close.iloc[-2] - 1) * 100)}%  "
                      f"近5日 {_fmt((close.iloc[-1] / close.iloc[-6] - 1) * 100)}%  "
                      f"近20日 {_fmt((close.iloc[-1] / close.iloc[-21] - 1) * 100)}%  "
                      f"近60日 {_fmt((close.iloc[-1] / close.iloc[-61] - 1) * 100)}%",
                      f"区间最高 {_fmt(df['high'].max())}  区间最低 {_fmt(df['low'].min())}",
                      f"60日均线方向: {'上行' if close.iloc[-1] > last['MA60'] else '下行'}"
                      f"（现价相对MA60 {'溢价' if close.iloc[-1] > last['MA60'] else '折价'}"
                      f" {_fmt(abs((close.iloc[-1] / last['MA60'] - 1) * 100))}%）"]

        # 量价背离检测（增强：反转点预警）
        if len(df) >= 20:
            has_vol = "volume" in df.columns and derived["vol_ratio"] is not None
            price_up = close.iloc[-1] > close.iloc[-6]
            divergence = ""
            if has_vol:
                r = derived["vol_ratio"]
                if price_up and r < 0.7:
                    divergence = "⚠️ 量价背离：价格上涨但近5日均量明显萎缩（不足20日均量的70%），上行动能可能不足"
                elif not price_up and r > 1.3:
                    divergence = "⚠️ 量价背离：价格下跌但放量（超20日均量130%），注意恐慌抛售或主力对倒"
            lines += ["", "【量价关系】"]
            if has_vol:
                lines.append(f"量比(近5日均量/近20日均量) = {derived['vol_ratio']:.2f}"
                             "（>1 放量，<1 缩量；工具已算好，直接引用）")
            else:
                lines.append("量比：成交量数据缺失或近 20 日均量为 0，无法计算（此项不得自行估算）")
            if divergence:
                lines.append(divergence)
            else:
                lines.append("量价关系正常，无明显背离信号" if has_vol
                             else "无成交量数据，量价关系本节不作判断")

        return "\n".join(lines)

    return cached(key, cache_ttl, fetch)


def get_fundamentals(symbol: str, cache_ttl: int = 12 * 3600,
                     as_of: Optional[str] = None) -> str:
    """财务摘要（乐咕乐股）+ 估值快照（东财 stock_value_em，经列名归一适配器）。

    as_of（YYYY-MM-DD）：历史时点重放——财报期与估值行均截止到该日期，
    防止回测时用到未来才披露的财报（财报公布晚于报告期末约 1-4 个月，
    此处按"报告期末 <= as_of"近似，已显著强于不过滤）。
    """
    s = _norm_symbol(symbol)
    key = f"fundamentals:{s}:{as_of or 'latest'}"

    def fetch() -> Optional[str]:
        import akshare as ak

        def pull_fin():
            fin = ak.stock_financial_abstract(symbol=s)
            return fin if (fin is not None and not fin.empty) else None

        def pull_val():
            # 历史教训：此处原调的乐咕估值接口已被 akshare 1.18.94 移除，AttributeError 被
            # _fetch_with_retry 吞掉后 val 恒为 None，PE/PB 静默缺失数月。
            # 换成 stock_value_em（东财估值分析，列名经 _normalize_valuation_em 归一）。
            val = _normalize_valuation_em(ak.stock_value_em(symbol=s))
            return val

        fin = _fetch_with_retry(pull_fin, retries=2)
        val = _fetch_with_retry(pull_val, retries=2)
        if fin is None and val is None:
            return None  # 双源全失败 → 不缓存，让上层降级
        if fin is not None and as_of:
            # 财务摘要列为报告期（20260630 等），过滤掉晚于 as_of 的报告期
            date_cols = [c for c in fin.columns
                         if c not in ("选项", "指标") and str(c).isdigit() and len(str(c)) == 8]
            keep = [c for c in date_cols if str(c) <= as_of.replace("-", "")]
            if keep:
                fin = fin[["选项", "指标"] + keep] if "选项" in fin.columns else fin[["指标"] + keep]
        if val is not None and as_of and "trade_date" in val.columns:
            val = val[val["trade_date"].astype(str) <= as_of]
            if val.empty:
                val = None

        parts = [f"股票 {s} 基本面数据", ""]
        if fin is not None:
            parts.append("【财务摘要（近期）】")
            recent = fin.head(12)
            cols = [c for c in recent.columns if c not in ("选项", "指标")]
            parts.append(" | ".join(["指标"] + [str(c) for c in cols[:5]]))
            for _, row in recent.iterrows():
                vals = [_fmt(row[c]) for c in cols[:5]]
                parts.append(" | ".join([str(row["指标"])] + vals))
        if val is not None:
            parts += ["", "【最新估值指标】"] + _valuation_snapshot_lines(val)
        if fin is None:
            parts += ["", "数据源说明：财务摘要本次未取到（乐咕乐股），以上仅为估值快照（东方财富），"
                          "不构成完整基本面数据。"]
        elif val is None:
            parts += ["", "数据源说明：估值指标本次未取到（东方财富估值接口），以上仅为财务摘要。"]
        text = "\n".join(parts)
        return text if len(parts) > 2 else None

    return cached(key, cache_ttl, fetch)


def get_news(symbol: str, cache_ttl: int = 4 * 3600, limit: int = 10,
             as_of: Optional[str] = None) -> str:
    """东方财富个股新闻标题 + 关键词情绪标记（简版情绪分析）。

    as_of（YYYY-MM-DD）：历史时点重放模式——只保留发布时间 <= as_of 的新闻，
    防止回测时把"未来新闻"喂给 LLM（前视偏差）。东财接口返回按时间倒序的最近
    100 条，对 4 个月内的回测时点覆盖足够。
    """
    s = _norm_symbol(symbol)
    key = f"news:{s}:{limit}:{as_of or 'latest'}"

    def fetch() -> Optional[str]:
        import akshare as ak

        def pull():
            df = ak.stock_news_em(symbol=s)
            return df if (df is not None and not df.empty) else None

        df = _fetch_with_retry(pull, retries=2)
        if df is None:
            return None
        if as_of:
            df = df[df["发布时间"].astype(str).str.slice(0, 10) <= as_of]
            if df.empty:
                return f"股票 {s} 在 {as_of} 之前暂无可用新闻（数据源覆盖范围内）"
        pos_words = ("增长", "上涨", "利好", "突破", "创新高", "盈利", "回购", "中标", "签约", "增持")
        neg_words = ("下跌", "亏损", "利空", "减持", "处罚", "违规", "诉讼", "业绩下滑", "质押", "预警")
        lines = [f"股票 {s} 近期新闻（最多 {limit} 条）", ""]
        for i, (_, row) in enumerate(df.head(limit).iterrows(), 1):
            title = str(row.get("新闻标题", ""))
            keywords = str(row.get("关键词", ""))
            text = title + " " + keywords
            tag = "正面" if any(w in text for w in pos_words) else (
                "负面" if any(w in text for w in neg_words) else "中性")
            lines.append(f"{i}. [{tag}] {title}")
            t = row.get("发布时间", None)
            if t is not None:
                lines.append(f"   发布时间: {t}")
        return "\n".join(lines)

    return cached(key, cache_ttl, fetch)


def get_sentiment(symbol: str, cache_ttl: int = 4 * 3600,
                 as_of: Optional[str] = None) -> str:
    """简版市场情绪：基于新闻标题关键词统计（替代原项目的股吧/社媒占位实现）。

    as_of：历史时点重放——统计发布时间 <= as_of 的新闻（防前视）。
    """
    s = _norm_symbol(symbol)
    key = f"sentiment:{s}:{as_of or 'latest'}"

    def fetch() -> str:
        import akshare as ak

        def pull():
            df = ak.stock_news_em(symbol=s)
            return df if (df is not None and not df.empty) else None

        df = _fetch_with_retry(pull, retries=2)
        if df is not None and as_of:
            df = df[df["发布时间"].astype(str).str.slice(0, 10) <= as_of]
        if df is None or df.empty:
            return (f"股票 {s} 市场情绪：{'截至 ' + as_of + ' 无可用新闻' if as_of else '近期新闻暂时无法获取'}"
                    f"（数据源覆盖范围内），情绪得分: 0.00，整体情绪判断: 中性（数据缺失，无明确信号）")
        titles = " ".join(str(t) for t in df["新闻标题"].tolist())
        pos_words = ("增长", "上涨", "利好", "突破", "创新高", "盈利", "回购", "中标", "签约", "增持", "新高")
        neg_words = ("下跌", "亏损", "利空", "减持", "处罚", "违规", "诉讼", "业绩下滑", "质押", "预警", "问询")
        pos = sum(titles.count(w) for w in pos_words)
        neg = sum(titles.count(w) for w in neg_words)
        total = pos + neg
        if total == 0:
            score, mood = 0, "中性（无明显情绪信号）"
        else:
            score = (pos - neg) / total
            mood = "偏乐观" if score > 0.2 else ("偏悲观" if score < -0.2 else "中性")
        return (f"股票 {s} 市场情绪（基于近期新闻关键词统计）\n"
                f"正面词频: {pos}  负面词频: {neg}  情绪得分: {score:.2f}（-1 至 1）\n"
                f"整体情绪判断: {mood}")

    return cached(key, cache_ttl, fetch)


def get_market_regime(cache_ttl: int = 3600, as_of: Optional[str] = None) -> str:
    """市场整体环境：上证指数趋势 + 当日涨跌 → 趋势市/震荡市/弱市判读。

    供裁决角色调用：判断市况后决定动量/均值回归证据权重
    （240 样本回测证明风格切换是静态策略失效主因）。
    数据源：腾讯指数接口（轻量，直连可达）。
    as_of：历史时点重放——指数数据与实时涨幅均截至该日（防前视）。
    """
    key = f"market_regime:{as_of or 'latest'}"

    def fetch() -> str:
        import requests

        end = as_of or "2026-09-08"
        start = (dt.date.fromisoformat(end) - dt.timedelta(days=200)).isoformat()

        def pull_kline():
            r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                             params={"param": f"sh000001,day,,{end},120,qfq"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            r.raise_for_status()
            node = r.json().get("data", {}).get("sh000001", {})
            rows = node.get("day") or node.get("qfqday")
            return rows if rows else None

        def pull_realtime():
            r = requests.get("https://qt.gtimg.cn/q=sh000001,sz399001",
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            return r.content.decode("gbk", errors="ignore")

        lines = ["【A股市场整体环境】"]
        rows = _fetch_with_retry(pull_kline, retries=2)
        if rows:
            closes = [float(x[2]) for x in rows if len(x) >= 3]
            dates = [x[0] for x in rows if x]
            if len(closes) >= 60:
                last = closes[-1]
                ma20 = sum(closes[-20:]) / 20
                ma60 = sum(closes[-60:]) / 60
                chg5 = (last / closes[-6] - 1) * 100
                chg20 = (last / closes[-21] - 1) * 100
                above60 = last > ma60
                if above60 and chg20 > 3:
                    regime = "趋势市（指数在60日线上方且中期上行）→ 个股动量类证据权重应上调"
                elif not above60 and chg20 < -3:
                    regime = "弱市（指数60日线下方且中期下行）→ 防御优先，个股动量基本失效，警惕超跌反弹"
                else:
                    regime = "震荡市（60日线附近反复）→ 动量与均值回归均不稳定，应降低整体置信度"
                lines += [
                    f"上证指数: {last:.0f}（截至 {dates[-1]}）",
                    f"近5日 {chg5:+.2f}% | 近20日 {chg20:+.2f}% | 60日线上方: {'是' if above60 else '否'}",
                    f"市况判读: {regime}",
                ]
        else:
            lines.append("（指数历史数据获取失败）")

        if as_of:
            # 历史重放：当日涨跌直接由日K线算，不调实时接口（防前视）
            if rows and len(rows) >= 2:
                try:
                    prev = float(rows[-2][2])
                    cur = float(rows[-1][2])
                    lines.append(f"上证指数当日涨跌: {(cur / prev - 1) * 100:+.2f}%")
                except (ValueError, IndexError):
                    pass
        else:
            rt = _fetch_with_retry(pull_realtime, retries=2)
            if rt:
                try:
                    parts = rt.split(";")[0].split("~")
                    if len(parts) > 35 and parts[3] and parts[4]:
                        chg_pct = (float(parts[3]) / float(parts[4]) - 1) * 100
                        lines.append(f"上证指数实时: {parts[3]}（今日 {chg_pct:+.2f}%）")
                except (ValueError, IndexError):
                    pass
        return "\n".join(lines)

    return cached(key, cache_ttl, fetch)
