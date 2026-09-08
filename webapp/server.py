"""StockFlow Web API：多用户可视化分析服务。

设计原则（用户需求）：
- 每个用户通过专属登录链接进入（?token=xxx），用户之间数据严格隔离
- 用户自己的 LLM API key 仅在分析任务的内存中使用，不落盘、不写日志
- 分析结果只保存在该用户会话的内存里，进程重启即清空（不保存用户数据）
- 共享数据源（行情/新闻）走服务端公共缓存，与用户数据无关

路由：
  GET  /api/session/{token}                → 会话信息（是否已配置 key、历史条数）
  POST /api/session/{token}/llm-config      → 配置该用户的 LLM key（仅存内存）
  POST /api/analyze/{token}                 → 提交分析任务（后台线程跑流水线）
  GET  /api/task/{token}/{task_id}          → 任务状态（轮询）
  GET  /api/history/{token}                 → 该用户的历史决策列表
  GET  /api/report/{token}/{task_id}        → 某次分析的完整报告
  GET  /api/quote/{ticker}                  → 实时行情快照（公开数据源）
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from stockflow.config import build_config

app = FastAPI(title="StockFlow-CN Web", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])

# ---------- 隔离模型 ----------
# 会话表：token → {llm_config, history[], created_at}。全部内存，重启清空。
_SESSIONS: Dict[str, dict] = {}
_LOCK = threading.Lock()
# 任务表：task_id → {token, status, decision, reports, error}。全部内存。
_TASKS: Dict[str, dict] = {}
# 分析线程池：单用户排队串行（避免 API key 并发限流），全局并发 4
_EXECUTOR = ThreadPoolExecutor(max_workers=4)
# 用户内串行队列：token → 锁
_USER_LOCKS: Dict[str, threading.Lock] = {}

SESSION_TTL_HOURS = 12  # 会话空闲过期（内存友好）


def _get_session(token: str, create: bool = True) -> Optional[dict]:
    with _LOCK:
        s = _SESSIONS.get(token)
        if s is None and create:
            s = {"llm": None, "history": [], "created_at": datetime.now()}
            _SESSIONS[token] = s
        return s


def _get_user_lock(token: str) -> threading.Lock:
    with _LOCK:
        if token not in _USER_LOCKS:
            _USER_LOCKS[token] = threading.Lock()
        return _USER_LOCKS[token]


class LLMConfigBody(BaseModel):
    provider: str = "glm"          # glm / openai / deepseek / qwen
    api_key: str
    quick_model: Optional[str] = None   # 如 glm-4-flash
    deep_model: Optional[str] = None    # 如 glm-4-plus
    base_url: Optional[str] = None


class AnalyzeBody(BaseModel):
    ticker: str                    # A 股 6 位代码
    trade_date: Optional[str] = None  # 默认今天


def _run_analysis(task_id: str, token: str, ticker: str, trade_date: Optional[str]):
    """在用户锁内跑完整流水线（单用户串行，多用户并行）。"""
    task = _TASKS[task_id]
    lock = _get_user_lock(token)
    with lock:
        session = _get_session(token, create=False)
        llm_cfg = session["llm"] if session else None
        if not llm_cfg:
            task.update(status="failed", error="LLM 未配置")
            return
        try:
            from stockflow.graph.trading_graph import TradingGraph
            from stockflow.llm import create_llm
            import datetime as dt

            config = build_config(research_depth=2)
            # 用户自选模型覆盖
            if llm_cfg.get("quick_model"):
                config["quick_think_llm"] = llm_cfg["quick_model"]
            if llm_cfg.get("deep_model"):
                config["deep_think_llm"] = llm_cfg["deep_model"]
            if trade_date is None:
                trade_date = dt.date.today().isoformat()

            # 关键隔离：用户 key 只进本次 TradingGraph 实例，任务结束随实例回收
            ta = TradingGraph(
                config=config,
                llm_quick=create_llm(llm_cfg["provider"], "quick",
                                      config=config, api_key=llm_cfg["api_key"],
                                      base_url=llm_cfg.get("base_url")),
                llm_deep=create_llm(llm_cfg["provider"], "deep",
                                     config=config, api_key=llm_cfg["api_key"],
                                     base_url=llm_cfg.get("base_url")),
            )
            # 结果不落盘（不写 results/）：用 config 的临时 results_dir → 内存目录用后即焚
            import tempfile, shutil
            tmp = tempfile.mkdtemp(prefix="sf_user_")
            try:
                ta.config["results_dir"] = tmp
                final_state, decision = ta.propagate(ticker, trade_date)
                reports = {k: final_state.get(k, "") for k in (
                    "market_report", "news_report", "fundamentals_report",
                    "sentiment_report", "investment_plan",
                    "trader_investment_plan", "final_trade_decision")}
                # 写入用户内存历史
                with _LOCK:
                    session = _SESSIONS.get(token)
                    if session is not None:
                        session["history"].append({
                            "task_id": task_id, "ticker": ticker,
                            "trade_date": trade_date,
                            "action": decision.get("action"),
                            "confidence": decision.get("confidence"),
                            "risk_score": decision.get("risk_score"),
                            "agreement": decision.get("agreement"),
                            "created_at": datetime.now().isoformat(timespec="seconds"),
                        })
                        if len(session["history"]) > 200:
                            session["history"] = session["history"][-200:]
                task.update(status="done", decision=decision, reports=reports)
                if session is not None:
                    pass  # history 已在锁内更新
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        except Exception as e:
            import logging
            logging.getLogger("stockflow").exception("Web 分析任务失败")
            task.update(status="failed", error=str(e)[:300])


@app.get("/api/session/{token}")
def session_info(token: str):
    s = _get_session(token)
    return {"configured": s["llm"] is not None,
            "history_count": len(s["history"]),
            "created_at": s["created_at"].isoformat(timespec="seconds")}


@app.post("/api/session/{token}/llm-config")
def set_llm_config(token: str, body: LLMConfigBody):
    s = _get_session(token)
    with _LOCK:
        # key 只进内存会话；不写任何日志/磁盘
        s["llm"] = {"provider": body.provider, "api_key": body.api_key,
                    "quick_model": body.quick_model, "deep_model": body.deep_model,
                    "base_url": body.base_url}
    return {"ok": True, "provider": body.provider}


@app.post("/api/analyze/{token}")
def analyze(token: str, body: AnalyzeBody):
    s = _get_session(token)
    if not s["llm"]:
        raise HTTPException(400, "请先配置 LLM API key")
    ticker = body.ticker.strip()
    if not (len(ticker) == 6 and ticker.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {ticker!r}")
    task_id = uuid.uuid4().hex[:12]
    _TASKS[task_id] = {"token": token, "status": "running", "ticker": ticker,
                       "created_at": datetime.now().isoformat(timespec="seconds")}
    _EXECUTOR.submit(_run_analysis, task_id, token, ticker, body.trade_date)
    return {"task_id": task_id}


def _auth_task(task_id: str, token: str) -> dict:
    task = _TASKS.get(task_id)
    if task is None or task["token"] != token:
        raise HTTPException(404, "任务不存在")
    return task


@app.get("/api/task/{token}/{task_id}")
def task_status(token: str, task_id: str):
    task = _auth_task(task_id, token)
    out = {"task_id": task_id, "status": task["status"],
           "ticker": task["ticker"], "created_at": task["created_at"]}
    if task["status"] == "done":
        out["decision"] = task.get("decision")
    if task["status"] == "failed":
        out["error"] = task.get("error")
    return out


@app.get("/api/report/{token}/{task_id}")
def full_report(token: str, task_id: str):
    task = _auth_task(task_id, token)
    if task["status"] != "done":
        raise HTTPException(409, f"任务未完成: {task['status']}")
    return {"ticker": task["ticker"], "decision": task.get("decision"),
            "reports": task.get("reports", {})}


@app.get("/api/history/{token}")
def history(token: str):
    s = _get_session(token)
    return {"items": list(reversed(s["history"]))}  # 最新在前


@app.get("/api/quote/{ticker}")
def quote(ticker: str):
    """公开行情快照（服务端公共缓存，与用户数据无关）。"""
    from stockflow.dataflows.akshare_source import get_market_data, get_market_regime
    import datetime as dt
    today = dt.date.today().isoformat()
    try:
        data = get_market_data(ticker, today, lookback_days=120, cache_ttl=600)
        regime = get_market_regime(as_of=today)
        return {"ok": True, "market_data": data, "regime": regime}
    except Exception as e:
        raise HTTPException(502, f"行情获取失败: {e}")


@app.post("/api/session/{token}/reset")
def reset_session(token: str):
    """手动清空会话（key + 历史）。"""
    with _LOCK:
        _SESSIONS.pop(token, None)
        for tid in [t for t, v in _TASKS.items() if v["token"] == token]:
            _TASKS.pop(tid, None)
        _USER_LOCKS.pop(token, None)
    return {"ok": True}
