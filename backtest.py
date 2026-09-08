# StockFlow-CN 回测脚本
"""对历史时点跑完整分析流水线，与后续真实涨跌对比，量化决策质量。

两种模式：
  python backtest.py --mock              # 无需 API key：LLM 用剧本替身（验证管线+统计口径）
  python backtest.py --live              # 需 .env 的 ZHIPU_API_KEY：真实多智能体分析
  python backtest.py --mock --samples 8  # 自定义样本数

方法说明（防前视偏差）：
  - 行情数据按 decision_date 截止拉取（腾讯源验证可复原历史任意时点）
  - 评估窗口：决策后 5/20 个交易日的实际涨跌（T+1 买入假设）
  - 方向判定：买入 且 5日涨幅 > +1% → 命中；卖出 且 5日跌幅 < -1% → 命中；
              持有 → 中性，不计入方向准确率（但计入收益基准）
"""

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:  # 加载 .env（live 模式需要 ZHIPU_API_KEY）
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent, _norm_symbol

# 240 样本池：30 股 × 8 时点（与 offline_experiment.py 一致，含跨行业大盘+中盘）
_STOCKS = [
    "600036", "601318", "600519", "000858", "600887",
    "000333", "601899", "600276", "000001", "601012",
    "300750", "002594", "002415", "603259", "000725",
    "002714", "600309", "601127", "002352", "300059",
    "600028", "601088", "600900", "601668", "600585",
    "000651", "600690", "002230", "601138", "600009",
]
_DATES = ["2026-05-18", "2026-06-01", "2026-06-15", "2026-06-29",
          "2026-07-13", "2026-07-27", "2026-08-10", "2026-08-24",
          "2026-09-01"]  # 09-01 新增：数据到 09-08，5 日窗口恰好完整

# 展开为 (ticker, date) 组合；--samples N 取前 N*len(_DATES) 个（按股票数截断）
_ALL = [(t, d) for t in _STOCKS for d in _DATES]
SAMPLES = _ALL


def load_history(ticker: str, end_date: str, lookback_days: int = 400,
                 extra_forward_days: int = 0) -> list:
    """拉取日线（升序）。extra_forward_days>0 时在 end_date 后多拉若干自然日（评估用）。"""
    s = _norm_symbol(ticker)
    end = dt.date.fromisoformat(end_date) + dt.timedelta(days=extra_forward_days)
    start = end - dt.timedelta(days=lookback_days + extra_forward_days)
    df = _fetch_ohlc_tencent(s, start.isoformat(), end.isoformat())
    if df is None:
        return []
    df = df.sort_values("日期")
    return df.to_dict("records")


def forward_returns(rows: list, decision_date: str) -> dict:
    """决策日后 1/5/20 个交易日的真实涨跌幅（以决策日收盘为基准，T+1 成交假设近似）。"""
    out = {"next_1d": None, "next_5d": None, "next_20d": None}
    dates = [r["日期"] for r in rows]
    try:
        i = dates.index(decision_date)
    except ValueError:
        # 决策日非交易日：取 <= 决策日的最近交易日
        for j in range(len(dates) - 1, -1, -1):
            if dates[j] <= decision_date:
                i = j
                break
        else:
            return out
    base = rows[i]["收盘"]
    for horizon, key in ((1, "next_1d"), (5, "next_5d"), (20, "next_20d")):
        if i + horizon < len(rows):
            out[key] = (rows[i + horizon]["收盘"] / base - 1) * 100
    return out


def technical_signal(rows: list) -> dict:
    """纯数据的技术面快照（对应市场分析师会看到的关键指标）。"""
    if len(rows) < 60:
        return {}
    closes = [r["收盘"] for r in rows]
    last = closes[-1]
    ma5 = sum(closes[-5:]) / 5
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    chg5 = (last / closes[-6] - 1) * 100
    chg20 = (last / closes[-21] - 1) * 100 if len(closes) >= 21 else None
    vol5 = sum(r["成交量"] for r in rows[-5:]) / 5
    vol20 = sum(r["成交量"] for r in rows[-20:]) / 20
    return {
        "close": last, "ma5": ma5, "ma20": ma20, "ma60": ma60,
        "chg_5d_pct": chg5, "chg_20d_pct": chg20,
        "above_ma20": last > ma20, "above_ma60": last > ma60,
        "vol_ratio": vol5 / vol20 if vol20 else 1.0,
    }


