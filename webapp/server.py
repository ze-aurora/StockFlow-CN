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

import ipaddress
import logging
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Dict, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from stockflow.config import build_config

app = FastAPI(title="StockFlow-CN Web", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])

# ---------- 安全工具 ----------
# P0 修复：token 进 uvicorn access log 会落盘 → 任何能读日志的人可接管会话。
# 加 logging Filter 把路径里的 token 段脱敏。
class _TokenScrub(logging.Filter):
    _re = re.compile(r"(/api/(?:session|analyze|task|history|report)/)[A-Za-z0-9_\-]{8,}")

    def filter(self, record):
        if record.args:
            record.args = tuple(self._re.sub(r"\1***", str(a)) for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_TokenScrub())

# 错误回显脱敏：防止异常链里意外携带 key/密钥样字符串进日志或前端
_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+|eyJ[A-Za-z0-9_\-]{10,}"
    r"|[0-9a-f]{32}\.[A-Za-z0-9]{16})")


def _scrub(s: str) -> str:
    return _SECRET_RE.sub("***", s)

# ---------- 隔离模型 ----------
# 会话表：token → {llm_config, history[], created_at}。全部内存，重启清空。
_SESSIONS: Dict[str, dict] = {}
_LOCK = threading.Lock()
# 任务表：task_id → {token, status, decision, reports, error}。全部内存。
_TASKS: Dict[str, dict] = {}
# 批次表：batch_id → {token, items[], status}。全部内存。
_BATCHES: Dict[str, dict] = {}


def _parse_debate(debate: dict, speakers: tuple) -> list:
    """把共享 history 文本（"Bull Analyst: ...\\nBear Analyst: ..."）切成逐轮发言列表。

    供前端辩论气泡流可视化：[{side, text, round}]。
    """
    import re
    history = debate.get("history", "") or ""
    if not history:
        return []
    # 按发言者标签切分（Bull/Bear/Risky/Safe/Neutral + 中文别名）
    pat = re.compile(rf"({'|'.join(speakers)})\s*Analyst[:：]\s*")
    parts = pat.split(history)
    # parts 形如 [前言, side1, text1, side2, text2, ...]
    out = []
    for i in range(1, len(parts) - 1, 2):
        side, text = parts[i], parts[i + 1].strip()
        if not text:
            continue
        out.append({"side": side, "text": text[:2000],
                    "round": len([o for o in out if o["side"] == side]) + 1})
    return out
# 分析线程池：单用户排队串行（避免 API key 并发限流），全局并发 4
_EXECUTOR = ThreadPoolExecutor(max_workers=4)
# 用户内串行队列：token → 锁
_USER_LOCKS: Dict[str, threading.Lock] = {}

SESSION_TTL_HOURS = 12   # 会话空闲过期（内存友好）
TASK_TTL_HOURS = 2       # 完成任务保留时长


def _get_session(token: str, create: bool = False) -> Optional[dict]:
    """读取（默认不创建）会话。带活跃时间戳，供 GC 清理。

    P0 修复：会话 token 只由服务端 POST /api/session 用 secrets 签发（192bit），
    不再由前端 Math.random 生成（可反推）。
    """
    with _LOCK:
        s = _SESSIONS.get(token)
        if s is None and create:
            s = {"llm": None, "history": [], "created_at": datetime.now(),
                 "last_active": datetime.now()}
            _SESSIONS[token] = s
        if s is not None:
            s["last_active"] = datetime.now()
        return s


