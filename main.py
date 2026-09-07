# 最简示例（对齐原项目 main.py 的用法）
"""运行前：复制 .env.example 为 .env 并填入你的智谱 API key。"""

from dotenv import load_dotenv

load_dotenv()  # 读取 .env 里的 ZHIPU_API_KEY

from stockflow import TradingGraph

ta = TradingGraph(debug=True)

state, decision = ta.propagate("600036", "2026-09-04")

print("\n" + "=" * 60)
print("最终决策:")
for k, v in decision.items():
    print(f"  {k}: {v}")
