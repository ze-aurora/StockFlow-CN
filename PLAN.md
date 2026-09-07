# StockFlow-CN 实施计划

> 复刻 TradingAgents-CN 核心架构的简化版多智能体 A 股分析框架

## 一、原项目分析结论（3 个探索代理已完成）

**TradingAgents-CN**（31.6k star，Apache 2.0 开源核心 + 专有 Web）核心 = LangGraph 状态图多智能体流水线：

```
4 个分析师(带工具的 ReAct 循环) → 多空研究员辩论(N轮) → 研究经理裁决(deep LLM)
→ 交易员出计划 → 激进/保守/中性风险辩论(N轮) → 风险经理最终裁决(deep LLM)
→ 信号提取(结构化 JSON 决策)
```

关键设计模式（简化版全部保留）：
1. **节点 = 闭包工厂**：`create_xxx(llm, ...) -> node(state) -> dict`，无基类
2. **共享 TypedDict 状态**：4 份报告 + 两个辩论子状态（history + count）
3. **辩论 = 共享滚动 history + 计数器路由**：`count >= 人数×轮数` 结束
4. **quick/deep 双模型**：高频角色用 quick（便宜快），两个裁决点用 deep（质量）
5. **Toolkit 静态工具类**：LangChain `@tool` + `llm.bind_tools`
6. **条件边三层退出保护**：报告>100字 / 无 tool_calls / 调用计数上限

可砍掉（简化决策）：
- ChromaDB 记忆系统 → 无 key 时原项目本来就会禁用，先不做
- MongoDB/Redis 缓存全家桶 → diskcache 单库替代
- 美股/港股数据源 → 只做 A 股（AKShare 单源）
- Web 后端/前端 → CLI 入口
- 多 LLM provider 工厂 → 只做智谱 GLM（OpenAI 兼容协议），保留 openai provider 备用

## 二、新项目：StockFlow-CN

- 位置：`C:\Users\user\.zcode\workspace\default\stockflow`
- 名称：**StockFlow-CN** —— 轻量级多智能体 A 股投资分析框架
- 数据：AKShare（免费无 key），BaoStock 备用源
- LLM：智谱 GLM（OpenAI 兼容），`glm-4-flash`（quick）+ `glm-4-plus`（deep）
- 编排：LangGraph StateGraph
- 测试：pytest，LLM 网络调用用 mock
- 环境变量：`ZHIPU_API_KEY`（或兼容 `OPENAI_API_KEY`/`OPENAI_BASE_URL`）

## 三、目录结构

```
stockflow/
├── stockflow/                    # 核心包
│   ├── __init__.py              # 导出 TradingGraph, DEFAULT_CONFIG
│   ├── config.py                # DEFAULT_CONFIG dict + 研究深度映射
│   ├── agents/
│   │   ├── __init__.py          # 惰性导出
│   │   ├── state.py             # AgentState, InvestDebateState, RiskDebateState
│   │   ├── analysts/
│   │   │   ├── __init__.py
│   │   │   ├── market_analyst.py        # 技术面（行情+指标）
│   │   │   ├── fundamentals_analyst.py  # 基本面
│   │   │   ├── news_analyst.py         # 新闻
│   │   │   └── social_analyst.py       # 情绪（简版）
│   │   ├── researchers/
│   │   │   ├── __init__.py
│   │   │   ├── bull_researcher.py
│   │   │   └── bear_researcher.py
│   │   ├── managers/
│   │   │   ├── __init__.py
│   │   │   ├── research_manager.py     # deep
│   │   design.py │   │   └── risk_manager.py          # deep
│   │   ├── trader/
│   │   │   ├── __init__.py
│   │   │   └── trader.py
│   │   ├── risk_mgmt/
│   │   │   ├── __init__.py
│   │   │   ├── aggressive_debator.py
│   │   │   ├── conservative_debator.py
│   │   │   └── neutral_debator.py
│   │   └── utils.py             # 辩论 history 管理 + 工具计数
│   ├── dataflows/
│   │   ├── __init__.py
│   │   ├── toolkit.py           # Toolkit: 4 个 @tool 统一工具
│   │   ├── market_data.py       # AKShare 行情 + pandas 技术指标
│   │   ├── fundamentals.py      # 财务摘要
│   │   �            │   ├── news.py            # 东财个股新闻
│   │   ├── cache.py             # diskcache 封装（TTL）
│   │   └── indicators.py        # 纯 pandas 指标库（参考原项目 tools/analysis/indicators.py）
│   ├── graph/
│   │   ├── __init__.py
│   │   ├── setup.py             # StateGraph 组装
│   │   ├── conditional.py        # 路由判断
│   │   ├── propagation.py       # create_initial_state
│   │   └── signal.py            # 决策提取（正则为主，LLM 兜底）
│   └── llm.py                   # create_llm(provider, tier) 工厂
├── main.py                       # 最简示例
├── cli.py                        # 交互式 CLI
├── tests/
│   ├── test_graph_structure.py  # 图结构（无 LLM）
│   ├── test_conditional.py      # 路由逻辑
│   ├── test_indicators.py       # 指标计算
│   │   └── test_e2e_mock.py        # 端到端（mock LLM）
├── requirements.txt
├── pyproject.toml
├── .env.example
└── README.md
```

