# StockFlow-CN Web · 多用户可视化分析网站

复刻 TradingAgents-CN 的多智能体 A 股分析框架的 Web 界面。

## 特性

- **登录链接即身份**：每个用户一个专属链接（`http://服务器:8823/?token=xxxxx`），
  把链接发给谁，谁就能用——无需注册、无需账号体系
- **数据严格隔离**：用户 A 的历史决策、分析任务对用户 B 完全不可见（API 层按 token 校验）
- **API key 不落盘**：用户自带的 LLM key 只在服务器内存（会话对象）中存活，
  不写文件、不进日志、不缓存；分析结果同样只存内存，**重启进程即清空**
- **完整多智能体流水线**：4 分析师（带 AKShare/腾讯行情工具）→ 多空辩论 →
  研究经理 → 交易员 → 风险三方辩论 → 风险经理裁决（自洽性投票 + 结构化决策）
- **可视化**：K线（KLineCharts，A股红涨绿跌）、置信度/风险/一致率仪表、
  7 份分析报告分页展示、历史决策表

## 启动

```bash
cd stockflow项目根目录
py -m uvicorn webapp.main:web --host 0.0.0.0 --port 8823
```

打开 `http://127.0.0.1:8823`（局域网用户用 `http://你的IP:8823`）。
首次访问页面会自动生成一个专属 token 并写入链接，把带 token 的完整链接分享给其他人即可。

## 使用流程

1. **配置引擎**：选择提供商（智谱/DeepSeek/OpenAI/通义），粘贴自己的 API key → 保存配置
   （智谱 key 在 open.bigmodel.cn 免费申请，glm-4-flash 模型免费）
2. **发起分析**：输入 6 位 A 股代码（如 600036）→ 开始分析 → 等待 2-5 分钟
3. **查看结果**：最终决策卡片（动作/置信度/风险/一致率/仓位建议）+ K线 + 7 份报告
4. **历史记录**：本链接的所有历史决策列表，可点"查看"回看完整报告

## API 一览（供前端/集成参考）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/session/{token}` | 会话状态（是否已配 key、历史条数） |
| POST | `/api/session/{token}/llm-config` | 保存该用户的 LLM 配置（仅内存） |
| POST | `/api/session/{token}/reset` | 清空该用户会话（key+历史） |
| POST | `/api/analyze/{token}` | 提交分析任务 `{ticker, trade_date?}` |
| GET | `/api/task/{token}/{task_id}` | 任务状态轮询 |
| GET | `/api/report/{token}/{task_id}` | 完整报告（决策+7份报告） |
| GET | `/api/history/{token}` | 该用户历史列表 |
| GET | `/api/quote/{ticker}` | 公开行情快照+市况（无用户数据） |

## 架构说明

```
webapp/
├── main.py           # 入口：挂 API 路由 + 托管 index.html（单进程）
├── server.py         # FastAPI：会话/任务/隔离逻辑（全内存）
└── static/index.html # 单页应用（CDN React+Babel in-browser 编译，无构建链）
```

- **会话隔离**：`_SESSIONS[token] = {llm_config, history[]}`，所有数据仅在内存
- **任务隔离**：`_TASKS[task_id] = {token, ...}`，读取时校验 token 归属（跨用户 404）
- **并发**：全局线程池（4 worker）+ 用户级串行锁（同用户排队，避免 key 并发限流）
- **用户 key 生命周期**：请求 → 内存会话 → 分析实例 → 任务结束随实例回收

## 隐私与边界

- 用户 API key：仅内存 + 浏览器 sessionStorage（前端显示用），服务端重启即无
- 分析报告：仅存该用户会话内存；进程重启全部清空；服务器磁盘零用户数据
- 行情缓存（diskcache）仅缓存公开行情文本，与用户数据无关
- 本工具输出仅供研究参考，不构成投资建议
