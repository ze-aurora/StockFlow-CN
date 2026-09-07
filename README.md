# StockFlow-CN

轻量级多智能体 A 股投资分析框架 —— 复刻 [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN) 核心架构的简化实现。

多角色 AI 智能体协作完成一次股票分析：**4 个分析师（带数据工具）→ 多空研究员辩论 → 研究经理裁决 → 交易员出方案 → 激进/保守/中性三方风险辩论 → 风险经理最终裁决 → 结构化决策输出**。

> ⚠️ 免责声明：本工具仅提供数据分析，不构成任何投资建议。分析结果由 AI 生成，仅供参考。

## 架构

```
                        ┌─────────────────────────────────────┐
                        │  4 个分析师（quick LLM + 数据工具）    │
                        │  技术面 ─ 基本面 ─ 新闻 ─ 情绪        │
                        │  （各自 ReAct 小循环调用 AKShare 工具）│
                        └────────────────┬────────────────────┘
                                         ▼
                        ┌─────────────────────────────────────┐
                        │  多空辩论（Bull ⇄ Bear，N 轮）        │
                        │  共享滚动 history + 互相反驳         │
                        └────────────────┬────────────────────┘
                                         ▼
                        研究经理（deep LLM）→ 裁决 + 给交易员的计划
                                         ▼
                        交易员（quick LLM）→ 可执行交易方案
                                         ▼
                        ┌─────────────────────────────────────┐
                        │  风险辩论（激进 → 保守 → 中性，N 轮）  │
                        └────────────────┬────────────────────┘
                                         ▼
                        风险经理（deep LLM）→ 最终交易决策
                                         ▼
                        信号提取 → {action, target_price, confidence, risk_score, reasoning}
```

**与原项目对照**（保留 / 简化的设计）：

| 设计 | 原项目 | StockFlow-CN |
|---|---|---|
| 编排 | LangGraph StateGraph | 相同 |
| 节点模式 | 闭包工厂 `create_xxx(llm)` | 相同 |
| 辩论机制 | 共享 history + count 路由 | 相同 |
| quick/deep 双模型 | glm/gpt 等多 provider | 只保留 glm + openai 兼容 |
| 数据源 | AKShare/Tushare/BaoStock/美股全家桶 | AKShare 单源（免费无 key） |
| 技术指标 | 纯 pandas（中国式 MACD/RSI） | 相同（另加 KDJ） |
| 记忆系统 | ChromaDB 向量检索 | 未实现（原项目无 key 时也会禁用） |
| 缓存 | Mongo/Redis/文件三层 | diskcache 单层 TTL |
| 界面 | FastAPI + Vue + CLI | 仅 CLI |
| 辩论轮数 × 研究深度 | 5 档深度映射 | 相同映射 |

## 快速开始

```bash
# 1. 安装依赖（Python >= 3.10）
pip install -r requirements.txt

# 2. 配置 API key（智谱免费申请: https://open.bigmodel.cn）
copy .env.example .env    # Windows
# 编辑 .env 填入 ZHIPU_API_KEY=xxxx

# 3. 跑一次分析（600036 = 招商银行）
python main.py

# 或交互式 CLI
python cli.py analyze
```

**最简代码**：

```python
from dotenv import load_dotenv
load_dotenv()

from stockflow import TradingGraph

ta = TradingGraph()                      # 默认: glm-4-flash + glm-4-plus
state, decision = ta.propagate("600036", "2026-09-04")
print(decision)
# {'ticker': '600036', 'action': '买入/持有/卖出', 'target_price': 45.6,
#  'confidence': 0.75, 'risk_score': 0.4, 'reasoning': '...'}
```

**研究深度**（辩论轮数映射）：

```python
ta = TradingGraph(research_depth=1)   # 快速: 多空1轮+风险1轮（8 次辩手发言）
ta = TradingGraph(research_depth=4)   # 深度: 多空2轮+风险2轮
ta = TradingGraph(selected_analysts=["market", "fundamentals"])  # 只用 2 个分析师
```

## 输出

每次分析在 `results/<ticker>/<date>/` 落盘：

- `decision.json` — 结构化决策
- `market_report.md` / `fundamentals_report.md` / `news_report.md` / `sentiment_report.md` — 4 份分析师报告
- `investment_plan.md` — 研究经理裁决
- `trader_investment_plan.md` — 交易员方案
- `final_trade_decision.md` — 最终决策全文

## 运行成本

一次默认配置（深度 1、全分析师）的分析约 15 次 LLM 调用：`glm-4-flash`（分析师×4 + 辩手×5 + 交易员×1）+ `glm-4-plus`（裁决×2）。glm-4-flash 免费，实际成本极低。数据侧 AKShare 免费无 key。

## 项目结构

```
stockflow/
├── stockflow/
│   ├── config.py                 # 默认配置 + 研究深度映射
│   ├── llm.py                    # LLM 工厂（OpenAI 兼容: glm/openai/deepseek/qwen）
│   ├── agents/
│   │   ├── state.py              # AgentState + 两个辩论子状态
│   │   ├── analysts.py           # 4 个分析师（ReAct 工具循环）
│   │   ├── researchers.py        # 多空研究员
│   │   ├── managers.py           # 研究经理 / 交易员 / 风险经理
│   │   ├── risk_mgmt.py          # 3 个风险辩手
│   │   └── utils.py              # 辩论 history 辅助
│   ├── dataflows/
│   │   ├── akshare_source.py     # 行情/基本面/新闻/情绪 数据接口
│   │   ├── indicators.py         # 纯 pandas 技术指标
│   │   ├── toolkit.py            # @tool 工具类
│   │   └── cache.py              # diskcache TTL 缓存
│   └── graph/
│       ├── trading_graph.py      # TradingGraph 主类 + 信号提取
│       └── conditional.py        # 条件路由
├── main.py                        # 最简示例
├── cli.py                         # 交互式 CLI
├── tests/                         # pytest（含 mock LLM 端到端）
├── requirements.txt
├── pyproject.toml
└── .env.example
```

## 测试

```bash
pytest tests/ -v
```

测试不消耗 API key、不依赖网络数据源（LLM 与 AKShare 均 mock）。

## 致谢

- [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN)（hsliuping）— 架构蓝本
- [TradingAgents](https://github.com/TauricResearch/TradingAgents)（TauricResearch / 密歇根大学）— 原始论文与框架
- [AKShare](https://github.com/akfamily/akshare) — 数据源

## 许可

Apache 2.0（本项目独立实现，未复制原项目专有代码；仅复用其公开 Apache 2.0 部分的架构思想）。
