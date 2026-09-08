"""v0.2.4 修复验证：跑 2 个历史错误样本 + 1 个正确样本，检查防护与报告隔离。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

from stockflow.graph.trading_graph import TradingGraph
from stockflow.config import build_config

CASES = [
    ("000858", "2026-06-15", "旧版此处逆势买入→-6.3%反向（应被趋势拦截/不再抄底）"),
    ("601318", "2026-08-10", "旧版此处买入→-2.9%反向"),
    ("600036", "2026-08-24", "旧版此处买入→+1.4%命中（不应误拦）"),
]

config = build_config(research_depth=2)
ta = TradingGraph(config=config)
for ticker, date, note in CASES:
    print(f"\n===== {ticker} @ {date} =====")
    print(f"背景: {note}", flush=True)
    _, decision = ta.propagate(ticker, date)
    print(f"决策: {decision['action']} conf={decision.get('confidence'):.2f} "
          f"agree={decision.get('agreement', 1.0)}", flush=True)
    if 'action_original' in decision:
        print(f"  [趋势拦截] {decision['action_original']} → 持有", flush=True)
    # 检查报告隔离：四份报告应各不相同
    import pathlib
    base = pathlib.Path('results') / ticker / date
    reports = {}
    for k in ('market_report', 'news_report', 'fundamentals_report', 'sentiment_report'):
        p = base / f"{k}.md"
        if p.exists():
            reports[k] = p.read_text(encoding='utf-8')
    vals = list(reports.values())
    uniq = len(set(vals)) == len(vals)
    print(f"  报告隔离: {len(reports)}份报告 {'各不相同 ✓' if uniq and len(vals) > 1 else '存在复制品 ✗'}", flush=True)
    for k, v in reports.items():
        has_news = '发布时间' in v
        has_fin = 'PE' in v or '净利润' in v or '财务' in v
        tag = ('含新闻数据' if k == 'news_report' and has_news else
               '含财务数据' if k == 'fundamentals_report' and has_fin else
               '数据缺失(如实降级)' if '数据缺失' in v or '无法' in v or '暂无' in v else '纯文本')
        print(f"    {k}: {len(v)}字 [{tag}]", flush=True)