def _gc_loop():
    """后台清理：过期会话 + 已完结任务（防内存泄漏/内存 DoS）。"""
    while True:
        time.sleep(600)
        now = datetime.now()
        with _LOCK:
            expired_sess = [t for t, s in _SESSIONS.items()
                            if now - s.get("last_active", s["created_at"])
                            > timedelta(hours=SESSION_TTL_HOURS)]
            for t in expired_sess:
                _SESSIONS.pop(t, None)
                _USER_LOCKS.pop(t, None)
            expired_tasks = [k for k, v in _TASKS.items()
                             if v["status"] in ("done", "failed")
                             and now - datetime.fromisoformat(v["created_at"])
                             > timedelta(hours=TASK_TTL_HOURS)]
            for k in expired_tasks:
                _TASKS.pop(k, None)
            expired_batches = [k for k, v in _BATCHES.items()
                               if v["status"] == "done"
                               and now - datetime.fromisoformat(v["created_at"])
                               > timedelta(hours=TASK_TTL_HOURS)]
            for k in expired_batches:
                _BATCHES.pop(k, None)


_gc_thread = threading.Thread(target=_gc_loop, daemon=True)
_gc_thread.start()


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
    depth: Optional[int] = None        # 研究深度 1-5（默认 3，映射辩论轮数）
    analysts: Optional[list[str]] = None  # 选用的分析师 key（默认全 4 个）


def _run_analysis(task_id: str, token: str, ticker: str, trade_date: Optional[str],
                 depth: Optional[int] = None, analysts: Optional[list] = None,
                 _skip_user_lock: bool = False):
    """跑完整流水线。默认用户锁内（单用户串行防 key 并发限流）；
    批量模式 _skip_user_lock=True 用独立小池控制并发（3 路）。"""
    task = _TASKS[task_id]
    import contextlib
    lock_cm = (_get_user_lock(token) if not _skip_user_lock
               else contextlib.nullcontext())
    with lock_cm:
        session = _get_session(token, create=False)
        llm_cfg = session["llm"] if session else None
        if not llm_cfg:
            task.update(status="failed", error="LLM 未配置")
            return
        try:
            from stockflow.graph.trading_graph import TradingGraph
            from stockflow.llm import create_llm
            import datetime as dt

            config = build_config(research_depth=depth if depth and 1 <= depth <= 5 else 3)
            # 分析师团队选择（前端 4 卡片：market/fundamentals/news/social）
            if analysts:
                valid_keys = {"market", "fundamentals", "news", "social"}
                chosen = [a for a in analysts if a in valid_keys]
                if chosen:
                    config["selected_analysts"] = chosen
            # 用户自选模型覆盖
            if llm_cfg.get("quick_model"):
                config["quick_think_llm"] = llm_cfg["quick_model"]
            if llm_cfg.get("deep_model"):
                config["deep_think_llm"] = llm_cfg["deep_model"]
            elif os.environ.get("SF_DEEP_MODEL"):
                # 服务器级降级开关：默认 deep 档（glm-4-plus）余额耗尽时，
                # 设 SF_DEEP_MODEL=glm-4-flash 让整站跑在免费档（用户显式选择优先）
                config["deep_think_llm"] = os.environ["SF_DEEP_MODEL"]
            if trade_date is None:
                trade_date = dt.date.today().isoformat()

            # 关键隔离：用户 key 只进本次 TradingGraph 实例，任务结束随实例回收。
            # save_results=False：分析全程不写任何磁盘（P1-3，原临时目录方案在
            # 进程崩溃时会残留用户数据）
            # 进度流：LangGraph stream 的 on_progress 钩子 → task["steps"]（前端轮询）
            task["steps"] = []
            task["current_step"] = None
            _STEP_NAMES = {
                "market_report": "📈 市场分析师", "fundamentals_report": "💰 基本面分析师",
                "news_report": "📰 新闻分析师", "sentiment_report": "💭 情绪分析师",
                "investment_plan": "🔬 研究经理（裁决）", "trader_investment_plan": "💼 交易员",
                "final_trade_decision": "👔 风险经理（最终裁决）",
                "final_decision_structured": "🗳 自洽性投票",
            }
            def _on_progress(key: str):
                import time as _t
                name = _STEP_NAMES.get(key, key)
                task["current_step"] = name
                task["steps"].append({"key": key, "name": name,
                                      "at": _t.strftime("%H:%M:%S")})
            config["on_progress"] = _on_progress
            ta = TradingGraph(
                config=config,
                save_results=False,
                llm_quick=create_llm(llm_cfg["provider"], "quick",
                                      config=config, api_key=llm_cfg["api_key"],
                                      base_url=llm_cfg.get("base_url")),
                llm_deep=create_llm(llm_cfg["provider"], "deep",
                                     config=config, api_key=llm_cfg["api_key"],
                                     base_url=llm_cfg.get("base_url")),
            )
            final_state, decision = ta.propagate(ticker, trade_date)
            task["current_step"] = None  # 完成后清空当前步骤
            # 辩论提取（前端气泡流可视化用）：多空 + 风险三方
            reports = {k: final_state.get(k, "") for k in (
                "market_report", "news_report", "fundamentals_report",
                "sentiment_report", "investment_plan",
                "trader_investment_plan", "final_trade_decision")}
            task["debate"] = {
                "invest": _parse_debate(final_state.get("investment_debate_state") or {},
                                        ("Bull", "Bear")),
                "risk": _parse_debate(final_state.get("risk_debate_state") or {},
                                      ("Risky", "Safe", "Neutral")),
            }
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
        except Exception as e:
            # P1-5：错误信息脱敏后再入日志与回显（防 key 经异常链泄漏）
            import logging
            logging.getLogger("stockflow").exception("Web 分析任务失败: %s", _scrub(str(e)))
            task.update(status="failed", error=_scrub(str(e))[:300])


