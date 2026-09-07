# 技术指标（纯 pandas 实现，参考原项目 tools/analysis/indicators.py 与 data_source_manager 的中国式指标）
"""MA/EMA/MACD/RSI/BOLL/KDJ —— 零第三方指标库依赖。"""

import pandas as pd


def ma(close: pd.Series, n: int = 5) -> pd.Series:
    return close.rolling(n).mean()


def ema(close: pd.Series, n: int = 12) -> pd.Series:
    return close.ewm(span=n, adjust=False).mean()


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """中国惯例：DIF=EMA12-EMA26，DEA=DIF的EMA9，MACD柱=(DIF-DEA)*2。"""
    dif = ema(close, fast) - ema(close, slow)
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = (dif - dea) * 2
    return pd.DataFrame({"DIF": dif, "DEA": dea, "MACD": hist})


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """国际标准 RSI（Wilder 平滑）。"""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / n, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    return (100 - 100 / (1 + rs)).fillna(100)


def boll(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    mid = close.rolling(n).mean()
    std = close.rolling(n).std()
    return pd.DataFrame({"BOLL_MID": mid, "BOLL_UP": mid + k * std, "BOLL_LOW": mid - k * std})


def kdj(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 9) -> pd.DataFrame:
    """随机指标 KDJ（中国股市常用）。"""
    low_n = low.rolling(n).min()
    high_n = high.rolling(n).max()
    rsv = (close - low_n) / (high_n - low_n).replace(0, pd.NA) * 100
    rsv = rsv.fillna(50)
    k = rsv.ewm(com=2, adjust=False).mean()
    d = k.ewm(com=2, adjust=False).mean()
    j = 3 * k - 2 * d
    return pd.DataFrame({"K": k, "D": d, "J": j})


def attach_all_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """在 OHLCV DataFrame 上追加全部指标列，返回副本。"""
    out = df.copy()
    for n in (5, 10, 20, 60):
        out[f"MA{n}"] = ma(out["close"], n)
    macd_df = macd(out["close"])
    out["DIF"], out["DEA"], out["MACD"] = macd_df["DIF"], macd_df["DEA"], macd_df["MACD"]
    out["RSI14"] = rsi(out["close"])
    boll_df = boll(out["close"])
    out["BOLL_MID"], out["BOLL_UP"], out["BOLL_LOW"] = (
        boll_df["BOLL_MID"], boll_df["BOLL_UP"], boll_df["BOLL_LOW"])
    kdj_df = kdj(out["high"], out["low"], out["close"])
    out["K"], out["D"], out["J"] = kdj_df["K"], kdj_df["D"], kdj_df["J"]
    return out
