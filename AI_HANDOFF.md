# AI 交接文档

> 给接手的 AI 助手：先读完本文件再动任何东西。最后更新：2026-11-14。

## 一、项目是什么

**StockFlow-CN** —— 轻量级多智能体 A 股投资分析框架，复刻 TradingAgents-CN 核心架构的简化实现。

流水线：4 个分析师（技术面/基本面/新闻/情绪，带 AKShare 工具）→ 多空研究员辩论（N 轮）→ 研究经理裁决 → 交易员出交易方案 → 激进/保守/中性三方风险辩论 → 风险经理最终裁决 → 结构化 JSON 决策（`{action, target_price, confidence, risk_score, reasoning}`）。

技术栈：Python ≥3.10、LangGraph 状态图、Quick/Deep 双模型（默认智谱 GLM，OpenAI 兼容协议）、AKShare 免费数据源、diskcache 本地缓存。详见 `README.md` 与 `PLAN.md`。

## 二、目录结构

| 路径 | 内容 |
|---|---|
| `main.py` / `cli.py` | 入口：单次分析 / 交互式 CLI（`python cli.py analyze`） |
| `stockflow/` | 框架本体：agents、graph、dataflows、llm 工厂 |
| `webapp/` | Web 服务（FastAPI，默认 3000 端口） |
| `tests/` | pytest 测试 |
| `backtest.py` | 回测（Mock 模式无需 key / `--live` 真实 LLM） |
| `joinquant/` | **聚宽 7 策略代写委托的交付物**：两版小市值策略源码（`小市值策略.py`、`小市值策略_优化版.py`）、回测截图、指标 txt、`summary.md` / `summary_optimized.md` |
| `_archive/TradingAgentsCN-20261022/` | TradingAgentsCN 3.0.0-beta.4 的归档副本（配置模板、文档、课程材料），仅作参考，不参与运行 |

聚宽交付的实际回测口径（10 年 2016-10-29 ~ 2026-10-28，10 万本金，基准沪深300）：
- 交付版：策略收益 +115.33%，年化 8.22%，最大回撤 56.53%
- 优化版：策略收益 +82.26%，年化 6.38%，最大回撤 35.31%（2026 年转正，近 1 年 +17.3%）
- 数字以 `joinquant/summary*.md` 为准，勿在对话里凭记忆复述。

## 三、运行方式

```bash
pip install -r requirements.txt          # 或 pip install -e ".[dev]"
copy .env.example .env                   # 填 ZHIPU_API_KEY（https://open.bigmodel.cn 免费申请）
python main.py                           # 跑一次分析（默认 600036 招商银行）
python cli.py analyze                    # 交互式 CLI
python backtest.py                       # Mock 回测（无需 key）
python backtest.py --live --samples 5    # 真实 LLM 回测（需 key）
pytest                                   # 跑测试
```

## 四、Git 与 GitHub 现状（重要）

- 本地仓库：`D:\StockFlow`，分支 `master`，remote `origin = https://github.com/Z666601/StockFlow-CN.git`
- 最后成功推送：commit `443b3ab`「add joinquant commission deliverables and TradingAgentsCN archive」
- **2026-11-14 当晚，GitHub 账号 Z666601 被 suspended**：API 全部返回 `Sorry. Your account was suspended`，仓库对外 404。已用注册邮箱 （注册邮箱） 向 support@github.com 发送英文申诉邮件（投递成功），等待回复（一般 24–48 小时）。
- 账号恢复前：**不要重复申诉、不要反复尝试推送**。本地工作不受影响，可继续开发。
- 恢复后：先验证 `gh api user` 正常，再 `git push origin master`。

## 五、安全红线（务必遵守）

1. **`_archive/TradingAgentsCN-20261022/keys/` 绝不进仓库**：里面是 env 模板 + 真实密钥备份（含火山引擎 ark key、MongoDB 默认口令）。.gitignore 已排除整个 `keys/`。
2. `config/settings.json` 里的火山引擎 API key 已脱敏为 `ark-YOUR_API_KEY_HERE`。**不要从本地备份文件把真实 key 填回这个文件并提交**——2026-11-14 正是因为真实 key 被 GitHub Push Protection 拦截才引出一连串事件。
3. 已排除：`__pycache__/`、`*.pyc`、`*.log`、`data/`、`results/`、`.env`、`*.tmp`。新增敏感文件先确认 `.gitignore` 覆盖。
4. 推送前自查：`git diff --cached | grep -iE 'key|secret|token|password'`。
5. 若 key 曾出现在推送尝试里（即使被拦截），该 key 应视为已泄露，去服务商控制台轮换。

## 六、已知问题 / 待办

- GitHub 账号停用申诉中（见第四节）。
- 上次修复过的问题：`settings.json` 密钥脱敏、旧版 zip 与远端一致性核对（449 个跟踪文件）。
- 回测数据（`backtest_*.json`、`pool240_progress.json` 等）是历史产物，仅供对照，不必重新生成。
