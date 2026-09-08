"""A/B 回测续跑：跳过已完成样本（ab_progress.json 34 个），跑剩余 30 个。"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass
from backtest import load_history, forward_returns, grade, run_live_analysis

STOCKS = ["600036", "601318", "600519", "000858", "600887",
          "000333", "601899", "600276"]
DATES = ["2026-05-18", "2026-06-01", "2026-06-15", "2026-06-29",
         "2026-07-13", "2026-07-27", "2026-08-10", "2026-08-24"]

done = json.load(open("ab_progress.json", encoding="utf-8"))
done_keys = {(r["ticker"], r["date"]) for r in done}
print(f"已完成 {len(done_keys)}，续跑剩余...", flush=True)

out = list(done)
for t in STOCKS:
    for dt in DATES:
        if (t, dt) in done_keys:
            continue
        print(f"--- {t} @ {dt} ---", flush=True)
        rows_all = load_history(t, dt, extra_forward_days=40)
        if not rows_all:
            print("  行情拉取失败，跳过", flush=True)
            continue
        idx = max(i for i, r in enumerate(rows_all) if r["日期"] <= dt)
        rows = rows_all[:idx + 1]
        fr = forward_returns(rows_all, dt)
        decision = run_live_analysis(t, dt)
        a, c = decision["action"], decision.get("confidence", 0.5)
        g = grade(a, fr["next_5d"])
        guard = "trend" if "action_original" in decision else ""
        out.append({"ticker": t, "date": dt, "action": a, "confidence": c,
                    "agreement": decision.get("agreement", 1.0), "guard": guard,
                    "ret_1d": fr["next_1d"], "ret_5d": fr["next_5d"], "ret_20d": fr["next_20d"],
                    "grade": g})
        print(f"  决策: {a} (conf={c:.2f}) → 5日后 {g}", flush=True)
        Path("ab_progress.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

# 汇总
dirn = [r for r in out if r["grade"] in ("命中", "反向", "平")]
hits = sum(1 for r in dirn if r["grade"] == "命中")
print("\n" + "=" * 50)
print(f"完成 {len(out)}/64；方向样本 {len(dirn)} 命中 {hits} 准确率 {hits/len(dirn)*100:.1f}% (基线 44.7%)")
Path("backtest_live_v024.json").write_text(json.dumps(
    {"detail": out, "n_samples": len(out), "n_directional": len(dirn),
     "direction_accuracy_pct": round(hits / len(dirn) * 100, 1)},
    ensure_ascii=False, indent=2), encoding="utf-8")
print("已保存: backtest_live_v024.json")