## 四、状态定义（state.py）

```python
class InvestDebateState(TypedDict):
    history: str; current_response: str; count: int

class RiskDebateState(TypedDict):
    history: str; latest_speaker: str
    current_risky_response: str; current_safe_response: str; current_neutral_response: str
    count: int

class AgentState(MessagesState):
    company_of_interest: str; trade_date: str
    market_report, news_report, fundamentals_report, sentiment_report: str
    market_tool_call_count, news_tool_call_count, ... : int
    investment_debate_state: InvestDebateState
    investment_plan: str; trader_investment_plan: str
    risk_debate_state: RiskDebateState
    final_trade_decision: str
```

## 五、关键实现要点

1. **数据层**：`get_market_data(symbol)` 拉最近 365 日 qfq 日线 → pandas 算 MA5/10/20/60、RSI14、MACD、布林带 → 格式化中文字符串（截近 5 日）。缓存 TTL 1 小时。stockstats 不装。
2. **LLM 层**：`create_llm("glm", "quick"|"deep")` → ChatOpenAI(base_url="https://open.bigmodel.cn/api/paas/v4/", model=glm-4-flash/glm-4-plus)。失败时抛中文错误提示。
3. **分析师节点**：`ChatPromptTemplate | llm.bind_tools(tools)` ReAct 小循环，每分析师最多 3 次工具调用（fundamentals 1 次），报告>100 字退出。
4. **辩论节点**：读 4 报告 + history + 对方 latest_response → `llm.invoke` → 追加 history + count+1。
5. **signal 提取**：正则优先（"最终交易建议: **买入**"），失败 LLM 提取，再失败默认持有。
6. **研究深度映射**：快速(1)→1/1轮、标准(3)→1/2轮、深度(4)→2/2轮、全面(5)→3/3轮。

## 六、执行步骤

1. 搭建骨架 + config + state（30 分钟）
2. 数据层 toolkit + AKShare（重点，防反爬注意 UA）
3. LLM 层
4. 12 个 agent 节点
5. graph 组装 + 信号提取
6. main.py / cli.py / README / .env.example
7. 依赖安装（langgraph, langchain-core, langchain-openai, openai, akshare, pandas, diskcache, python-dotenv, typer, rich, pytest）
8. pytest 全绿（mock LLM 端到端 + 指标单测）
9. 真实 smoke test：如环境有 ZHIPU_API_KEY 跑一次真实分析（600036），无则用 mock 验收

## 七、验收标准

- [ ] `pip install -r requirements.txt` 后 `python main.py` 可跑通（配 key）
- [ ] pytest 全绿（图结构/路由/指标/端到端 mock）
- [ ] 输出 decision dict：{action, target_price, confidence, risk_score, reasoning}
- [ ] README 含架构图、快速开始、与原项目对照说明
