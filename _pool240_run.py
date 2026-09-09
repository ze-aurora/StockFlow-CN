"""240 池扩量回测：剩余 176 样本（flash 全档免费配置），周期性落盘进度。"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass
import os
os.environ.setdefault("SF_DEEP_MODEL", "glm-4-flash")  # 免费档续跑

from backtest import load_history, forward_returns, grade, run_live_analysis

PROGRESS = "pool240_progress.json"
done = json.load(open(PROGRESS, encoding="utf-8")) if Path(PROGRESS).exists() else []
done_keys = {(r["ticker"], r["date"]) for r in done}
remaining = json.load(open("_remaining_176.json", encoding="utf-8"))
todo = [k for k in remaining if (k["ticker"], k["date"]) not in done_keys]
print(f"已完成 {len(done)}，本次续跑 {len(todo)}", flush=True)

out = list(done)
for i, item in enumerate(todo):
    t, dt = item["ticker"], item["date"]
    print(f"--- [{i+1}/{len(todo)}] {t} @ {dt} ---", flush=True)
    rows_all = load_history(t, dt, extra_forward_days=40)
    if not rows_all:
        print("  行情拉取失败，跳过", flush=True)
        continue
    idx = max(j for j, r in enumerate(rows_all) if r["日期"] <= dt)
    rows = rows_all[:idx + 1]
    fr = forward_returns(rows_all, dt)
    decision = run_live_analysis(t, dt)
    a, c = decision["action"], decision.get("confidence", 0.5)
    g = grade(a, fr["next_5d"])
    out.append({"ticker": t, "date": dt, "action": a, "confidence": c,
                "agreement": decision.get("agreement", 1.0),
                "guard": "trend" if "action_original" in decision else "",
                "ret_1d": fr["next_1d"], "ret_5d": fr["next_5d"], "ret_20d": fr["next_20d"],
                "grade": g})
    print(f"  决策: {a} (conf={c:.2f}) → 5日后 {g}", flush=True)
    Path(PROGRESS).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

dirn = [r for r in out if r["grade"] in ("命中", "反向", "平")]
hits = sum(1 for r in dirn if r["grade"] == "命中")
print("\n" + "=" * 50)
print(f"当前累计 {len(out)} 样本；方向样本 {len(dirn)} 命中 {hits} 准确率 {hits/len(dirn)*100:.1f}%", flush=True)
Path("backtest_pool240.json").write_text(json.dumps(
    {"detail": out, "n_samples": len(out)}, ensure_ascii=False, indent=2), encoding="utf-8")
print("已保存: backtest_pool240.json", flush=True)