def grade(action: str, ret5: float) -> str:
    """方向判定（±1% 阈值过滤噪声）。"""
    if ret5 is None:
        return "无数据"
    if action == "买入":
        return "命中" if ret5 > 1.0 else ("反向" if ret5 < -1.0 else "平")
    if action == "卖出":
        return "命中" if ret5 < -1.0 else ("反向" if ret5 > 1.0 else "平")
    return "中性"  # 持有


def run_mock_analysis(signal: dict) -> dict:
    """Mock 模式的决策替身（无 LLM 成本）。

    v3 规则（240 样本 = 30 股 × 8 时点实测选定；v2 均值回归在扩量后确认失效已弃用）：
    - 卖出腿（全时段稳健）：偏离 20 日线 >+3% 且放量（量比>1.1）= 动量枯竭。
      实测回避组后 5 日平均 +1.83%（即躲过的都是真跌）。
    - 买入腿（趋势市有效）：60 日线上方 + 20 日涨幅 5~10%（趋势中段跟进）。
      实测 5 日 +1.19%。
    - 其余 → 持有。

    市况说明（回测期实测）：6 月弱势（60 日线上方占比仅 20-33%）→ 7-8 月趋势修复
    （57-87%）→ 8 月末冲高回落。静态规则 4 个月内两次风格切换，方向准确率上限约 50%。
    """
    if not signal:
        return {"action": "持有", "confidence": 0.5, "agreement": 1.0}
    dev_ma20 = (signal["close"] / signal["ma20"] - 1) * 100
    vol_ratio = signal.get("vol_ratio", 1.0)
    above_ma60 = signal.get("above_ma60", False)
    chg_20d = signal.get("chg_20d_pct")
    # 卖腿：动量枯竭（240 样本中回避组平均 +1.83%/5日，最强稳健信号）
    if dev_ma20 > 3 and vol_ratio > 1.1:
        return {"action": "卖出", "confidence": 0.65, "agreement": 0.8}
    # 买腿：趋势中段
    if above_ma60 and chg_20d is not None and 5 < chg_20d < 10:
        return {"action": "买入", "confidence": 0.65, "agreement": 0.8}
    return {"action": "持有", "confidence": 0.5, "agreement": 0.7}


def run_live_analysis(ticker: str, date: str, mock_llm=None):
    """Live 模式：真实 12 智能体流水线（在历史时点上重放）。"""
    from stockflow.graph.trading_graph import TradingGraph
    from stockflow.config import build_config
    # depth=3：风险辩论 2 轮（depth=2 时辩手各陈词一次无交锋，输入质量差）
    config = build_config(research_depth=3)
    if os.environ.get("SF_DEEP_MODEL"):
        # 临时降级开关：deep 档付费模型余额耗尽时用 SF_DEEP_MODEL=glm-4-flash 续跑
        config["deep_think_llm"] = os.environ["SF_DEEP_MODEL"]
    if mock_llm is not None:
        ta = TradingGraph(config=config, llm_quick=mock_llm(), llm_deep=mock_llm())
    else:
        ta = TradingGraph(config=config)
    _, decision = ta.propagate(ticker, date)
    return decision