@app.post("/api/session")
def create_session():
    """服务端签发会话 token（P0-1：secrets 192bit，前端不再自己生成）。"""
    token = secrets.token_urlsafe(24)
    _get_session(token, create=True)
    return {"token": token}


def _existing_session(token: str) -> dict:
    s = _get_session(token, create=False)
    if s is None:
        raise HTTPException(404, "会话不存在或已过期，请刷新页面重新进入")
    return s


@app.get("/api/session/{token}")
def session_info(token: str):
    s = _existing_session(token)
    return {"configured": s["llm"] is not None,
            "history_count": len(s["history"]),
            "created_at": s["created_at"].isoformat(timespec="seconds")}


def _validate_base_url(url: Optional[str]) -> Optional[str]:
    """P0-3：base_url SSRF 防护——仅 https 且禁内网/回环地址。"""
    if not url:
        return None
    p = urlparse(url)
    if p.scheme != "https":
        raise HTTPException(400, "base_url 仅支持 https")
    if not p.hostname:
        raise HTTPException(400, "base_url 缺少主机名")
    try:
        ip = ipaddress.ip_address(p.hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(400, "base_url 不允许指向内网/保留地址")
    except ValueError:
        pass  # 域名，公网 DNS
    return url


@app.post("/api/session/{token}/llm-config")
def set_llm_config(token: str, body: LLMConfigBody):
    s = _existing_session(token)
    # P1-1：空 key 会回落用服务器 .env 的 key（白嫖服务器配额），必须拒绝
    if not body.api_key or not body.api_key.strip():
        raise HTTPException(400, "api_key 不能为空")
    from stockflow.config import PROVIDER_ENV
    provider = (body.provider or "glm").strip().lower()
    if provider not in PROVIDER_ENV:
        raise HTTPException(400, f"不支持的提供商: {body.provider!r}")
    base_url = _validate_base_url(body.base_url)
    with _LOCK:
        # key 只进内存会话；不写任何日志/磁盘
        s["llm"] = {"provider": provider, "api_key": body.api_key.strip(),
                    "quick_model": body.quick_model, "deep_model": body.deep_model,
                    "base_url": base_url}
    return {"ok": True, "provider": provider}


@app.post("/api/analyze/{token}")
def analyze(token: str, body: AnalyzeBody):
    s = _existing_session(token)
    if not s["llm"]:
        raise HTTPException(400, "请先配置 LLM API key")
    ticker = body.ticker.strip()
    if not (len(ticker) == 6 and ticker.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {ticker!r}")
    # P2-4：日期入口校验（原来到分析中途才炸成 failed 任务）
    if body.trade_date:
        import datetime as dt
        try:
            dt.date.fromisoformat(body.trade_date)
        except ValueError:
            raise HTTPException(400, f"非法日期: {body.trade_date!r}（格式 YYYY-MM-DD）")
    # P1-7：排队上限（4 worker 被长任务占满时避免无界堆积）
    if _EXECUTOR._work_queue.qsize() >= 8:
        raise HTTPException(429, "系统繁忙，请稍后再试")
    task_id = uuid.uuid4().hex[:12]
    _TASKS[task_id] = {"token": token, "status": "running", "ticker": ticker,
                       "created_at": datetime.now().isoformat(timespec="seconds")}
    _EXECUTOR.submit(_run_analysis, task_id, token, ticker, body.trade_date,
                     body.depth, body.analysts)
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
           "ticker": task["ticker"], "created_at": task["created_at"],
           "current_step": task.get("current_step"),
           "steps": task.get("steps", [])}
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
            "reports": task.get("reports", {}),
            "debate": task.get("debate", {"invest": [], "risk": []})}


