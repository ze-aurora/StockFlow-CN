"""v0.2.4 A/B 对照回测：与 44.7% 基线完全同样本池（8股×8时点 05-18~08-24）。

不含 09-01（增量时点数据窗口仅 5 日，且市场风格不同，保持可比性）。
"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass
from backtest import load_history, forward_returns, technical_signal, grade, run_live_analysis

# 与 backtest_live_8stocks.json 完全一致
STOCKS = ["600036", "601318", "600519", "000858", "600887",
          "000333", "601899", "600276"]
DATES = ["2026-05-18", "2026-06-01", "2026-06-15", "2026-06-29",
         "2026-07-13", "2026-07-27", "2026-08-10", "2026-08-24"]

out = []
for t in STOCKS:
    for d in DATES:
        print(f"--- {t} @ {d} ---", flush=True)
        rows_all = load_history(t, d, extra_forward_days=40)
        if not rows_all:
            print("  行情拉取失败，跳过", flush=True)
            continue
        idx = max(i for i, r in enumerate(rows_all) if r["日期"] <= d)
        rows = rows_all[:idx + 1]
        fr = forward_returns(rows_all, d)
        sig = technical_signal(rows)
        decision = run_live_analysis(t, d)
        a, c = decision["action"], decision.get("confidence", 0.5)
        g = grade(a, fr["next_5d"])
        guard = "trend" if "action_original" in decision else ""
        out.append({"ticker": t, "date": d, "action": a, "confidence": c,
                    "agreement": decision.get("agreement", 1.0), "guard": guard,
                    "ret_1d": fr["next_1d"], "ret_5d": fr["next_5d"], "ret_20d": fr["next_20d"],
                    "grade": g})
        print(f"  决策: {a} (conf={c:.2f}) {'['+guard+']' if guard else ''} → 5日后 {g}", flush=True)
        Path("ab_progress.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

if out:
    dirn = [r for r in out if r["grade"] in ("命中", "反向", "平")]
    hits = sum(1 for r in dirn if r["grade"] == "命中")
    d20 = [r for r in out if r["ret_20d"] is not None and r["action"] in ("买入", "卖出")]
    hits20 = sum(1 for r in d20 if ((r["action"] == "买入" and r["ret_20d"] > 1) or (r["action"] == "卖出" and r["ret_20d"] < -1)))
    strat = [r["ret_5d"] if (r["action"] == "买入" and r["ret_5d"] is not None)
             else (-r["ret_5d"] if (r["action"] == "卖出" and r["ret_5d"] is not None) else 0.0) for r in out]
    summary = {"mode": "live-v0.2.4", "n_samples": len(out), "n_directional": len(dirn),
               "direction_accuracy_pct": round(hits / len(dirn) * 100, 1) if dirn else 0,
               "direction_accuracy_20d_pct": round(hits20 / len(d20) * 100, 1) if d20 else 0,
               "n_directional_20d": len(d20),
               "strategy_avg_5d_pct": round(sum(strat) / len(strat), 2),
               "action_dist": {a: sum(1 for r in out if r["action"] == a) for a in ("买入", "持有", "卖出")},
               "detail": out}
    Path("backtest_live_v024.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + "=" * 50)
    print(f"方向样本 {len(dirn)} 命中 {hits} 准确率 {hits/len(dirn)*100:.1f}%  (基线 v0.2.0: 44.7%)")
    print(f"20日准确率 {hits20/len(d20)*100:.1f}% (基线 52.5%)  策略5日 {summary['strategy_avg_5d_pct']}% (基线 -0.13%)")
    print("已保存: backtest_live_v024.json")