def main():
    parser = argparse.ArgumentParser(description="StockFlow-CN 回测")
    parser.add_argument("--live", action="store_true", help="真实 LLM 模式（需 key），默认 mock")
    parser.add_argument("--samples", type=int, default=0,
                        help="只跑前 N 只股票（含其全部时点）；0 = 全部")
    parser.add_argument("--out", default="backtest_results.json")
    args = parser.parse_args()

    if args.samples:
        stocks = _STOCKS[:args.samples]
        samples = [(t, d) for t in stocks for d in _DATES]
    else:
        samples = _ALL
    print(f"回测模式: {'LIVE（真实LLM）' if args.live else 'MOCK（管线验证）'}")
    print(f"样本数: {len(samples)}\n")

    results = []
    for ticker, date in samples:
        print(f"--- {ticker} @ {date} ---")
        # 决策数据（截至决策日）+ 评估数据（决策日后 40 自然日）
        rows_all = load_history(ticker, date, extra_forward_days=40)
        if not rows_all:
            print("  行情拉取失败，跳过")
            continue
        decision_idx = max(i for i, r in enumerate(rows_all) if r["日期"] <= date)
        rows = rows_all[:decision_idx + 1]   # 分析只见过去
        fr = forward_returns(rows_all, date)  # 评估用全量（含未来）
        sig = technical_signal(rows)
        print(f"  收盘 {sig.get('close')}, 5日涨幅 {sig.get('chg_5d_pct', 0):.1f}%, "
              f"后5日实际 {fr['next_5d'] if fr['next_5d'] is not None else 'N/A'}%")

        if args.live:
            decision = run_live_analysis(ticker, date)
            action, conf = decision["action"], decision.get("confidence", 0.5)
            agreement = decision.get("agreement", 1.0)
        else:
            d = run_mock_analysis(sig)
            action, conf, agreement = d["action"], d["confidence"], d["agreement"]

        g = grade(action, fr["next_5d"])
        row = {
            "ticker": ticker, "date": date, "action": action,
            "confidence": conf, "agreement": agreement,
            "ret_1d": fr["next_1d"], "ret_5d": fr["next_5d"], "ret_20d": fr["next_20d"],
            "grade": g,
        }
        results.append(row)
        print(f"  决策: {action} (conf={conf:.2f}) → 5日后 {g}")

    # ===== 统计 =====
    if results:
        directional = [r for r in results if r["grade"] in ("命中", "反向", "平")]
        hits = sum(1 for r in directional if r["grade"] == "命中")
        acc = hits / len(directional) * 100 if directional else 0
        # 20 日窗口的方向判定（长线视角）
        d20 = [r for r in results if r["ret_20d"] is not None
               and r["action"] in ("买入", "卖出")]
        hits20 = sum(1 for r in d20 if (
            (r["action"] == "买入" and r["ret_20d"] > 1) or
            (r["action"] == "卖出" and r["ret_20d"] < -1)))
        acc20 = hits20 / len(d20) * 100 if d20 else 0
        avg_ret = [r["ret_5d"] for r in results if r["ret_5d"] is not None]
        # 简单策略收益：买入持有5日/卖出规避5日/持有算0
        strat_rets = []
        for r in results:
            if r["action"] == "买入" and r["ret_5d"] is not None:
                strat_rets.append(r["ret_5d"])
            elif r["action"] == "卖出" and r["ret_5d"] is not None:
                strat_rets.append(-r["ret_5d"])
            else:
                strat_rets.append(0.0)
        summary = {
            "mode": "live" if args.live else "mock",
            "n_samples": len(results),
            "n_directional": len(directional),
            "direction_accuracy_pct": round(acc, 1),
            "direction_accuracy_20d_pct": round(acc20, 1),
            "n_directional_20d": len(d20),
            "avg_5d_return_all_pct": round(sum(avg_ret) / len(avg_ret), 2) if avg_ret else None,
            "strategy_avg_5d_pct": round(sum(strat_rets) / len(strat_rets), 2),
            "action_dist": {a: sum(1 for r in results if r["action"] == a)
                            for a in ("买入", "持有", "卖出")},
            "detail": results,
        }
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print("\n" + "=" * 50)
        print(f"方向样本数: {len(directional)}  命中: {hits}  方向准确率(5日): {acc:.1f}%")
        print(f"方向准确率(20日): {acc20:.1f}%  (n={len(d20)})")
        print(f"策略平均5日收益: {summary['strategy_avg_5d_pct']}%  "
              f"(全样本基准: {summary['avg_5d_return_all_pct']}%)")
        print(f"动作分布: {summary['action_dist']}")
        print(f"结果已保存: {args.out}")


if __name__ == "__main__":
    main()
