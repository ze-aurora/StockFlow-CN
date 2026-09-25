# -*- coding: utf-8 -*-
"""策略信号回测引擎（纯函数模块，不 import server，避免循环依赖）。

规则信号（非 AI）回测：MA5/MA20 交叉 + MACD/RSI 过滤，5 日 ±1% 判定，
与 AI 决策准确率（server._judge_history / backtest.py）完全同口径。

信号规则（确定性，写死无随机）：
  买入：当日 MA5 上穿 MA20（昨 MA5 ≤ 昨 MA20 且 今 MA5 > 今 MA20）
        且 MACD DIF > DEA 且 RSI < 70
  卖出：当日 MA5 下穿 MA20（昨 MA5 ≥ 昨 MA20 且 今 MA5 < 今 MA20）
        且（MACD DIF < DEA 或 RSI > 70）
  冷却期：与上一个已发信号间隔 < 5 个交易日则不发新信号（先到先得）
  confidence：基础 0.7；
        买入且当日收盘 > MA60 → +0.1（卖出对称：收盘 < MA60 → +0.1）；
        MACD 柱（DIF-DEA）绝对值较昨日扩大 → +0.1；
        上限 0.9（封顶）；无信号的行 confidence 为 None。
        注：无信号行的 confidence 列一律 None（不给 0.7，避免与"其他 0.7"
        歧义——0.7 基础分只挂在信号行上）。

判定口径（与 _judge_history 逐字对齐）：
  信号日收盘为基，5 个交易日后收盘对比；ret 先 round(ret, 2) 再判定；
  |ret| ≤ 1% → 平（win=False 但计入 n）；买入 ret > +1% 赢 / ret < -1% 输；
  卖出 ret < -1% 赢 / ret > +1% 输；窗口不满 5 个交易日 → pending。

指标列依赖（attach_all_indicators 输出）：MA5/MA20/MA60/DIF/DEA/RSI14。
输入 df 须按日期升序；本模块不做网络请求。
"""

import pandas as pd

COOLDOWN_DAYS = 5          # 冷却期：两个信号至少间隔 5 个交易日
JUDGE_WINDOW = 5           # 判定窗口：信号日后 5 个交易日
FLAT_THRESHOLD = 1.0       # |ret| ≤ 1% 记平
MAX_SIGNALS = 30            # 响应里 signals 明细最多 30 条

_NOTE = ("规则信号回测（非AI）：MA5/MA20交叉+MACD/RSI过滤；"
         "5日±1%判定，与AI决策准确率同口径；冷却期5日")


# ---------- 聚合工具（与 server._agg_bucket/_conf_tier 同语义，独立实现） ----------

def _conf_tier(confidence) -> str:
    """信心档：high ≥0.8 / mid 0.6-0.8 / low <0.6（缺值归 low）。"""
    try:
        c = float(confidence)
    except (TypeError, ValueError):
        return "low"
    return "high" if c >= 0.8 else "mid" if c >= 0.6 else "low"


def _agg_bucket(recs: list) -> dict:
    """单桶聚合：{n, win_rate_pct, avg_ret_pct}（无样本 → 全 None，n=0）。"""
    if not recs:
        return {"n": 0, "win_rate_pct": None, "avg_ret_pct": None}
    wins = sum(1 for r in recs if r["win"])
    return {"n": len(recs),
            "win_rate_pct": round(wins / len(recs) * 100, 1),
            "avg_ret_pct": round(sum(r["ret_5d"] for r in recs) / len(recs), 2)}


# ---------- 信号生成 ----------

