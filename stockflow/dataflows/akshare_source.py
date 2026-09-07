"""AKShare 数据接口：行情/技术指标、基本面、新闻 —— 全部格式化为中文字符串供 LLM 使用。

参考原项目 dataflows 的门面模式：接口层负责"拉数据 → 算指标 → 格式化文本"。
AKShare 免费无 key；东财接口需要 UA，akshare 已内置处理，失败时降级为空结果。
"""

import datetime as dt
from typing import Optional

import pandas as pd

from stockflow.dataflows.cache import cached
from stockflow.dataflows.indicators import attach_all_indicators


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


def get_market_data(symbol: str, end_date: str, lookback_days: int = 365,
                    cache_ttl: int = 3600) -> str:
    """拉取前复权日线 → 追加技术指标 → 输出近 10 日行情 + 指标摘要（中文）。"""
    s = _norm_symbol(symbol)
    start, end = _trading_date_range(end_date, lookback_days)
    key = f"market:{s}:{end}:{lookback_days}"

    def fetch() -> str:
        import akshare as ak  # 延迟导入：无网络/未安装时仅影响本函数
        df = ak.stock_zh_a_hist(symbol=s, period="daily",
                                start_date=start.replace("-", ""),
                                end_date=end.replace("-", ""), adjust="qfq")
        if df is None or df.empty:
            return None
        df = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                                "最高": "high", "最低": "low", "成交量": "volume",
                                "成交额": "amount", "换手率": "turnover"})
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        df = attach_all_indicators(df)
        recent = df.tail(10)

        lines = [f"股票 {s} 行情数据（前复权，截至 {end}，共 {len(df)} 个交易日）",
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
        lines += ["", "【最新技术指标】"]
        lines.append(f"MA5={_fmt(last['MA5'])}  MA10={_fmt(last['MA10'])}  "
                     f"MA20={_fmt(last['MA20'])}  MA60={_fmt(last['MA60'])}")
        lines.append(f"MACD: DIF={_fmt(last['DIF'])}  DEA={_fmt(last['DEA'])}  柱={_fmt(last['MACD'])}")
        lines.append(f"RSI14={_fmt(last['RSI14'])}")
        lines.append(f"BOLL: 上轨={_fmt(last['BOLL_UP'])} 中轨={_fmt(last['BOLL_MID'])} 下轨={_fmt(last['BOLL_LOW'])}")
        lines.append(f"KDJ: K={_fmt(last['K'])}  D={_fmt(last['D'])}  J={_fmt(last['J'])}")

        # 简要趋势统计
        close = df["close"]
        if len(close) >= 60:
            chg_5 = (close.iloc[-1] / close.iloc[-6] - 1) * 100
            chg_20 = (close.iloc[-1] / close.iloc[-21] - 1) * 100
            chg_60 = (close.iloc[-1] / close.iloc[-61] - 1) * 100
            lines += ["", "【阶段涨跌幅】",
                      f"近5日 {_fmt(chg_5)}%  近20日 {_fmt(chg_20)}%  近60日 {_fmt(chg_60)}%",
                      f"区间最高 {_fmt(df['high'].max())}  区间最低 {_fmt(df['low'].min())}"]
        return "\n".join(lines)

    return cached(key, cache_ttl, fetch)


def get_fundamentals(symbol: str, cache_ttl: int = 12 * 3600) -> str:
    """财务摘要（乐咕乐股接口）：核心财务指标近几期 + 最新估值。"""
    s = _norm_symbol(symbol)
    key = f"fundamentals:{s}"

    def fetch() -> Optional[str]:
        import akshare as ak
        parts = [f"股票 {s} 基本面数据", ""]
        try:
            fin = ak.stock_financial_abstract(symbol=s)
            if fin is not None and not fin.empty:
                parts.append("【财务摘要（近期）】")
                recent = fin.head(12)
                cols = [c for c in recent.columns if c not in ("选项", "指标")]
                parts.append(" | ".join(["指标"] + [str(c) for c in cols[:5]]))
                for _, row in recent.iterrows():
                    vals = [_fmt(row[c]) for c in cols[:5]]
                    parts.append(" | ".join([str(row["指标"])] + vals))
        except Exception as e:  # 单一接口失败不阻塞整体
            parts.append(f"（财务摘要获取失败: {e}）")
        try:
            val = ak.stock_a_indicator_lg(symbol=s)
            if val is not None and not val.empty:
                last = val.iloc[-1]
                parts += ["", "【最新估值指标】",
                          f"PE_TTM={_fmt(last.get('pe_ttm'))}  PB={_fmt(last.get('pb'))}  "
                          f"股息率={_fmt(last.get('dv_ttm'))}%  总市值(亿)={_fmt(last.get('total_mv'))}"]
        except Exception as e:
            parts.append(f"（估值指标获取失败: {e}）")
        text = "\n".join(parts)
        return text if len(parts) > 2 else None

    return cached(key, cache_ttl, fetch)


def get_news(symbol: str, cache_ttl: int = 4 * 3600, limit: int = 10) -> str:
    """东方财富个股新闻标题 + 关键词情绪标记（简版情绪分析）。"""
    s = _norm_symbol(symbol)
    key = f"news:{s}:{limit}"

    def fetch() -> Optional[str]:
        import akshare as ak
        df = ak.stock_news_em(symbol=s)
        if df is None or df.empty:
            return None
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


def get_sentiment(symbol: str, cache_ttl: int = 4 * 3600) -> str:
    """简版市场情绪：基于新闻标题关键词统计（替代原项目的股吧/社媒占位实现）。"""
    s = _norm_symbol(symbol)
    key = f"sentiment:{s}"

    def fetch() -> str:
        import akshare as ak
        try:
            df = ak.stock_news_em(symbol=s)
            titles = " ".join(str(t) for t in df["新闻标题"].tolist()) if df is not None and not df.empty else ""
        except Exception:
            titles = ""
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
