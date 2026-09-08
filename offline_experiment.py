# 扩量离线实验：30 股 × 8 时点 = 240 样本上重新验证与调优决策规则
"""一次性脚本：拉取全部样本数据 → 特征工程 → 多规则对比 → 输出最优参数。
不依赖 LLM。运行约 2-3 分钟（腾讯源限速点间有 sleep 重试）。
"""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent

STOCKS = [
    # 大盘蓝筹（金融/消费/医药/能源/科技，沪深跨行业）
    "600036", "601318", "600519", "000858", "600887",
    "000333", "601899", "600276", "000001", "601012",
    # 成长/中盘
    "300750", "002594", "002415", "603259", "000725",
    "002714", "600309", "601127", "002352", "300059",
    # 周期/制造/公用
    "600028", "601088", "600900", "601668", "600585",
    "000651", "600690", "002230", "601138", "600009",
]
DATES = ["2026-05-18", "2026-06-01", "2026-06-15", "2026-06-29",
         "2026-07-13", "2026-07-27", "2026-08-10", "2026-08-24"]


def build_features():
    """每股一次拉取全区间数据，再在各时点切片（省网络调用）。"""
    all_rows = {}
    for s in STOCKS:
        for attempt in range(3):
            df = _fetch_ohlc_tencent(s, "2025-05-01", "2026-09-20")
            if df is not None:
                all_rows[s] = df.sort_values("日期").to_dict("records")
                break
            time.sleep(2)
        print(f"{s}: {'OK' if s in all_rows else 'FAIL'} ({len(all_rows.get(s, []))} 天)")

    feats = []
    for s, rows in all_rows.items():
        dates = [r["日期"] for r in rows]
        for d in DATES:
            # 决策日索引（<= d 的最近交易日）
            idx = None
            for i in range(len(dates) - 1, -1, -1):
                if dates[i] <= d:
                    idx = i
                    break
            if idx is None or idx < 60:
                continue
            closes = [r["收盘"] for r in rows[:idx + 1]]
            vols = [r["成交量"] for r in rows[:idx + 1]]
            last = closes[-1]
            ma5 = sum(closes[-5:]) / 5
            ma20 = sum(closes[-20:]) / 20
            ma60 = sum(closes[-60:]) / 60
            f = {
                "ticker": s, "date": d,
                "close": last,
                "dev_ma5": (last / ma5 - 1) * 100,
                "dev_ma20": (last / ma20 - 1) * 100,
                "dev_ma60": (last / ma60 - 1) * 100,
                "chg_5d": (last / closes[-6] - 1) * 100,
                "chg_20d": (last / closes[-21] - 1) * 100,
                "vol_ratio": (sum(vols[-5:]) / 5) / (sum(vols[-20:]) / 20),
                "above_ma60": last > ma60,
            }
            # 未来收益
            for horizon, key in ((1, "ret_1d"), (5, "ret_5d"), (20, "ret_20d")):
                if idx + horizon < len(rows):
                    f[key] = (rows[idx + horizon]["收盘"] / last - 1) * 100
                else:
                    f[key] = None
            if f["ret_5d"] is not None:
                feats.append(f)
    print(f"\n总样本: {len(feats)} / {len(STOCKS) * len(DATES)}")
    Path("offline_features.json").write_text(json.dumps(feats, ensure_ascii=False), encoding="utf-8")
    return feats


def grade(action, ret5):
    if action == "买入":
        return "命中" if ret5 > 1 else ("反向" if ret5 < -1 else "平")
    if action == "卖出":
        return "命中" if ret5 < -1 else ("反向" if ret5 > 1 else "平")
    return "中性"


def evaluate(feats, rule, name):
    hits = tot = 0
    sret5, sret20 = [], []
    for f in feats:
        act = rule(f)
        if act is None:
            continue
        tot += 1
        if grade(act, f["ret_5d"]) == "命中":
            hits += 1
        sign = 1 if act == "买入" else -1
        sret5.append(sign * f["ret_5d"])
        if f["ret_20d"] is not None:
            sret20.append(sign * f["ret_20d"])
    acc = hits / tot * 100 if tot else 0
    a5 = sum(sret5) / len(sret5) if sret5 else 0
    a20 = sum(sret20) / len(sret20) if sret20 else 0
    print(f"{name}: n={tot} 5日acc={acc:.1f}% 平均5日={a5:+.2f}% 平均20日={a20:+.2f}%")
    return {"name": name, "n": tot, "acc": round(acc, 1),
            "avg5": round(a5, 2), "avg20": round(a20, 2)}


if __name__ == "__main__":
    if Path("offline_features.json").exists():
        feats = json.loads(Path("offline_features.json").read_text(encoding="utf-8"))
        print(f"加载缓存特征: {len(feats)} 样本")
    else:
        feats = build_features()

    print(f"\n全样本后5日平均: {sum(f['ret_5d'] for f in feats) / len(feats):+.2f}%\n")
    print("=== 规则对比 ===")

    # 基线：原动量
    evaluate(feats, lambda f: "买入" if (f["chg_5d"] > 0 and f["dev_ma20"] > 0 and f["vol_ratio"] > 0.8)
            else ("卖出" if (f["chg_5d"] < -3) or f["chg_5d"] < -8 else None) if f["chg_5d"] < -3 or f["chg_5d"] < -8 else None
            if not (f["chg_5d"] > 0 and f["dev_ma20"] > 0 and f["vol_ratio"] > 0.8) else "买入",
            "基线动量")

    # v2 规则（当前 mock）
    evaluate(feats, lambda f: "买入" if f["dev_ma20"] < -4
            else ("卖出" if f["dev_ma20"] > 6 else None),
            "v2 均值回归(-4/+6)")

    # 参数扫描
    print("\n=== 参数扫描（20日线偏离阈值）===")
    best = None
    for buy_th in (-2, -3, -4, -5, -6, -7):
        for sell_th in (4, 5, 6, 8, 10):
            r = evaluate(feats,
                         (lambda b, s: lambda f: "买入" if f["dev_ma20"] < b
                          else ("卖出" if f["dev_ma20"] > s else None))(buy_th, sell_th),
                         f"  买<{buy_th} 卖>{sell_th}")
            if best is None or (r["n"] >= 15 and r["acc"] + r["avg5"] > best["acc"] + best["avg5"]):
                if r["n"] >= 15:
                    best = r
    print(f"\n最优: {best}")