def generate_signals(df: pd.DataFrame) -> pd.DataFrame:
    """输入已 attach 指标的升序日线 df，追加 signal/confidence 两列（返回副本）。

    signal 取值："买入" / "卖出" / None；confidence：信号日为 0.7~0.9 的
    float（两位小数），非信号日为 None。规则详见模块 docstring。
    """
    out = df.copy()
    n = len(out)
    signals: list = [None] * n
    confs: list = [None] * n

    ma5, ma20, ma60 = out["MA5"], out["MA20"], out["MA60"]
    dif, dea = out["DIF"], out["DEA"]
    hist = dif - dea                       # MACD 柱（不含中国惯例 ×2，绝对值口径等价）
    rsi = out["RSI14"]
    close = out["close"]

    last_signal_idx = -10**9               # 上一个已发信号的位置（冷却起点）
    for i in range(1, n):
        # 任一依赖列 NaN（指标未热身）→ 该日不判
        row_vals = (ma5.iloc[i], ma5.iloc[i - 1], ma20.iloc[i], ma20.iloc[i - 1],
                    dif.iloc[i], dea.iloc[i], rsi.iloc[i])
        if any(pd.isna(v) for v in row_vals):
            continue
        if i - last_signal_idx < COOLDOWN_DAYS:
            continue                       # 冷却期内不发新信号

        cross_up = ma5.iloc[i - 1] <= ma20.iloc[i - 1] and ma5.iloc[i] > ma20.iloc[i]
        cross_down = ma5.iloc[i - 1] >= ma20.iloc[i - 1] and ma5.iloc[i] < ma20.iloc[i]
        action = None
        if cross_up and dif.iloc[i] > dea.iloc[i] and rsi.iloc[i] < 70:
            action = "买入"
        elif cross_down and (dif.iloc[i] < dea.iloc[i] or rsi.iloc[i] > 70):
            action = "卖出"
        if action is None:
            continue

        conf = 0.7
        # 趋势位置加分：买入看 MA60 上方，卖出对称看 MA60 下方
        if not pd.isna(ma60.iloc[i]):
            if (action == "买入" and close.iloc[i] > ma60.iloc[i]) or \
               (action == "卖出" and close.iloc[i] < ma60.iloc[i]):
                conf += 0.1
        # MACD 柱绝对值较昨日扩大加分
        if not pd.isna(hist.iloc[i - 1]) and abs(hist.iloc[i]) > abs(hist.iloc[i - 1]):
            conf += 0.1
        conf = round(min(conf, 0.9), 2)    # 上限 0.9

        signals[i] = action
        confs[i] = conf
        last_signal_idx = i

    # object dtype 显式声明：保住 None（pandas 对含 None 的 list 会转成 NaN，
    # 导致下游 `is None` 判断失效——实测踩坑点）
    out["signal"] = pd.Series(signals, index=out.index, dtype="object")
    out["confidence"] = pd.Series(confs, index=out.index, dtype="object")
    return out


# ---------- 信号判定（纯本地，禁止网络） ----------

def judge_signals(df: pd.DataFrame) -> tuple:
    """对 generate_signals 输出的 df 逐条判定 5 日窗口。

    df 已含全部日线 → 直接 iloc 前后取收盘，绝不发起网络请求。
    返回 (judged, pending)：
      judged 每条 {date, action, confidence, ret_5d, result(赢/输/平), win(bool),
                   idx(信号日行号，供曲线对齐，内部字段)}；
      pending 每条同结构但 ret_5d/win/result 为 None（窗口未满 5 日）。
    """
    judged, pending = [], []
    if "signal" not in df.columns:
        return judged, pending
    n = len(df)
    for i in range(n):
        action = df["signal"].iloc[i]
        if action is None or (isinstance(action, float) and pd.isna(action)):
            continue
        rec = {"date": str(df["date"].iloc[i])[:10] if "date" in df.columns else str(i),
               "action": action,
               "confidence": (float(df["confidence"].iloc[i])
                              if df["confidence"].iloc[i] is not None and
                              not pd.isna(df["confidence"].iloc[i]) else None),
               "ret_5d": None, "result": None, "win": None, "idx": int(i)}
        if i + JUDGE_WINDOW < n:           # 与 _judge_history 同款：i+5 必须存在
            base = float(df["close"].iloc[i])
            ret5 = (float(df["close"].iloc[i + JUDGE_WINDOW]) / base - 1) * 100
            ret5 = round(ret5, 2)          # 先 round 再判定（恰 ±1.00% 记平）
            rec["ret_5d"] = ret5
            if abs(ret5) <= FLAT_THRESHOLD:
                rec["win"] = False
                rec["result"] = "平"
            elif action == "买入":
                rec["win"] = ret5 > 1.0
                rec["result"] = "赢" if rec["win"] else "输"
            else:                            # 卖出
                rec["win"] = ret5 < -1.0
                rec["result"] = "赢" if rec["win"] else "输"
            judged.append(rec)
        else:
            pending.append(rec)
    return judged, pending