@app.get("/api/history/{token}")
def history(token: str):
    s = _existing_session(token)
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
        # P2-2：不回显内部异常细节（可能含 URL/重试信息），只给固定文案
        import logging
        logging.getLogger("stockflow").warning("quote 失败 %s: %s", ticker, _scrub(str(e)))
        raise HTTPException(502, "行情获取失败，请稍后重试")


# ---------- 自选股（token 内存） ----------
class WatchlistBody(BaseModel):
    ticker: str


@app.get("/api/watchlist/{token}")
def watchlist_get(token: str):
    """自选股列表：[{ticker, added_at}] + 每只的实时涨跌快照。"""
    import datetime as dt
    from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
    s = _existing_session(token)
    items = list(s.get("watchlist", []))
    out = []
    today = dt.date.today().isoformat()
    for it in items:
        t = it["ticker"]
        snap = {"ticker": t, "added_at": it["added_at"], "name": None,
                "price": None, "chg_pct": None}
        try:
            # 腾讯实时行情：轻量 HTTP 拉（60s 级缓存可后续加）
            import requests
            symbol = ("sh" if t.startswith(("6", "9")) else "sz") + t
            r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            parts = r.content.decode("gbk", errors="ignore").split("~")
            if len(parts) > 40 and parts[3] and parts[4]:
                snap["name"] = parts[1]
                snap["price"] = float(parts[3])
                snap["chg_pct"] = (float(parts[3]) / float(parts[4]) - 1) * 100
        except Exception:
            pass  # 单只失败不影响整表
        out.append(snap)
    return {"items": out}


