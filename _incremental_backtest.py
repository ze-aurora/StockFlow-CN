"""增量回测：只跑 2026-09-01 新时点（修复前视偏差后的验证集）。

8 只股票 × 1 时点 = 8 个真实 LLM 决策。5 日评估窗口 = 09-02..09-08（数据已到位）。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from backtest import (load_history, forward_returns, technical_signal,
                      grade, run_live_analysis, _STOCKS)

DATE = "2026-09-01"
STOCKS = _STOCKS[:8]  # 与 live 8 股版可比：同 8 只
out = []
for t in STOCKS:
    print(f"--- {t} @ {DATE} ---", flush=True)
    rows_all = load_history(t, DATE, extra_forward_days=10)
    if not rows_all:
        print("  行情拉取失败，跳过", flush=True)
        continue
    idx = max(i for i, r in enumerate(rows_all) if r["日期"] <= DATE)
    rows = rows_all[:idx + 1]
    fr = forward_returns(rows_all, DATE)
    sig = technical_signal(rows)
    print(f"  收盘 {sig.get('close')}, 5日涨幅 {sig.get('chg_5d_pct', 0):.1f}%, "
          f"后5日实际 {fr['next_5d'] if fr['next_5d'] is not None else 'N/A'}%", flush=True)
    decision = run_live_analysis(t, DATE)
    a, c = decision["action"], decision.get("confidence", 0.5)
    g = grade(a, fr["next_5d"])
    out.append({"ticker": t, "date": DATE, "action": a, "confidence": c,
                "agreement": decision.get("agreement", 1.0),
                "ret_1d": fr["next_1d"], "ret_5d": fr["next_5d"], "ret_20d": fr["next_20d"],
                "grade": g})
    print(f"  决策: {a} (conf={c:.2f}, agree={decision.get('agreement')}) → 5日后 {g}", flush=True)

if out:
    dirn = [r for r in out if r["grade"] in ("命中", "反向", "平")]
    hits = sum(1 for r in dirn if r["grade"] == "命中")
    acc = hits / len(dirn) * 100 if dirn else 0
    print("\n" + "=" * 50)
    print(f"09-01 增量: 方向样本 {len(dirn)} 命中 {hits} 准确率 {acc:.1f}%")
    print(f"动作分布: { {a: sum(1 for r in out if r['action']==a) for a in ('买入','持有','卖出')} }")
    Path("backtest_incremental_0901.json").write_text(
        json.dumps({"date": DATE, "detail": out,
                     "direction_accuracy_pct": round(acc, 1),
                     "n_directional": len(dirn)}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print("已保存: backtest_incremental_0901.json")