# ---------- 聚合响应 ----------

def backtest_payload(df: pd.DataFrame, code: str, name: str) -> dict:
    """generate_signals + judge_signals 结果聚合成 API 响应（契约字段见模块 docstring）。

    curve：按全部交易日对齐——strategy 为买入信号 ret_5d 在其评估日
    （信号日+5 交易日）逐笔累加（非复利、无费用，卖出不计入曲线），
    未到评估日的前向填充；benchmark 为区间收盘价归一化累计涨跌%。
    """
    judged, pending = judge_signals(df)

    # ---- stats ----
    wins = sum(1 for r in judged if r["win"])
    by_action = {"买入": _agg_bucket([r for r in judged if r["action"] == "买入"]),
                 "卖出": _agg_bucket([r for r in judged if r["action"] == "卖出"])}
    tiers = {"high": [], "mid": [], "low": []}
    for r in judged:
        tiers[_conf_tier(r["confidence"])].append(r)
    by_confidence = {k: _agg_bucket(v) for k, v in tiers.items()}
    stats = {
        "n_total": len(judged) + len(pending),
        "n_judged": len(judged),
        "n_pending": len(pending),
        "n_win": wins,
        "win_rate_pct": round(wins / len(judged) * 100, 1) if judged else None,
        "avg_ret_5d_pct": (round(sum(r["ret_5d"] for r in judged) / len(judged), 2)
                           if judged else None),
        "pending_count": len(pending),
        "by_action": by_action,
        "by_confidence": by_confidence,
    }

    # ---- signals 明细（最新在前，最多 30 条，含 pending） ----
    all_recs = sorted(judged + pending, key=lambda r: r["idx"], reverse=True)
    signals_out = [
        {"date": r["date"], "action": r["action"], "confidence": r["confidence"],
         "ret_5d": r["ret_5d"], "result": r["result"], "win": r["win"]}
        for r in all_recs[:MAX_SIGNALS]
    ]

    # ---- 曲线（全部交易日对齐） ----
    n = len(df)
    if n:
        dates = [str(df["date"].iloc[i])[:10] for i in range(n)]
        base_px = float(df["close"].iloc[0])
        benchmark = [round((float(df["close"].iloc[i]) / base_px - 1) * 100, 2)
                    for i in range(n)]
        # strategy：买入信号在评估日（idx+5）结算 ret_5d，逐笔累加后前向填充
        strat = [0.0] * n
        cum = 0.0
        settles = sorted((r["idx"] + JUDGE_WINDOW, r["ret_5d"])
                         for r in judged if r["action"] == "买入")
        k = 0
        for i in range(n):
            while k < len(settles) and settles[k][0] <= i:
                cum += settles[k][1]
                k += 1
            strat[i] = round(cum, 2)
        strategy_ret_pct = strat[-1] if strat else None
        benchmark_ret_pct = benchmark[-1] if benchmark else None
        curve = {"dates": dates, "strategy": strat, "benchmark": benchmark}
    else:
        curve = {"dates": [], "strategy": [], "benchmark": []}
        strategy_ret_pct = benchmark_ret_pct = None

    return {"ok": True, "code": code, "name": name,
            "days": n, "stats": stats, "signals": signals_out, "curve": curve,
            "strategy_ret_pct": strategy_ret_pct, "benchmark_ret_pct": benchmark_ret_pct,
            "note": _NOTE}