@app.post("/api/watchlist/{token}")
def watchlist_add(token: str, body: WatchlistBody):
    s = _existing_session(token)
    t = body.ticker.strip()
    if not (len(t) == 6 and t.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {t!r}")
    with _LOCK:
        wl = s.setdefault("watchlist", [])
        if any(w["ticker"] == t for w in wl):
            return {"ok": True, "dup": True}
        wl.append({"ticker": t, "added_at": datetime.now().isoformat(timespec="seconds")})
        if len(wl) > 50:
            s["watchlist"] = wl[-50:]
    return {"ok": True}


@app.delete("/api/watchlist/{token}/{ticker}")
def watchlist_remove(token: str, ticker: str):
    s = _existing_session(token)
    with _LOCK:
        s["watchlist"] = [w for w in s.get("watchlist", []) if w["ticker"] != ticker]
    return {"ok": True}


# ---------- 市场概览（公开数据） ----------
@app.get("/api/market-overview")
def market_overview():
    """大盘概览：上证指数点位/涨跌 + 市况判读（公共缓存，无用户数据）。"""
    import datetime as dt
    from stockflow.dataflows.akshare_source import get_market_regime
    today = dt.date.today().isoformat()
    try:
        regime = get_market_regime(as_of=today)
        import requests
        r = requests.get("https://qt.gtimg.cn/q=sh000001",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        parts = r.content.decode("gbk", errors="ignore").split("~")
        price, prev = float(parts[3]), float(parts[4])
        return {
            "ok": True,
            "index": {"name": "上证指数", "price": price,
                      "prev_close": prev, "chg_pct": round((price / prev - 1) * 100, 2)},
            "regime": regime,
        }
    except Exception as e:
        import logging
        logging.getLogger("stockflow").warning("market_overview 失败: %s", _scrub(str(e)))
        raise HTTPException(502, "行情获取失败，请稍后重试")


@app.post("/api/session/{token}/reset")
def reset_session(token: str):
    """手动清空会话（key + 历史 + 自选 + 模拟账户）。"""
    with _LOCK:
        _SESSIONS.pop(token, None)
        for tid in [t for t, v in _TASKS.items() if v["token"] == token]:
            _TASKS.pop(tid, None)
        _USER_LOCKS.pop(token, None)
    return {"ok": True}


# ---------- 个股详情页（A5：K线 + 新闻 + 一键分析入口） ----------
@app.get("/api/stock/{ticker}")
def stock_detail(ticker: str):
    """个股详情（公开数据）：腾讯实时快照 + 近 60 日 K 线 + 近期新闻。"""
    import datetime as dt
    t = ticker.strip()
    if not (len(t) == 6 and t.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {t!r}")
    from stockflow.dataflows.akshare_source import get_news
    today = dt.date.today().isoformat()
    out = {"ticker": t}
    try:
        # 实时快照
        import requests
        symbol = ("sh" if t.startswith(("6", "9")) else "sz") + t
        r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        parts = r.content.decode("gbk", errors="ignore").split("~")
        out["name"] = parts[1]
        out["price"] = float(parts[3])
        out["prev_close"] = float(parts[4])
        out["chg_pct"] = round((float(parts[3]) / float(parts[4]) - 1) * 100, 2)
        out["turnover"] = parts[38] if len(parts) > 38 else None
        out["market_cap"] = parts[45] if len(parts) > 45 else None
    except Exception:
        pass
    try:
        # 近 60 日 K 线（前端画图用结构化数据）
        from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
        df = _fetch_ohlc_tencent(symbol, (dt.date.fromisoformat(today) - dt.timedelta(days=120)).isoformat(), today)
        if df is not None:
            out["kline"] = [
                {"date": str(r["日期"]), "open": r["开盘"], "close": r["收盘"],
                 "high": r["最高"], "low": r["最低"]}
                for _, r in df.iterrows()
            ]
    except Exception:
        out["kline"] = []
    try:
        out["news"] = get_news(t, cache_ttl=1800)
    except Exception:
        out["news"] = "（新闻获取失败）"
    return out


# ---------- 决策即时基线（胜率页冷启动体验） ----------
@app.get("/api/paper/{token}/live-baseline")
def paper_live_baseline(token: str):
    """每笔未满 5 日期限的决策：按当日价格成交的假设浮盈（决策价→现价）。

    让新用户在胜率统计出现前就能看到"若按 AI 建议操作"的即时收益感。
    """
    s = _existing_session(token)
    items = s.get("history", [])
    out = []
    for it in items:
        if it.get("action") == "持有":
            continue
        rec = {"ticker": it["ticker"], "trade_date": it["trade_date"],
               "action": it["action"], "confidence": it["confidence"],
               "created_at": it["created_at"], "price_then": None,
               "price_now": None, "live_pnl_pct": None}
        try:
            price_now = _realtime_price(it["ticker"])
            rec["price_now"] = round(price_now, 2)
            # 决策日收盘价：从腾讯 K 线取
            import datetime as dt
            d = dt.date.fromisoformat(it["trade_date"])
            end = (d + dt.timedelta(days=10)).isoformat()
            symbol = ("sh" if it["ticker"].startswith(("6", "9")) else "sz") + it["ticker"]
            from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
            df = _fetch_ohlc_tencent(symbol, it["trade_date"], end, retries=1)
            if df is not None and not df.empty:
                df = df.sort_values("日期")
                row = df[df["日期"] == it["trade_date"]]
                if row.empty:
                    row = df.head(1)
                base = float(row.iloc[0]["收盘"])
                rec["price_then"] = round(base, 2)
                rec["live_pnl_pct"] = round((price_now / base - 1) * 100
                                            * (1 if it["action"] == "买入" else -1), 2)
        except Exception:
            pass
        out.append(rec)
    return {"items": list(reversed(out))}
# ---------- 批量分析（B1） ----------
class BatchBody(BaseModel):
    tickers: list[str]          # 6 位代码列表（≤10）
    title: str = ""


@app.post("/api/batch/{token}")
def batch_analyze(token: str, body: BatchBody):
    """批量分析：串行逐只跑完整流水线（用户锁天然串行），前端轮询批次进度。"""
    s = _existing_session(token)
    if not s["llm"]:
        raise HTTPException(400, "请先配置 LLM API key")
    tickers = [t.strip() for t in body.tickers if t.strip()]
    tickers = [t for t in tickers if len(t) == 6 and t.isdigit()]
    invalid = [t for t in body.tickers if t.strip() and not (len(t.strip()) == 6 and t.strip().isdigit())]
    if not tickers:
        raise HTTPException(400, "没有有效的 6 位 A 股代码")
    if len(tickers) > 10:
        tickers = tickers[:10]
    batch_id = uuid.uuid4().hex[:12]
    _BATCHES[batch_id] = {
        "token": token, "title": body.title or f"批量分析 {len(tickers)} 只",
        "status": "running", "items": [
            {"ticker": t, "status": "pending", "task_id": None,
             "action": None, "confidence": None} for t in tickers],
        "invalid": invalid, "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    # 并行跑（3 路并发：免费档限流桶实测够用），完成后回写批次项。
    # 注：不走 _run_analysis 的用户锁（那会退化为串行）；批量配置一致、
    # TradingGraph 实例相互独立，线程安全由 _TASKS/会话写入端加锁保证。
    from concurrent.futures import ThreadPoolExecutor
    batch_pool = ThreadPoolExecutor(max_workers=3)

    def _one(item):
        b = _BATCHES[batch_id]
        try:
            task_id = uuid.uuid4().hex[:12]
            _TASKS[task_id] = {"token": token, "status": "running", "ticker": item["ticker"],
                               "created_at": datetime.now().isoformat(timespec="seconds")}
            item["task_id"] = task_id
            item["status"] = "running"
            _run_analysis_unlocked = lambda tid, tok, t, d: _run_analysis(
                tid, tok, t, d, _skip_user_lock=True)
            _run_analysis_unlocked(task_id, token, item["ticker"], None)
            task = _TASKS.get(task_id, {})
            item["status"] = task.get("status", "failed")
            item["action"] = (task.get("decision") or {}).get("action")
            item["confidence"] = (task.get("decision") or {}).get("confidence")
        except Exception as e:
            item["status"] = "failed"
            item["error"] = _scrub(str(e))[:200]

    def _chain():
        futs = [batch_pool.submit(_one, item) for item in _BATCHES[batch_id]["items"]]
        from concurrent.futures import wait as _wait
        _wait(futs)
        _BATCHES[batch_id]["status"] = "done"
        batch_pool.shutdown(wait=False)
    _EXECUTOR.submit(_chain)
    return {"batch_id": batch_id, "n": len(tickers), "invalid": invalid}


@app.get("/api/batch/{token}/{batch_id}")
def batch_status(token: str, batch_id: str):
    b = _BATCHES.get(batch_id)
    if b is None or b["token"] != token:
        raise HTTPException(404, "批次不存在")
    return {"batch_id": batch_id, "title": b["title"], "status": b["status"],
            "invalid": b["invalid"], "created_at": b["created_at"],
            "items": b["items"],
            "done_count": sum(1 for i in b["items"] if i["status"] in ("done", "failed"))}


# ---------- 模拟交易 + 决策胜率闭环（D1 + D3） ----------
_PAPER_INIT_CASH = 1_000_000.0


def _get_account(s: dict) -> dict:
    """确保会话有账户结构：cash/positions/orders/decisions。"""
    if "account" not in s:
        s["account"] = {
            "cash": _PAPER_INIT_CASH,
            "positions": {},   # ticker -> {qty, avg_cost, bought_at, analysis_id}
            "orders": [],      # {time, side, ticker, qty, price, note, analysis_id}
            "decisions": [],   # {time, ticker, action, confidence, target_price, price_then, analysis_id}
        }
    return s["account"]


def _realtime_price(ticker: str) -> float:
    import requests
    symbol = ("sh" if ticker.startswith(("6", "9")) else "sz") + ticker
    r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    parts = r.content.decode("gbk", errors="ignore").split("~")
    return float(parts[3])


class OrderBody(BaseModel):
    ticker: str
    side: str                    # buy / sell
    qty: int
    analysis_id: Optional[str] = None   # 关联的 AI 分析任务


@app.get("/api/paper/{token}")
def paper_account(token: str):
    """模拟账户：现金/持仓/订单流（现价实时估值）。"""
    s = _existing_session(token)
    acc = _get_account(s)
    positions = []
    market_value = 0.0
    for t, p in acc["positions"].items():
        try:
            price = _realtime_price(t)
        except Exception:
            price = p["avg_cost"]
        value = price * p["qty"]
        market_value += value
        pnl = (price - p["avg_cost"]) * p["qty"]
        positions.append({"ticker": t, "qty": p["qty"], "avg_cost": p["avg_cost"],
                          "price": round(price, 2), "market_value": round(value, 2),
                          "pnl": round(pnl, 2), "pnl_pct": round((price / p["avg_cost"] - 1) * 100, 2),
                          "analysis_id": p.get("analysis_id"),
                          "name": _ticker_name(t)})
    positions.sort(key=lambda x: -x["market_value"])
    return {
        "cash": round(acc["cash"], 2),
        "market_value": round(market_value, 2),
        "total_assets": round(acc["cash"] + market_value, 2),
        "init_cash": _PAPER_INIT_CASH,
        "total_return_pct": round((acc["cash"] + market_value) / _PAPER_INIT_CASH * 100 - 100, 2),
        "positions": positions,
        "orders": list(reversed(acc["orders"]))[:50],
    }


_NAME_CACHE: Dict[str, str] = {}


def _ticker_name(ticker: str) -> Optional[str]:
    """腾讯行情返回的股票名（进程内存缓存）。"""
    if ticker in _NAME_CACHE:
        return _NAME_CACHE[ticker]
    try:
        import requests
        symbol = ("sh" if ticker.startswith(("6", "9")) else "sz") + ticker
        r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        name = r.content.decode("gbk", errors="ignore").split("~")[1]
        _NAME_CACHE[ticker] = name
        return name
    except Exception:
        return None


@app.post("/api/paper/{token}/order")
def paper_order(token: str, body: OrderBody):
    """虚拟下单：市价即时成交（腾讯实时价），买入足额校验，卖出持仓校验。
    A股 T+1：当日买入不可当日卖出（简化为按 bought_at 日期判断）。"""
    s = _existing_session(token)
    acc = _get_account(s)
    t = body.ticker.strip()
    if not (len(t) == 6 and t.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {t!r}")
    if body.qty <= 0:
        raise HTTPException(400, "数量必须大于 0")
    side = body.side.strip().lower()
    if side not in ("buy", "sell"):
        raise HTTPException(400, "side 必须是 buy 或 sell")
    try:
        price = _realtime_price(t)
    except Exception:
        raise HTTPException(502, "行情获取失败，稍后再试")

    import datetime as dt
    today = dt.date.today().isoformat()
    with _LOCK:
        if side == "buy":
            cost = price * body.qty
            if cost > acc["cash"]:
                raise HTTPException(400, f"资金不足：需 {cost:,.0f} 元，可用 {acc['cash']:,.0f} 元")
            acc["cash"] -= cost
            p = acc["positions"].get(t)
            if p:
                total_qty = p["qty"] + body.qty
                p["avg_cost"] = (p["avg_cost"] * p["qty"] + cost) / total_qty
                p["qty"] = total_qty
            else:
                acc["positions"][t] = {"qty": body.qty, "avg_cost": price,
                                       "bought_at": today, "analysis_id": body.analysis_id}
        else:
            p = acc["positions"].get(t)
            if not p or p["qty"] < body.qty:
                raise HTTPException(400, "持仓不足")
            if p.get("bought_at") == today:
                raise HTTPException(400, "A 股 T+1：当日买入的股票不可当日卖出")
            acc["cash"] += price * body.qty
            p["qty"] -= body.qty
            if p["qty"] == 0:
                acc["positions"].pop(t)
        acc["orders"].append({
            "time": datetime.now().isoformat(timespec="seconds"),
            "side": side, "ticker": t, "qty": body.qty, "price": round(price, 2),
            "analysis_id": body.analysis_id,
        })
        if len(acc["orders"]) > 500:
            acc["orders"] = acc["orders"][-500:]
    return {"ok": True, "price": round(price, 2)}


@app.get("/api/paper/{token}/track")
def paper_track(token: str):
    """决策跟踪：该用户所有 AI 决策 vs 实际走势的胜率统计（D3）。

    规则（与 backtest.py 同口径）：买入且 5 日涨 > +1% → 赢；卖出且 5 日跌 < -1% → 赢；
    持有不计入。历史决策来自 session["history"]，5 日收益用腾讯 K 线计算。
    """
    import datetime as dt
    from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
    s = _existing_session(token)
    items = s.get("history", [])
    judged, pending = [], []
    for it in items:
        if it.get("action") == "持有":
            continue
        rec = {"ticker": it["ticker"], "trade_date": it["trade_date"],
               "action": it["action"], "confidence": it["confidence"],
               "created_at": it["created_at"], "task_id": it["task_id"],
               "ret_5d": None, "win": None}
        try:
            d = dt.date.fromisoformat(it["trade_date"])
            end = (d + dt.timedelta(days=40)).isoformat()
            df = _fetch_ohlc_tencent(("sh" if it["ticker"].startswith(("6", "9")) else "sz") + it["ticker"],
                                     it["trade_date"], end, retries=2)
            if df is None or df.empty:
                pending.append(rec); continue
            df = df.sort_values("日期")
            dates = df["日期"].tolist()
            if it["trade_date"] not in dates:
                pending.append(rec); continue
            i = dates.index(it["trade_date"])
            if i + 5 < len(df):
                ret5 = (df.iloc[i + 5]["收盘"] / df.iloc[i]["收盘"] - 1) * 100
                rec["ret_5d"] = round(ret5, 2)
                if it["action"] == "买入":
                    rec["win"] = ret5 > 1.0
                else:
                    rec["win"] = ret5 < -1.0
                judged.append(rec)
            else:
                pending.append(rec)
        except Exception:
            pending.append(rec)
    wins = sum(1 for r in judged if r["win"])
    stats = {
        "n_total": len(items), "n_judged": len(judged), "n_pending": len(pending),
        "n_win": wins, "win_rate_pct": round(wins / len(judged) * 100, 1) if judged else None,
        "avg_ret_5d_pct": round(sum(r["ret_5d"] for r in judged) / len(judged), 2) if judged else None,
    }
    return {"stats": stats, "judged": list(reversed(judged)), "pending": pending}
