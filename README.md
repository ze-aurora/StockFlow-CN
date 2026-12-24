# StockFlow-CN

轻量级多智能体 A 股投资分析框架 —— 复刻 [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN) 核心架构的简化实现（基于其最新开源版 v1.1.0 的架构分析）。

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

## v0.2.0 准确率与稳定性增强

基于全网调研（多智能体金融框架提准实践）+ 与 Hermes（gpt-oss-20b）方案研讨，新增 5 项增强：

| 增强 | 说明 | 来源 |
|---|---|---|
| **多时间框架分析** | 行情数据输出 1D/5D/20D/60D 四窗口涨跌 + 60 日均线方向/溢价率，防止短期信号误导 | Hermes 建议 #1（分析师报告提升） |
| **量价背离检测** | 价格涨但量缩 / 价格跌但放量时自动输出 ⚠️ 警示，提升反转点把握 | Hermes 建议 #2 |
| **结构化裁决** | 风险经理输出末行强制 JSON schema，解析校验 + 正则兜底双通道 | Hermes TOP3 之 1（复杂度低收益高） |
| **自洽性投票** | 最终裁决独立采样 3 次多数表决：动作取众数、数值取中位数，输出一致率 | Hermes TOP3 之 2（自洽性/Self-Consistency） |
| **温度分层** | 裁决点温度 0.2（稳定），分析/辩手 0.7（多样性） | Hermes TOP3 之 3（采样策略） |
| **双数据源 + 网络韧性** | 东财（AKShare）失败自动切腾讯行情备用源；指数退避重试；全源失败优雅降级为提示文本，流水线不中断 | 稳定性实测（部分网络环境东财接口被阻断） |

配置开关（都有合理默认，无需手动设置）：

```python
ta = TradingGraph(
    voting_enabled=True,     # 自洽性投票（默认开）
    voting_samples=3,        # 采样次数
    structured_decision=True, # 结构化 JSON 裁决（默认开）
)
```

决策输出新增 `agreement` 字段（投票一致率，1.0 = 三次采样完全一致，越低越应谨慎）。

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

测试不消耗 API key、不依赖网络数据源（LLM 与 AKShare 均 mock）。覆盖：图结构/路由逻辑/指标计算/信号提取/投票与 JSON 解析/重试与降级/备用源切换/端到端流水线（52 项）。

## 版本说明

- **v0.2.0（当前）**：准确率与稳定性增强（多时间框架、量价背离、结构化裁决、自洽性投票、温度分层、双数据源容灾）
- **v0.1.0**：初始版本，复刻 TradingAgents-CN v1.1.0（其最新开源版）核心架构
- 原项目 v2.0/v3.0 未开源（截至 2026-09 其 GitHub 主干为 v1.1.0，2026-07-24 最后提交），本框架基于的即为最新开源版

## 致谢

- [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN)（hsliuping）— 架构蓝本
- [TradingAgents](https://github.com/TauricResearch/TradingAgents)（TauricResearch / 密歇根大学）— 原始论文与框架
- [AKShare](https://github.com/akfamily/akshare) — 数据源

## 许可

Apache 2.0（本项目独立实现，未复制原项目专有代码；仅复用其公开 Apache 2.0 部分的架构思想）。

## 回测（v0.2.1 新增）

```bash
python backtest.py                # Mock 模式（无需 key）：管线验证 + 纯技术规则基线
python backtest.py --live         # Live 模式（需 ZHIPU_API_KEY）：真实 12 智能体回测
python backtest.py --samples 5    # 只跑前 5 只股票（6 时点/只）
```

- **样本**：10 只跨行业 A 股（招行/平安/茅台/平安银行/五粮液/宁德/比亚迪/紫金/美的/伊利）× 6 个时点（2026-06~08）= 60 个决策
- **防前视**：分析只见决策日之前的数据；评估单独拉决策日后数据对比 1/5/20 日真实涨跌
- **Mock 基线结果**（纯技术动量规则，供 LLM 框架对照）：方向准确率 36%（5日）/ 33%（20日），策略平均 5 日收益 -0.4%（全样本基准 -0.11%）——**朴素追涨杀跌在近期震荡市中系统性亏损**，这是多智能体框架必须击败的参照系
- 输出 `backtest_results.json`：逐样本决策/收益/评级 + 汇总统计

## 许可

本项目以 Apache 2.0 许可发布（见 [LICENSE](LICENSE)）。`_archive/TradingAgentsCN-20261022/` 为 [TradingAgents-CN](https://github.com/hsliuping/TradingAgents-CN)（Apache 2.0）的存档，其版权归原项目作者所有。
