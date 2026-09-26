"""StockFlow Web API：多用户可视化分析服务。

设计原则（用户需求）：
- 每个用户通过专属登录链接进入（?token=xxx），用户之间数据严格隔离
- 用户自己的 LLM API key 仅在分析任务的内存中使用，不落盘、不写日志
- 会话数据（历史/自选/模拟盘）写穿 MongoDB 持久化（webapp/storage.py），
  重启自动恢复；LLM key 持久化前整个剔除——重启后须重新输入（有意为之）
- 共享数据源（行情/新闻）走服务端公共缓存，与用户数据无关

路由：
  GET  /api/session/{token}                → 会话信息（是否已配置 key、历史条数）
  POST /api/session/{token}/llm-config      → 临时配置该用户的 LLM key（仅存内存，不保存到配置库）
  GET  /api/llm-profiles/{token}            → API Key 配置库列表（key 一律掩码）
  POST /api/llm-profiles/{token}            → 新增配置（key 经 DPAPI 加密落 data/llm_keys.json）
  POST /api/llm-profiles/{token}/{id}/activate → 切换使用中的 key（写会话 llm，分析立即可用）
  DELETE /api/llm-profiles/{token}/{id}     → 删除配置
  POST /api/analyze/{token}                 → 提交分析任务（后台线程跑流水线）
  GET  /api/task/{token}/{task_id}          → 任务状态（轮询）
  GET  /api/history/{token}                 → 该用户的历史决策列表
  GET  /api/report/{token}/{task_id}        → 某次分析的完整报告（?format=md 下载 Markdown 附件；内存过期/重启后回落磁盘 data/reports/）
  GET  /api/quote/{ticker}                  → 实时行情快照（公开数据源）
  GET  /api/backtest/{code}?days=250        → 规则信号回测（MA5/MA20交叉+MACD/RSI，5日±1%判定）
"""

import copy
import ipaddress
import json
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

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from stockflow.config import build_config
from webapp import storage   # MongoDB 持久化（fail-safe：不可用时纯内存模式）
from webapp import keystore   # API Key 配置库（DPAPI 加密落盘，绝不进 Mongo/日志）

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
# 会话表：token → {llm, history[], watchlist[], account{}, created_at}。
# 内存热缓存 + Mongo 写穿持久化（storage.py；mongod 不可用时自动纯内存）。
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
TASK_TTL_HOURS = 2       # 完成任务保留时长（内存 _TASKS）

# ---------- 报告落盘（data/reports/{task_id}.json） ----------
# 内存 _TASKS 2 小时 TTL + 进程重启都会丢已完成报告，前端无法回看。
# 分析完成时把整份报告原子落盘（tmp + os.replace，绝不留半截 JSON），
# /api/report 内存未命中时回落磁盘。内容白名单构造：会话 llm/api_key 绝不入文件。
# 保留策略：按数量上限（默认 200，env SF_REPORT_MAX 覆盖），finished_at 最旧先删，
# 随 TTL 清理线程顺带执行（无 cron、无新依赖）。目录 env SF_REPORT_DIR 可覆盖（测试用）。
REPORT_MAX_DEFAULT = 200
REPORT_DIR_DEFAULT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "reports")
# 环节 key → 中文步骤名：进度流（/api/task）与链路追踪（/api/tasks/{id}/trace）
# 共用这一份，避免两处各写一份而漂移。
STEP_NAMES = {
    "risk_factors_report": "🩺 风险维度体检",
    "market_report": "📈 市场分析师", "fundamentals_report": "💰 基本面分析师",
    "news_report": "📰 新闻分析师", "sentiment_report": "💭 情绪分析师",
    "investment_plan": "🔬 研究经理（裁决）", "trader_investment_plan": "💼 交易员",
    "final_trade_decision": "👔 风险经理（最终裁决）",
    "final_decision_structured": "🗳 自洽性投票",
}
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}\Z")
# 原子写 tmp 名形如 {task_id}.json.{pid}.{tid}.tmp：splitext 后 stem 允许点分段
_TMP_STEM_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}(\.[A-Za-z0-9_\-]+)*\Z")


def _report_dir() -> str:
    return os.environ.get("SF_REPORT_DIR") or REPORT_DIR_DEFAULT


def _report_max_keep() -> int:
    raw = (os.environ.get("SF_REPORT_MAX") or "").strip()
    try:
        return int(raw) if raw else REPORT_MAX_DEFAULT
    except ValueError:
        return REPORT_MAX_DEFAULT


def _report_path(task_id: str) -> Optional[str]:
    """task_id → 落盘路径；非法 id（路径穿越等）返回 None。"""
    if not _TASK_ID_RE.match(task_id or ""):
        return None
    return os.path.join(_report_dir(), f"{task_id}.json")


def _save_report(task_id: str, task: dict) -> Optional[str]:
    """任务完成态 → 原子写 data/reports/{task_id}.json，返回路径（失败 None）。

    白名单挑字段（decision/reports/debate/steps + 元数据），task/session 里的 llm
    字段结构上不可能进入 payload。写失败仅记日志——报告落盘绝不反过来搞挂分析任务。
    """
    path = _report_path(task_id)
    if path is None:
        logging.getLogger("stockflow").warning("非法 task_id，报告未落盘")
        return None
    payload = {
        "task_id": task_id,
        "token": task.get("token"),
        "ticker": task.get("ticker"),
        "trade_date": task.get("trade_date"),
        "created_at": task.get("created_at"),
        "finished_at": task.get("finished_at"),
        "status": task.get("status"),
        "decision": task.get("decision"),
        "reports": task.get("reports", {}),
        "debate": task.get("debate", {"invest": [], "risk": []}),
        # 环节进度（含每步时刻）：/api/tasks/{id}/trace 据此算环节耗时
        "steps": task.get("steps", []),
    }
    tmp = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # tmp 同目录 + 进程/线程唯一后缀：os.replace 原子换名，崩溃只留可回收 tmp
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
        return path
    except Exception as e:
        logging.getLogger("stockflow").warning(
            "报告落盘失败 %s: %s", task_id, _scrub(str(e)))
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return None


def _load_report(task_id: str) -> Optional[dict]:
    """读落盘报告；不存在 / id 非法 / JSON 损坏（torn file）一律 None → 上层 404。

    坏文件宁可当作没有，也绝不 500 或回吐半截数据。
    """
    path = _report_path(task_id)
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        if os.path.exists(path):
            logging.getLogger("stockflow").warning(
                "报告文件损坏，按不存在处理: %s", task_id)
        return None
    return data if isinstance(data, dict) else None


def _prune_reports(max_keep: Optional[int] = None) -> int:
    """按数量上限清理落盘报告：finished_at 最旧先删（坏文件视作最旧），
    并回收原子写崩溃残留的过期 .tmp。只动本目录内符合命名格式的 json/tmp。"""
    if max_keep is None:
        max_keep = _report_max_keep()
    max_keep = max(0, max_keep)
    d = _report_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    now_ts = time.time()
    ttl_s = TASK_TTL_HOURS * 3600
    items = []  # (finished_at, mtime, name)
    removed = 0
    for n in names:
        p = os.path.join(d, n)
        stem, ext = os.path.splitext(n)
        try:
            if ext == ".tmp" and _TMP_STEM_RE.match(stem or ""):
                # 崩溃残留 tmp：超过任务 TTL 仍没人 replace，安全回收
                if now_ts - os.path.getmtime(p) > ttl_s:
                    os.remove(p)
                    removed += 1
                continue
            if ext != ".json" or not _TASK_ID_RE.match(stem or ""):
                continue  # 不碰目录里任何其他东西
            fin = ""
            try:
                with open(p, encoding="utf-8") as f:
                    fin = str(json.load(f).get("finished_at") or "")
            except (OSError, ValueError):
                pass  # 坏 JSON → fin="" 排最前优先删
            items.append((fin, os.path.getmtime(p), n))
        except OSError:
            continue
    items.sort(key=lambda x: (x[0], x[1]))
    for _, _, n in items[:max(0, len(items) - max_keep)]:
        try:
            os.remove(os.path.join(d, n))
            removed += 1
        except OSError:
            pass
    return removed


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
                storage.delete_session(t)   # 同步删库（失败仅记日志）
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
        # 落盘报告按数量上限清理（同一定时循环顺带做，无额外 cron）
        try:
            _prune_reports()
        except Exception as e:
            logging.getLogger("stockflow").warning("报告清理失败: %s", _scrub(str(e)))


_gc_thread = threading.Thread(target=_gc_loop, daemon=True)
_gc_thread.start()


def _get_user_lock(token: str) -> threading.Lock:
    with _LOCK:
        if token not in _USER_LOCKS:
            _USER_LOCKS[token] = threading.Lock()
        return _USER_LOCKS[token]


# ---------- 会话持久化（Mongo 写穿） ----------
# 同步写穿：deepcopy 快照 + 领版本号须与内存写入同序（多数调用点已在 _LOCK 内），
# 之后 upsert 在 storage._wlock 内串行落库；mongod 不可用时一次失败自动降级
# （此后 no-op），接口照常返回——绝不阻塞业务。
def _persist(token: str, session: dict) -> None:
    if session is None or not storage.is_enabled():
        return
    seq = storage.next_seq(token)
    snap = copy.deepcopy(session)
    storage.upsert_session(token, snap, seq)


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
            # save_results=False：流水线运行期不写缓存/结果目录（P1-3，原临时目录
            # 方案在进程崩溃时会残留用户数据）；完成后的报告快照由 _save_report
            # 单独原子落盘 data/reports/（白名单字段，绝无 key/llm 配置）
            # 进度流：LangGraph stream 的 on_progress 钩子 → task["steps"]（前端轮询）
            task["steps"] = []
            task["current_step"] = None

            def _on_progress(key: str):
                import time as _t
                name = STEP_NAMES.get(key, key)
                task["current_step"] = name
                task["steps"].append({"key": key, "name": name,
                                      "at": _t.strftime("%H:%M:%S"),
                                      "at_iso": datetime.now().isoformat(
                                          timespec="seconds")})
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
                "risk_factors_report",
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
                    _persist(token, session)   # 单/批次分析共用此写点
            task.update(status="done", decision=decision, reports=reports)
            # 完成态整份落盘（原子写）：内存 2h TTL/重启后 /api/report 仍可回看
            task["trade_date"] = trade_date
            task["finished_at"] = datetime.now().isoformat(timespec="seconds")
            _save_report(task_id, task)
        except Exception as e:
            # P1-5：错误信息脱敏后再入日志与回显（防 key 经异常链泄漏）
            import logging
            logging.getLogger("stockflow").exception("Web 分析任务失败: %s", _scrub(str(e)))
            task.update(status="failed", error=_scrub(str(e))[:300])


@app.post("/api/session")
def create_session():
    """服务端签发会话 token（P0-1：secrets 192bit，前端不再自己生成）。
    若 key 库有 active profile → 自动填入 s["llm"]（重启后免重填 key）。"""
    token = secrets.token_urlsafe(24)
    _get_session(token, create=True)
    with _LOCK:
        _restore_llm_from_keystore(_SESSIONS.get(token))
        _persist(token, _SESSIONS.get(token))
    return {"token": token}


def _restore_llm_from_keystore(session: Optional[dict]) -> None:
    """key 库有 active profile 时填入会话 llm（调用方须持 _LOCK）。
    解密失败仅记日志降级为未配置——绝不阻塞会话创建。"""
    if session is None or session.get("llm"):
        return
    try:
        prof = keystore.get_active_profile()
    except Exception as e:   # 文件损坏等：keystore 已 fail-safe，这里双保险
        logging.getLogger("stockflow").warning(
            "读取 key 配置库失败: %s", _scrub(str(e)))
        return
    if prof:
        session["llm"] = _llm_from_profile(prof)


def _llm_from_profile(prof: dict) -> dict:
    """profile（keystore 结构）→ 会话 llm dict（与 llm-config 赋值路径同构）。
    provider 仍走默认 glm（配置库不区分 provider；base_url 为空则 None 走默认）。"""
    return {"provider": "glm", "api_key": prof["api_key"],
            "quick_model": prof.get("model") or None,
            "deep_model": None, "base_url": prof.get("base_url") or None}


def _existing_session(token: str) -> dict:
    s = _get_session(token, create=False)
    if s is None:
        raise HTTPException(404, "会话不存在或已过期，请刷新页面重新进入")
    return s


@app.get("/api/session/{token}")
def session_info(token: str):
    s = _existing_session(token)
    # 安全：即便 llm 里有 raw key，也绝不出现在响应里（只回 configured 布尔）
    return {"configured": s.get("llm") is not None,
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
        _persist(token, s)   # storage 落库前整个剔除 llm（key 绝不落盘）
    return {"ok": True, "provider": provider}


# ---------- API Key 配置库（多 key 管理 + 自由切换，DPAPI 加密落盘） ----------
# 本地单用户应用：key 库全局单份（data/llm_keys.json），token 仅作轻校验
# （会话存在性）；raw key 绝不出现在任何响应/日志里，回显一律 keystore.mask。

class LLMProfileBody(BaseModel):
    name: str
    base_url: Optional[str] = None
    api_key: str
    model: Optional[str] = None


@app.get("/api/llm-profiles/{token}")
def llm_profiles_list(token: str):
    _existing_session(token)
    return keystore.list_profiles()   # {items:[{id,name,base_url,model,created_at,key_mask,active}], active_id}


@app.post("/api/llm-profiles/{token}")
def llm_profiles_add(token: str, body: LLMProfileBody):
    _existing_session(token)
    base_url = _validate_base_url(body.base_url)
    try:
        out = keystore.add_profile(body.name, base_url, body.api_key, body.model)
    except ValueError as e:   # name 去重 / 上限 / 空值 → 400
        raise HTTPException(400, _scrub(str(e)))
    except RuntimeError as e:   # DPAPI 加密失败 → 拒绝存储（绝不降级存明文）
        logging.getLogger("stockflow").error("新增 key 配置失败: %s", _scrub(str(e)))
        raise HTTPException(500, "key 加密失败，未保存（绝不存明文），请重试")
    return {"ok": True, **out}


@app.post("/api/llm-profiles/{token}/{pid}/activate")
def llm_profiles_activate(token: str, pid: str):
    s = _existing_session(token)
    try:
        prof = keystore.activate_profile(pid)
    except RuntimeError as e:   # DPAPI 解密失败（文件坏/换机器）→ 409 提示重录
        logging.getLogger("stockflow").warning("激活 key 配置失败: %s", _scrub(str(e)))
        raise HTTPException(409, "该配置解密失败（可能已损坏），请删除后重新添加")
    if prof is None:
        raise HTTPException(404, "配置不存在")
    with _LOCK:
        # 复用 llm-config 的赋值路径：写会话内存 llm，分析立即可用
        s["llm"] = _llm_from_profile(prof)
        _persist(token, s)   # storage 落库前剔除 llm（key 绝不进 Mongo）
    return {"ok": True, "active_id": pid, "key_mask": keystore.mask(prof["api_key"]),
            "configured": True}


@app.delete("/api/llm-profiles/{token}/{pid}")
def llm_profiles_delete(token: str, pid: str):
    _existing_session(token)
    if not keystore.delete_profile(pid):
        raise HTTPException(404, "配置不存在")
    # 删的是 active 时 active_id 已在 keystore 内清空；会话内存 llm 不动
    return {"ok": True}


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


# ---------- 报告 Markdown 导出（GET /api/report/...?format=md） ----------
_REPORT_SECTIONS = [
    ("market_report", "市场技术面分析"),
    ("fundamentals_report", "基本面分析"),
    ("news_report", "新闻与事件分析"),
    ("sentiment_report", "市场情绪分析"),
    ("investment_plan", "研究经理裁决"),
    ("trader_investment_plan", "交易员计划"),
    ("final_trade_decision", "风险经理最终决策"),
]
_DEBATE_SIDES = {"invest": "多空辩论", "risk": "风险辩论"}
_SIDE_NAMES = {"Bull": "看涨", "Bear": "看跌", "Risky": "激进", "Safe": "保守",
               "Neutral": "中立"}
_DECISION_LABELS = [
    ("action", "操作建议"), ("target_price", "目标价位"),
    ("confidence", "置信度"), ("risk_score", "风险评分"),
    ("agreement", "投票一致率"), ("suggested_position", "仓位建议"),
]


def _num(v) -> str:
    """决策里的数值字段：float 保留 2 位（去尾零），None/非数值返回空串（调用方跳过）。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return ""
    return f"{v:.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _dv(v) -> str:
    """决策字段通用格式化：数值走 _num，字符串原样，None/其他置空。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _num(v)
    return "" if v is None else str(v)


def _report_markdown(task: dict, task_id: str) -> str:
    """把 report 端点的 JSON 结构（decision/reports/debate）渲染成中文 Markdown。

    对缺键/空值全部容错：analyze 与 scheduler 两条写点产物字段不全时也能出文件。
    """
    lines = [f"# {task.get('ticker', '')} 分析报告", ""]
    lines.append(f"- 任务编号: {task_id}")
    if task.get("created_at"):
        lines.append(f"- 生成时间: {task['created_at']}")
    if task.get("trade_date"):
        lines.append(f"- 交易日: {task['trade_date']}")

    d = task.get("decision") or {}
    lines += ["", "## 最终决策", ""]
    rows = [(label, _dv(d.get(key))) for key, label in _DECISION_LABELS]
    rows = [(label, v) for label, v in rows if v]
    if rows:
        lines += [f"- {label}: {v}" for label, v in rows]
    else:
        lines.append("- （无结构化决策数据）")
    if d.get("low_confidence_flag"):
        lines.append("- ⚠ 低置信度提示：置信度不足 0.65，仅供参考")
    if d.get("reasoning"):
        lines += ["", f"**决策理由**：{d['reasoning']}"]

    reports = task.get("reports") or {}
    # 体检块是确定性取数（不是某位分析师写的），单列一节放在分析师报告之前；
    # 块内自带「### 维度」小标题和「数据不可得」声明，这里原样落进报告。
    risk_block = str(reports.get("risk_factors_report") or "").strip()
    if risk_block:
        lines += ["", "## 风险维度体检", "", risk_block, ""]
    lines += ["", "## 分析师报告", ""]
    for key, title in _REPORT_SECTIONS:
        lines.append(f"### {title}")
        lines.append("")
        text = str(reports.get(key) or "").strip()
        lines.append(text if text else "（未生成）")
        lines.append("")

    debate = task.get("debate") or {}
    for dk, dtor in _DEBATE_SIDES.items():
        items = debate.get(dk) or []
        lines += [f"## {dtor}", ""]
        if not items:
            lines += ["（无辩论记录）", ""]
            continue
        cur_round = None
        for it in items:
            if not isinstance(it, dict):
                continue
            rnd = it.get("round")
            if rnd != cur_round:
                cur_round = rnd
                lines += [f"### 第 {rnd if rnd is not None else '?'} 轮", ""]
            side = str(it.get("side") or "")
            lines.append(f"**{_SIDE_NAMES.get(side, side) or '未知'}**：{it.get('text', '')}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


@app.get("/api/report/{token}/{task_id}")
def full_report(token: str, task_id: str, format: Optional[str] = None):
    """完整报告：默认 JSON（前端契约，勿改）；format=md 时下载 Markdown 附件。

    内存 _TASKS 未命中（TTL 过期/服务重启）时回落磁盘 data/reports/{task_id}.json：
    鉴权（token 不符/坏文件一律 404）、409（内存里任务仍 running）、响应形状
    与纯内存实现完全一致。
    """
    task = _TASKS.get(task_id)
    if task is None:
        stored = _load_report(task_id)
        if (stored is None or stored.get("token") != token
                or stored.get("status") != "done"):
            raise HTTPException(404, "任务不存在")
        task = stored
    else:
        if task["token"] != token:
            raise HTTPException(404, "任务不存在")
        if task["status"] != "done":
            raise HTTPException(409, f"任务未完成: {task['status']}")
    if format == "md":
        # 文件名仅保留 ASCII 安全字符（ticker 为 6 位数字，task_id 为 hex，双保险）
        fname = re.sub(r"[^A-Za-z0-9._-]", "", f"{task.get('ticker', '')}-{task_id}")[:64] + ".md"
        body = _report_markdown(task, task_id).encode("utf-8")
        return Response(
            content=body, media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'})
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
        _persist(token, s)
    return {"ok": True}


@app.delete("/api/watchlist/{token}/{ticker}")
def watchlist_remove(token: str, ticker: str):
    s = _existing_session(token)
    with _LOCK:
        s["watchlist"] = [w for w in s.get("watchlist", []) if w["ticker"] != ticker]
        _persist(token, s)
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


# ---------- 大盘看板（公开数据，首页聚合端点） ----------
_INDICES = [
    ("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指"),
    ("sh000300", "沪深300"), ("sh000688", "科创50"), ("bj899050", "北证50"),
]
_EM_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _tx_batch_quote(symbols: list) -> dict:
    """腾讯批量快照：symbol → {name, price, prev_close}（一次请求拿全部指数）。"""
    import requests
    r = requests.get("https://qt.gtimg.cn/q=" + ",".join(symbols),
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    out = {}
    for chunk in r.content.decode("gbk", errors="ignore").split(";"):
        f = chunk.split("~")
        if len(f) > 40 and f[3] and f[4]:
            out[f[2]] = {"name": f[1], "price": float(f[3]), "prev_close": float(f[4])}
    return out


def _zt_pool(kind: str = "zt") -> list:
    """东财涨停/跌停池原始数据（push2ex getTopicZTPool / getTopicDTPool，实测可用）。

    池接口字段（DATA_SOURCES.md 3.7 + 2026-09-11 复测）：
    c 代码 / m 市场 / n 名称 / p 最新价(÷1000) / zdp 涨跌幅% / amount 成交额(元) /
    lbc 连板数 / fbt 首封时间(HHMMSS 整数) / lbt 最后封时间 / fund 封单金额(元) /
    zbc 炸板次数 / hybk 行业 / zttj{days,ct} 几天几板 / hs 换手% / ltsz 流通市值 / tshare 总市值
    非交易日返回空 pool；当日收盘后返回当日盘后数据。
    """
    import datetime as dt
    import requests
    topic = "getTopicZTPool" if kind == "zt" else "getTopicDTPool"
    sort = "fbt%3Aasc" if kind == "zt" else "fund%3Aasc"
    date = dt.date.today().strftime("%Y%m%d")
    r = requests.get(
        f"https://push2ex.eastmoney.com/{topic}"
        "?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
        f"&Pageindex=0&pagesize=200&sort={sort}&date={date}",
        headers=_EM_UA, timeout=8)
    return ((r.json().get("data") or {}).get("pool")) or []


def _market_breadth() -> dict | None:
    """市场宽度：{limit_up_count, limit_down_count}（跌停挂了置 None，不影响涨停计数）。"""
    zt_n = None
    try:
        zt_n = len(_zt_pool("zt"))
    except Exception as e:
        logging.getLogger("stockflow").warning("涨跌停计数(涨停)失败: %s", _scrub(str(e)))
    dt_n = None
    try:
        dt_n = len(_zt_pool("dt"))
    except Exception as e:
        logging.getLogger("stockflow").warning("涨跌停计数(跌停)失败: %s", _scrub(str(e)))
    if zt_n is None and dt_n is None:
        return None
    return {"limit_up_count": zt_n, "limit_down_count": dt_n}


def _limit_up_payload() -> dict:
    """涨停池聚合：{ok, items, market_breadth, note}。给不了的字段置 null 并在 note 注明。"""
    import requests
    out: dict = {"ok": True, "items": [], "market_breadth": None,
                 "note": "涨停池数据源：东方财富 push2ex；非交易日/数据缺失时列表为空"}
    # 1) 涨停池（东财 push2ex，唯一免费源）
    try:
        pool = _zt_pool("zt")
        items = []
        for it in pool:
            p = _f(it.get("p"))
            zdp = _f(it.get("zdp"))
            fbt, lbt = it.get("fbt"), it.get("lbt")

            def _hm(v):
                s = str(v).zfill(6)          # 92500 → 092500 (HHMMSS)
                return f"{s[:2]}:{s[2:4]}" if v is not None and len(s) >= 6 else None

            items.append({
                "code": str(it.get("c") or ""), "name": str(it.get("n") or ""),
                "price": round(p / 1000, 2) if p is not None else None,   # 东财 p 字段 ×1000
                "chg_pct": round(zdp, 2) if zdp is not None else None,
                "amount": round(_f(it.get("amount"), 0) / 1e8, 2),        # 成交额(亿)
                "days_on_board": int(it.get("lbc") or 0),                 # 连板数
                "seal_amount": round(_f(it.get("fund"), 0) / 1e8, 2),      # 封单金额(亿)
                "first_seal_time": _hm(fbt),
                "last_seal_time": _hm(lbt),
                "open_limit_count": int(it.get("zbc") or 0),              # 开板(炸板)次数
                "days_ct": (f"{it['zttj'].get('days')}天{it['zttj'].get('ct')}板"
                            if isinstance(it.get("zttj"), dict) else None),
                "industry": it.get("hybk"),
            })
        # 连板数降序 → 同级按封单额降序（梯队感）
        items.sort(key=lambda x: (-(x["days_on_board"] or 0), -(x["seal_amount"] or 0)))
        out["items"] = items
    except Exception as e:
        logging.getLogger("stockflow").warning("limit-up 涨停池失败: %s", _scrub(str(e)))
        raise HTTPException(502, "涨停池数据获取失败，请稍后重试")
    # 2) 市场宽度：涨停/跌停家数（独立降级：跌停失败置 None，不影响涨停计数）
    try:
        out["market_breadth"] = _market_breadth()
    except Exception as e:
        logging.getLogger("stockflow").warning("limit-up 市场宽度失败: %s", _scrub(str(e)))
    if out["market_breadth"] and out["market_breadth"].get("limit_down_count") is None:
        out["note"] += "；跌停家数暂缺"
    if out["market_breadth"] and out["market_breadth"].get("limit_up_count") is None:
        out["note"] += "；涨停家数暂缺"
    return out


def _dashboard_payload() -> dict:
    """聚合大盘看板数据（由 cached() 走 30s 公共磁盘缓存，源失败不整页报错）。"""
    import requests
    out: dict = {"ok": True, "indices": [], "updown": None, "market_breadth": None,
                 "hot_amount": [], "hot_gainers": [], "boards": []}
    # 1) 多指数快照（腾讯）
    try:
        snap = _tx_batch_quote([s for s, _ in _INDICES])
        out["indices"] = [
            {"name": name, "code": sym[2:],
             "price": q["price"], "prev_close": q["prev_close"],
             "chg_pct": round((q["price"] / q["prev_close"] - 1) * 100, 2)}
            for sym, name in _INDICES if (q := snap.get(sym[2:]))
        ]
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 指数失败: %s", _scrub(str(e)))
    # 2) 沪市涨跌家数（东财 ulist：f104 涨 / f105 跌 / f106 平）
    #    用 push2delay 镜像域名：主站 push2 在部分网络下直接断连（实测）
    try:
        r = requests.get(
            "https://push2delay.eastmoney.com/api/qt/ulist.np/get?np=1&fltt=2&invt=2"
            "&fields=f104,f105,f106&secids=1.000001",
            headers=_EM_UA, timeout=8)
        d = (r.json().get("data") or {}).get("diff") or [{}]
        if d[0].get("f104") is not None:
            out["updown"] = {"up": d[0]["f104"], "down": d[0]["f105"], "flat": d[0]["f106"]}
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 涨跌家数失败: %s", _scrub(str(e)))
    # 3) 热门股：成交额榜 + 涨幅榜（新浪 hq 接口，免 key）
    def _sina_board(sort: str, asc: int, limit: int) -> list:
        r = requests.get(
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
            f"/Market_Center.getHQNodeData?page=1&num={limit}&sort={sort}&asc={asc}&node=hs_a",
            headers=_EM_UA, timeout=8)
        return [
            {"ticker": it["code"], "name": it["name"], "chg_pct": it["changepercent"],
             "price": it["trade"], "amount": it["amount"], "turnover": it["turnoverratio"]}
            for it in r.json()
        ]
    try:
        out["hot_amount"] = _sina_board("amount", 0, 10)
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 成交额榜失败: %s", _scrub(str(e)))
    try:
        out["hot_gainers"] = _sina_board("changepercent", 0, 10)
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 涨幅榜失败: %s", _scrub(str(e)))
    # 4) 行业板块涨幅榜（东财 clist，剔除二级/三级细分板块）
    try:
        r = requests.get(
            "https://push2delay.eastmoney.com/api/qt/clist/get?pn=1&pz=50&po=1&np=1"
            "&fltt=2&invt=2&fid=f3&fs=m:90+t:2+f:!50"
            "&fields=f3,f12,f14",
            headers=_EM_UA, timeout=8)
        rows = (r.json().get("data") or {}).get("diff") or []
        # 板块名含罗马数字层级后缀的是细分子类，只留一级行业让榜单干净
        out["boards"] = [
            {"name": it["f14"], "code": it["f12"], "chg_pct": it["f3"]}
            for it in rows
            if isinstance(it.get("f3"), (int, float))
            and not any(mk in it["f14"] for mk in ("Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"))
        ][:10]
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 板块榜失败: %s", _scrub(str(e)))
    # 5) 市场宽度（涨停/跌停家数，东财 push2ex 池计数；失败降级 None，向后兼容只加字段）
    try:
        out["market_breadth"] = _market_breadth()
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 涨停家数失败: %s", _scrub(str(e)))
    return out


@app.get("/api/dashboard")
def dashboard():
    """大盘看板：多指数 + 涨跌家数 + 热门股 + 行业板块（公共缓存 30s，无用户数据）。"""
    from stockflow.dataflows.cache import cached
    try:
        return cached("web:dashboard:v2", 30, _dashboard_payload)
    except Exception as e:
        logging.getLogger("stockflow").warning("dashboard 失败: %s", _scrub(str(e)))
        raise HTTPException(502, "行情获取失败，请稍后重试")


@app.get("/api/limit-up")
def limit_up():
    """涨停池/连板梯队（公开行情，公共缓存 60s）。

    返回 {ok, items:[{code,name,price,chg_pct,amount,days_on_board,seal_amount,
    first_seal_time,last_seal_time,open_limit_count,days_ct,industry}],
    market_breadth:{limit_up_count, limit_down_count}, note}。
    按连板数降序；盘后返回当日盘后数据；非交易日为空池。
    """
    from stockflow.dataflows.cache import cached
    try:
        return cached("web:limitup:v1", 60, _limit_up_payload)
    except HTTPException:
        raise
    except Exception as e:
        logging.getLogger("stockflow").warning("limit-up 失败: %s", _scrub(str(e)))
        raise HTTPException(502, "涨停池数据获取失败，请稍后重试")


@app.post("/api/session/{token}/reset")
def reset_session(token: str):
    """手动清空会话（key + 历史 + 自选 + 模拟账户）。"""
    with _LOCK:
        _SESSIONS.pop(token, None)
        for tid in [t for t, v in _TASKS.items() if v["token"] == token]:
            _TASKS.pop(tid, None)
        _USER_LOCKS.pop(token, None)
    storage.delete_session(token)   # 库里也删（失败仅记日志）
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


# ---------- 个股行情接口套件（公开数据，腾讯主源 + 备源降级） ----------
# 数据源规格见 D:\Zcode\stockflow-research\DATA_SOURCES.md（2026-09-09 实测）：
# 腾讯系（qt/ifzq/smartbox）主源；东财用 push2delay 镜像与 push2his 的 fflow/trends2；
# push2.eastmoney.com 与 akshare 在本网络不可用，禁止引用。
_TX_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _tx_symbol(ticker: str) -> str:
    """腾讯/新浪通用的带市场前缀代码：6/9→sh、4/8→bj（北交所）、其余→sz。

    三分支版本（akshare_source._fetch_ohlc_tencent 同款）：920 开头也是 bj，
    sh920002 实测返回空字段，前缀规则必须对。
    """
    t = str(ticker).strip().lower()
    for p in ("sh", "sz", "bj"):        # 已带前缀的直接用
        if t.startswith(p):
            return t
    if t.startswith("92"):             # 920 开头是北交所（sh920002 实测返回空）
        return "bj" + t
    return ("sh" if t.startswith(("6", "9")) else
            "bj" if t.startswith(("4", "8")) else "sz") + t


def _em_secid(symbol: str) -> str:
    """东财 secid = {market}.{code}：sh→1.、sz/bj→0.（北交所归 0，实测）。"""
    return ("1." if symbol.startswith("sh") else "0.") + symbol[2:]


def _f(v, default=None):
    """安全转 float（腾讯/东财字段全是字符串）。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _validate_symbol(code: str) -> str:
    """校验并归一化为带前缀代码：接受 sh600519 / 600519 / sz000001 / bj920xxx。"""
    c = str(code).strip().lower()
    if not c:
        raise HTTPException(400, "代码不能为空")
    symbol = _tx_symbol(c)
    bare = symbol[2:]
    if not (len(bare) == 6 and bare.isdigit()):
        raise HTTPException(400, f"不是有效的 A 股代码: {code!r}")
    return symbol


# 1) 日/周/月 K 线（前复权）：腾讯 ifzq fqkline 主源，新浪 getKLineData 备源（不复权需标注）
@app.get("/api/kline/{code}")
def kline(code: str, period: str = "day", limit: int = 120):
    """K 线：GET /api/kline/{code}?period=day|week|month&limit=120。

    返回 {ok, code, period, adjusted, source, items: [{date,open,close,high,low,volume,amount}]}。
    主源腾讯 fqkline（qfq 前复权）；备源新浪 getKLineData（不复权，adjusted:false 标注），
    周月 K 备源无对应周期，用日线重采样。当日 TTL 15 分钟，历史 12h（DATA_SOURCES 建议）。
    """
    from stockflow.dataflows.cache import cached
    import datetime as dt
    if period not in ("day", "week", "month"):
        raise HTTPException(400, f"period 仅支持 day/week/month: {period!r}")
    limit = max(1, min(int(limit), 640))
    symbol = _validate_symbol(code)

    def _fetch() -> dict:
        import requests
        # 主源：腾讯 ifzq fqkline（前复权 qfq；返回 key 是 qfqday/qfqweek/qfqmonth，
        # 不复权时是 day/week/month，两个 key 都要兼容）
        try:
            r = requests.get(
                f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},{period},,,{limit},qfq",
                headers=_TX_UA, timeout=20)
            r.raise_for_status()
            node = (r.json().get("data") or {}).get(symbol) or {}
            rows = node.get(f"qfq{period}") or node.get(period) or []
            items = []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) < 6:
                    continue  # 行格式: [日期,开,收,高,低,量(手),...尾部可能有扩展位]，取前 6 位
                o, c = _f(row[1]), _f(row[2])
                if o is None or c is None:
                    continue
                items.append({"date": str(row[0]), "open": o, "close": c,
                              "high": _f(row[3]), "low": _f(row[4]),
                              "volume": _f(row[5]), "amount": _f(row[6]) if len(row) > 6 else None})
            if items:
                return {"ok": True, "code": symbol, "period": period,
                        "adjusted": True, "source": "tencent",
                        "items": items[-limit:]}
        except Exception as e:
            logging.getLogger("stockflow").warning(
                "kline 腾讯源失败 %s: %s", symbol, _scrub(str(e)))
        # 备源：新浪 CN_MarketDataService.getKLineData（jsono 包装、不复权、仅日线；
        # 周/月用日线重采样近似——周期边界按 ISO 周首日/月份首日聚合）
        try:
            r = requests.get(
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var/CN_MarketDataService.getKLineData",
                params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": min(limit * 7, 1970)},
                headers=_TX_UA, timeout=20)
            body = r.text
            arr = json.loads(body[body.index("["):body.rindex("]") + 1])
            daily = [{"date": it["day"], "open": _f(it["open"]), "close": _f(it["close"]),
                      "high": _f(it["high"]), "low": _f(it["low"]),
                      "volume": _f(it["volume"]), "amount": None}
                     for it in arr if all(_f(it.get(k)) is not None
                                          for k in ("open", "close", "high", "low"))]
            if period == "day":
                items = daily[-limit:]
            else:
                # 日线重采样：ISO 周首日 / 月首日分组，开=首日开、收=末日收、高=最高、低=最低
                buckets: dict = {}
                for it in daily:
                    d = dt.date.fromisoformat(it["date"])
                    k = (d - dt.timedelta(days=d.weekday())).isoformat() if period == "week" \
                        else d.strftime("%Y-%m")
                    b = buckets.setdefault(k, {"date": k, "open": it["open"],
                                               "close": it["close"], "high": it["high"],
                                               "low": it["low"], "volume": 0.0, "amount": None})
                    b["close"] = it["close"]
                    b["high"] = max(b["high"], it["high"])
                    b["low"] = min(b["low"], it["low"])
                    b["volume"] = (b["volume"] or 0) + (it["volume"] or 0)
                items = list(buckets.values())[-limit:]
            if items:
                return {"ok": True, "code": symbol, "period": period,
                        "adjusted": False, "source": "sina",
                        "note": "新浪备源不支持前复权，数据为不复权价（跨除权日会跳空）"
                                + ("；周/月K由日线重采样" if period != "day" else ""),
                        "items": items}
            raise RuntimeError("两个数据源均未返回K线数据")
        except Exception as e:
            logging.getLogger("stockflow").warning(
                "kline 新浪备源失败 %s: %s", symbol, _scrub(str(e)))
            raise RuntimeError("K线数据获取失败")

    today = dt.date.today().isoformat()
    # 当日（盘中）15 分钟缓存；收盘后属历史数据，12h 足够（DATA_SOURCES TTL 建议）
    ttl = 900 if dt.date.today().weekday() < 5 else 12 * 3600
    key = f"web:kline:{symbol}:{period}:{limit}:{today}"
    try:
        return cached(key, ttl, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("kline 失败 %s: %s", symbol, _scrub(str(e)))
        raise HTTPException(502, "K线数据获取失败，请稍后重试")


# 2) 当日分时：腾讯 ifzq minute/query 主源，东财 trends2 备源
@app.get("/api/intraday/{code}")
def intraday(code: str):
    """当日分时：返回 {ok, code, source, items: [{time, price, volume, avg_price}]}。

    腾讯源：每行 "HHMM 价格 累计量(手) 累计额(元)"，均价=累计额/(累计量*100) 算出；
    东财 trends2 备源：自带均价列。缓存 15s（DATA_SOURCES 建议）。
    """
    from stockflow.dataflows.cache import cached
    symbol = _validate_symbol(code)

    def _fetch() -> dict:
        import requests
        # 主源：腾讯 minute/query（数据干净，单日）
        try:
            r = requests.get(f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={symbol}",
                             headers=_TX_UA, timeout=20)
            r.raise_for_status()
            lines = (((r.json().get("data") or {}).get(symbol) or {})
                    .get("data") or {}).get("data") or []
            items = []
            for ln in lines:
                seg = str(ln).split()
                if len(seg) < 3:
                    continue
                price = _f(seg[1])
                if price is None:
                    continue
                cum_vol, cum_amt = _f(seg[2]), _f(seg[3]) if len(seg) > 3 else None
                # 均价 = 累计成交额 / (累计成交量(手) * 100)；量转手数
                avg = round(cum_amt / (cum_vol * 100), 3) if (cum_amt and cum_vol) else None
                items.append({"time": f"{seg[0][:2]}:{seg[0][2:]}", "price": price,
                              "volume": cum_vol, "avg_price": avg})
            if items:
                return {"ok": True, "code": symbol, "source": "tencent", "items": items}
        except Exception as e:
            logging.getLogger("stockflow").warning(
                "intraday 腾讯源失败 %s: %s", symbol, _scrub(str(e)))
        # 备源：东财 trends2（镜像域名实测更稳；统一带 push2delay 风格 UA）
        try:
            r = requests.get(
                "https://push2delay.eastmoney.com/api/qt/stock/trends2/get",  # 镜像域名更稳（DATA_SOURCES 建议）
                params={"secid": _em_secid(symbol),
                        "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                        "ndays": 1, "iscr": 0},
                headers=_EM_UA, timeout=20)
            trends = ((r.json().get("data") or {}).get("trends")) or []
            items = []
            for ln in trends:
                seg = str(ln).split(",")
                if len(seg) < 8:
                    continue
                price = _f(seg[2])
                if price is None:
                    continue
                items.append({"time": seg[0].split(" ")[-1], "price": price,
                              "volume": _f(seg[5]), "avg_price": _f(seg[7])})
            if items:
                return {"ok": True, "code": symbol, "source": "eastmoney", "items": items}
        except Exception as e:
            logging.getLogger("stockflow").warning(
                "intraday 东财备源失败 %s: %s", symbol, _scrub(str(e)))
        raise RuntimeError("分时数据获取失败")

    try:
        return cached(f"web:intraday:{symbol}", 15, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("intraday 失败 %s: %s", symbol, _scrub(str(e)))
        raise HTTPException(502, "分时数据获取失败，请稍后重试")


# 3) 搜索联想：腾讯 smartbox 主源，新浪 suggest3 备源
@app.get("/api/search")
def search(q: str = ""):
    r"""搜索联想：[{code(带前缀), name, market}]，限前 10 条；q 为空/太短返回 []。

    腾讯 smartbox：纯文本 v_hint="sh~600519~\u8d35...~gzmt~GP-A^..."，名称 \u 转义要解码；
    新浪 suggest3：var info="名称,11,代码,sh代码,..." GBK。缓存 1h（词表稳定）。
    """
    from stockflow.dataflows.cache import cached
    q = (q or "").strip()
    if len(q) < 1:
        return {"ok": True, "q": q, "items": []}

    def _fetch() -> dict:
        import requests
        from urllib.parse import quote
        # 主源：腾讯 smartbox（结构规整：市场~代码~名称~拼音~类别）
        try:
            r = requests.get(
                f"https://smartbox.gtimg.cn/s3/?v=2&q={quote(q, encoding='utf-8')}&t=all",
                headers=_TX_UA, timeout=8)
            body = r.content.decode("utf-8", errors="ignore")
            m = re.search(r'v_hint="([^"]*)"', body)
            items = []
            if m and m.group(1):
                for entry in m.group(1).split("^"):
                    f = entry.split("~")
                    if len(f) < 3 or not f[0] or not f[1]:
                        continue
                    try:  # 名称 \uXXXX 转义还原（json.loads 带引号法）
                        name = json.loads(f'"{f[2]}"') if "\\u" in f[2] else f[2]
                    except Exception:
                        name = f[2]
                    items.append({"code": f"{f[0]}{f[1]}", "name": name,
                                  "market": f[0], "type": f[4] if len(f) > 4 else ""})
                    if len(items) >= 10:
                        break
            if items:
                return {"ok": True, "q": q, "source": "tencent", "items": items}
        except Exception as e:
            logging.getLogger("stockflow").warning("search 腾讯源失败: %s", _scrub(str(e)))
        # 备源：新浪 suggest3（var info="..."; GBK 解码；key 传原始词，requests 自动编码，
        # 预先 quote 会被二次 percent-encode 导致真实查询双重编码）
        try:
            r = requests.get(
                "https://suggest3.sinajs.cn/suggest/type=&name=info",
                params={"key": q},
                headers={"User-Agent": _TX_UA["User-Agent"],
                         "Referer": "https://finance.sina.com.cn"}, timeout=8)
            body = r.content.decode("gbk", errors="ignore")
            m = re.search(r'info="([^"]*)"', body)
            items = []
            if m and m.group(1):
                for entry in m.group(1).split(";"):
                    f = entry.split(",")
                    if len(f) < 4 or not f[3]:
                        continue
                    code = f[3].strip()
                    items.append({"code": code, "name": f[0].strip(),
                                  "market": code[:2] if code[:2] in ("sh", "sz", "bj") else "",
                                  "type": f[1].strip()})
                    if len(items) >= 10:
                        break
            if items:
                return {"ok": True, "q": q, "source": "sina", "items": items}
            return {"ok": True, "q": q, "source": "sina", "items": []}  # 真无结果是空集，不是故障
        except Exception as e:
            logging.getLogger("stockflow").warning("search 新浪备源失败: %s", _scrub(str(e)))
            raise RuntimeError("搜索数据源均不可用")

    try:
        return cached(f"web:search:{q.lower()}", 3600, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("search 失败: %s", _scrub(str(e)))
        raise HTTPException(502, "搜索服务不可用，请稍后重试")


# 4) 个股结构化快照：腾讯 qt.gtimg.cn 一发 88 字段（替代 /api/quote 的文本长串；
#    /api/quote 保持不动，有调用方在用）
@app.get("/api/snapshot/{code}")
def snapshot(code: str):
    """个股结构化快照（腾讯 qt 88 字段一发）。缓存 5s。

    返回现价/涨跌额/涨跌幅/今开/昨收/最高/最低/成交量/成交额/换手/量比/PE/PB/
    总市值/流通市值/五档买卖盘(b1-b5+p1-p5/pb1-pb5)/涨跌停价/名称/市场。
    """
    from stockflow.dataflows.cache import cached
    symbol = _validate_symbol(code)

    def _fetch() -> dict:
        import requests
        r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        body = r.content.decode("gbk", errors="ignore")
        m = re.search(r'v_' + symbol + r'="([^"]*)"', body)
        if not m:
            raise RuntimeError("快照上游未返回该代码（字段缺失）")
        f = m.group(1).split("~")
        if len(f) < 50:
            raise RuntimeError("快照上游字段不足")

        def _px(i):
            return _f(f[i]) if len(f) > i else None

        def _bidask(base, n=5):
            """五档：买[9..18]/卖[19..28] 价量交替（DATA_SOURCES 1.4 字段位表）。"""
            out = {}
            for i in range(1, n + 1):
                out[f"p{i}"] = _px(base + (i - 1) * 2)
                out[f"q{i}"] = _px(base + (i - 1) * 2 + 1)
            return out

        bids = _bidask(9)     # 买一~买五：价格[9,11,13,15,17] 量[10,12,14,16,18]
        asks = _bidask(19)    # 卖一~卖五：价格[19,21,23,25,27] 量[20,22,24,26,28]
        return {
            "ok": True, "code": symbol, "name": f[1], "market": f[60].strip() if len(f) > 60 else "",
            "price": _px(3), "prev_close": _px(4), "open": _px(5),
            "change": _px(31), "change_pct": _px(32),
            "high": _px(33), "low": _px(34),
            "volume": _px(36),              # 手
            "amount": _px(37),              # 万元
            "turnover_pct": _px(38),        # 换手率%
            "pe_ttm": _px(39), "amplitude_pct": _px(43),
            "float_mv": _px(44),            # 流通市值(亿)
            "total_mv": _px(45),            # 总市值(亿)
            "pb": _px(46), "limit_up": _px(47), "limit_down": _px(48),
            "volume_ratio": _px(49),        # 量比
            "avg_price": _px(51), "pe_dynamic": _px(52), "pe_static": _px(53),
            "bid": bids, "ask": asks,
            "time": f[30] if len(f) > 30 else None,
        }

    try:
        return cached(f"web:snapshot:{symbol}", 5, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("snapshot 失败 %s: %s", symbol, _scrub(str(e)))
        raise HTTPException(502, "快照数据获取失败，请稍后重试")


# 5) 个股资金流（东财 fflow/daykline，唯一源——腾讯 ff_ 已废弃）
@app.get("/api/moneyflow/{code}")
def moneyflow(code: str, days: int = 10):
    """个股资金流：近期每日主力/超大单/大单/中单/小单净流入（元）。

    注：东财 fflow/daykline 的行按 fields2 序为 f51日期/f52主力/f53小单/f54中单/f55大单/
    f56~f59 各类占比/f60 主力占比/f61收盘/f62涨跌%；"超大单"=主力-大单（东财口径：
    主力 = 超大单+大单）。源选择（实测）：push2his http 完整尊重 lmt 返回多日；push2delay
    https 忽略 lmt 只回最近 1 日（故作降级源）；push2his https 在本网络偶发断连不用。
    当日实时资金流无可用免费路径（腾讯 ff_ 已废），仅提供日级历史。缓存 10 分钟。
    """
    from stockflow.dataflows.cache import cached
    symbol = _validate_symbol(code)
    days = max(1, min(int(days), 120))

    def _fetch() -> dict:
        import requests
        params = {"secid": _em_secid(symbol),
                  "fields1": "f1,f2,f3,f7",
                  "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
                  "klt": 101, "lmt": days}
        klines = []
        for url in ("http://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
                    "https://push2delay.eastmoney.com/api/qt/stock/fflow/daykline/get"):
            try:
                r = requests.get(url, params=params, headers=_EM_UA, timeout=8)
                klines = ((r.json().get("data") or {}).get("klines")) or []
                if klines:
                    break
            except Exception as e:
                logging.getLogger("stockflow").warning(
                    "moneyflow 源失败 %s %s: %s", symbol, url.split("//")[1].split(".")[0],
                    _scrub(str(e)))
        items = []
        for ln in klines:
            seg = str(ln).split(",")
            if len(seg) < 13:
                continue
            main, small, mid = _f(seg[1]), _f(seg[2]), _f(seg[3])
            big = _f(seg[4])
            if main is None:
                continue
            items.append({
                "date": seg[0],
                "main_net": main,          # 主力净流入(元)
                "super_net": (main - big) if big is not None else None,   # 超大单 = 主力-大单
                "big_net": big, "mid_net": mid, "small_net": small,
                "main_pct": _f(seg[6]),     # 主力净流入占比%
                "close": _f(seg[11]), "chg_pct": _f(seg[12]),
            })
        if not items:
            raise RuntimeError("资金流上游未返回数据（或该代码无资金流数据）")
        return {"ok": True, "code": symbol,
                "note": "单位：元，负值为净流出；超大单=主力-大单（东财口径）",
                "items": items}

    try:
        return cached(f"web:moneyflow:{symbol}:{days}", 600, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("moneyflow 失败 %s: %s", symbol, _scrub(str(e)))
        raise HTTPException(502, "资金流数据获取失败，请稍后重试")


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
    """确保会话有账户结构：cash/positions/orders/decisions（懒创建即写穿落库）。"""
    if "account" not in s:
        s["account"] = {
            "cash": _PAPER_INIT_CASH,
            "positions": {},   # ticker -> {qty, avg_cost, bought_at, analysis_id}
            "orders": [],      # {time, side, ticker, qty, price, note, analysis_id}
            "decisions": [],   # {time, ticker, action, confidence, target_price, price_then, analysis_id}
        }
        with _LOCK:
            for tok, sess in _SESSIONS.items():
                if sess is s:
                    _persist(tok, s)
                    break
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
    """模拟账户：现金/持仓/订单流（现价实时估值，盈亏含已计入的成本费用）。"""
    from webapp import prefs as prefs_mod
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
        # 实际生效的费率（前端设置页/成本口径展示用；来源 prefs 或 default）
        "fee_policy": prefs_mod.resolve_rates(prefs_mod.get_prefs()),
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
    from webapp import prefs as prefs_mod
    today = dt.date.today().isoformat()
    gross = round(price * body.qty, 2)
    rates = prefs_mod.resolve_rates(prefs_mod.get_prefs())
    fees = prefs_mod.calc_fees(side, gross, rates)
    # 现金净变动（带符号）：买入支出含费用，卖出收入扣费用
    net_cash_change = round(-(gross + fees["total"]) if side == "buy"
                            else gross - fees["total"], 2)
    with _LOCK:
        if side == "buy":
            # 含费用成本：佣金+过户费计入股成本（avg_cost），持仓盈亏自然扣掉买入费
            outlay = gross + fees["total"]
            if outlay > acc["cash"]:
                raise HTTPException(400, f"资金不足：需 {outlay:,.2f} 元（含费用 "
                                         f"{fees['total']:,.2f} 元），可用 {acc['cash']:,.2f} 元")
            acc["cash"] -= outlay
            p = acc["positions"].get(t)
            if p:
                total_qty = p["qty"] + body.qty
                p["avg_cost"] = (p["avg_cost"] * p["qty"] + outlay) / total_qty
                p["qty"] = total_qty
            else:
                acc["positions"][t] = {"qty": body.qty, "avg_cost": outlay / body.qty,
                                       "bought_at": today, "analysis_id": body.analysis_id}
        else:
            p = acc["positions"].get(t)
            if not p or p["qty"] < body.qty:
                raise HTTPException(400, "持仓不足")
            if p.get("bought_at") == today:
                raise HTTPException(400, "A 股 T+1：当日买入的股票不可当日卖出")
            # 卖出净额扣印花税+佣金+过户费
            acc["cash"] += gross - fees["total"]
            p["qty"] -= body.qty
            if p["qty"] == 0:
                acc["positions"].pop(t)
        acc["orders"].append({
            "time": datetime.now().isoformat(timespec="seconds"),
            "side": side, "ticker": t, "qty": body.qty, "price": round(price, 2),
            "gross": gross, "fees": fees, "fee_total": fees["total"],
            "net_cash_change": net_cash_change,
            "analysis_id": body.analysis_id,
        })
        if len(acc["orders"]) > 500:
            acc["orders"] = acc["orders"][-500:]
        _persist(token, s)
    return {"ok": True, "price": round(price, 2), "side": side, "qty": body.qty,
            "gross": gross, "fees": fees, "fee_total": fees["total"],
            "net_cash_change": net_cash_change,
            "cash_after": round(acc["cash"], 2),
            "rates_used": {k: rates[k] for k in prefs_mod.DEFAULT_FEES},
            "rates_source": rates["sources"]}


# ---------- AI 决策准确率（D3 扩展：按动作/信心档分层的胜率统计） ----------

def _judge_history(items: list) -> tuple:
    """按 5 日窗口逐条评判历史决策（track / accuracy 共用，不新表不落库）。

    口径与 backtest.py 一致（不改动）：决策日收盘为基，5 个交易日后收盘对比；
    买入且 ret > +1% 赢；卖出且 ret < -1% 赢；持有不计入；|ret| ≤ 1% 记平。
    返回 (judged, pending)：judged 每条含 ret_5d / win / result / expected；
    数据源失败或窗口未满 5 日 → 该条归 pending（不猜结果）。
    """
    import datetime as dt
    from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
    judged, pending = [], []
    for it in items:
        if it.get("action") == "持有":
            continue
        action = it.get("action")
        expected = 1.0 if action == "买入" else -1.0   # 期望方向阈值（%）
        rec = {"ticker": it["ticker"], "trade_date": it["trade_date"],
               "action": action, "confidence": it["confidence"],
               "created_at": it["created_at"], "task_id": it["task_id"],
               "ret_5d": None, "win": None,
               "expected": expected, "result": None}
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
                ret5 = (float(df.iloc[i + 5]["收盘"]) / float(df.iloc[i]["收盘"]) - 1) * 100
                ret5 = round(ret5, 2)   # 先取整再判定：展示值与赢/平口径一致（恰 ±1.00% 记平）
                rec["ret_5d"] = ret5
                if abs(ret5) <= 1.0:
                    rec["win"] = False
                    rec["result"] = "平"
                elif action == "买入":
                    rec["win"] = ret5 > 1.0
                    rec["result"] = "赢" if rec["win"] else "输"
                else:
                    rec["win"] = ret5 < -1.0
                    rec["result"] = "赢" if rec["win"] else "输"
                judged.append(rec)
            else:
                pending.append(rec)
        except Exception:
            pending.append(rec)
    return judged, pending


def _conf_tier(confidence) -> str:
    """信心档：high ≥0.8 / mid 0.6-0.8 / low <0.6（缺值归 low）。"""
    try:
        c = float(confidence)
    except (TypeError, ValueError):
        return "low"
    return "high" if c >= 0.8 else "mid" if c >= 0.6 else "low"


def _agg_bucket(recs: list) -> dict:
    """单桶聚合：{n, win_rate_pct, avg_ret_pct}（无样本 → 全 None）。"""
    if not recs:
        return {"n": 0, "win_rate_pct": None, "avg_ret_pct": None}
    wins = sum(1 for r in recs if r["win"])
    return {"n": len(recs),
            "win_rate_pct": round(wins / len(recs) * 100, 1),
            "avg_ret_pct": round(sum(r["ret_5d"] for r in recs) / len(recs), 2)}


def _accuracy_buckets(judged: list) -> tuple:
    """judged → (by_action, by_confidence)。by_action 固定含买入/卖出两键，
    by_confidence 固定含 high/mid/low 三键（无样本 n=0，前端好画空态）。"""
    by_action = {"买入": _agg_bucket([r for r in judged if r["action"] == "买入"]),
                 "卖出": _agg_bucket([r for r in judged if r["action"] == "卖出"])}
    tiers = {"high": [], "mid": [], "low": []}
    for r in judged:
        tiers[_conf_tier(r["confidence"])].append(r)
    by_confidence = {k: _agg_bucket(v) for k, v in tiers.items()}
    return by_action, by_confidence


_ACCURACY_NOTE = ("口径：决策日收盘为基，5 个交易日后收盘对比（腾讯前复权K线）；"
                  "买入且 5 日涨 >+1% 记赢，卖出且 5 日跌 <-1% 记赢，|涨跌| ≤1% 记平，"
                  "持有不计入；与 backtest.py 回测同口径。")


@app.get("/api/paper/{token}/track")
def paper_track(token: str):
    """决策跟踪：该用户所有 AI 决策 vs 实际走势的胜率统计（D3）。

    规则（与 backtest.py 同口径）：买入且 5 日涨 > +1% → 赢；卖出且 5 日跌 < -1% → 赢；
    持有不计入。历史决策来自 session["history"]，5 日收益用腾讯 K 线计算。
    扩展（向后兼容）：stats 新增 by_action / by_confidence / pending_count；
    judged 每条新增 expected（期望阈值）与 result（赢/输/平）。
    """
    s = _existing_session(token)
    items = s.get("history", [])
    judged, pending = _judge_history(items)
    by_action, by_confidence = _accuracy_buckets(judged)
    wins = sum(1 for r in judged if r["win"])
    stats = {
        "n_total": len(items), "n_judged": len(judged), "n_pending": len(pending),
        "n_win": wins, "win_rate_pct": round(wins / len(judged) * 100, 1) if judged else None,
        "avg_ret_5d_pct": round(sum(r["ret_5d"] for r in judged) / len(judged), 2) if judged else None,
        # ---- 扩展字段（新增，不动旧字段） ----
        "pending_count": len(pending),
        "by_action": by_action,
        "by_confidence": by_confidence,
    }
    return {"stats": stats, "judged": list(reversed(judged)), "pending": pending}


@app.get("/api/paper/{token}/accuracy")
def paper_accuracy(token: str):
    """AI 决策准确率分析（读同一 session history，按 track 同口径聚合，不新表）。

    返回分层胜率（按动作 / 按信心档）+ 最近 10 条已评判明细；
    60s 公共缓存（照 dashboard 的 cached 用法，key 含 token 保证用户隔离）。
    """
    from stockflow.dataflows.cache import cached
    s = _existing_session(token)
    items = s.get("history", [])

    def _payload() -> dict:
        judged, _pending = _judge_history(items)
        by_action, by_confidence = _accuracy_buckets(judged)
        wins = sum(1 for r in judged if r["win"])
        total = {
            "n_judged": len(judged), "n_win": wins,
            "win_rate_pct": round(wins / len(judged) * 100, 1) if judged else None,
            "avg_ret_5d_pct": round(sum(r["ret_5d"] for r in judged) / len(judged), 2) if judged else None,
        }
        recent = [
            {"created_at": r["created_at"], "ticker": r["ticker"], "action": r["action"],
             "confidence": r["confidence"], "ret_5d": r["ret_5d"],
             "win": r["win"], "result": r["result"]}
            for r in list(reversed(judged))[:10]
        ]
        return {"total": total, "by_action": by_action,
                "by_confidence": by_confidence, "recent": recent,
                "note": _ACCURACY_NOTE}

    return cached(f"web:accuracy:{token}", 60, _payload)


# ---------- 策略信号回测（规则信号，非 AI；判定口径与 _judge_history 一致） ----------
@app.get("/api/backtest/{code}")
def backtest_signals_api(code: str, days: int = 250):
    """规则信号回测：GET /api/backtest/{code}?days=250（days 60~500 clamp）。

    MA5/MA20 交叉 + MACD/RSI 过滤生成买卖信号，按 5 日 ±1% 口径判定胜率
    （与 AI 决策准确率同口径）。信号/判定/聚合全在 webapp.backtest_signals
    纯函数模块；本路由只做取数（腾讯日线）与兜底。缓存 1h（key 含 code+days）。
    """
    import datetime as dt
    from stockflow.dataflows.cache import cached
    from webapp.backtest_signals import backtest_payload, generate_signals
    from stockflow.dataflows.akshare_source import _fetch_ohlc_tencent
    from stockflow.dataflows.indicators import attach_all_indicators

    symbol = _validate_symbol(code)
    days = max(60, min(int(days), 500))
    bare = symbol[2:]

    def _fetch() -> dict:
        today = dt.date.today().isoformat()
        start = (dt.date.fromisoformat(today) -
                 dt.timedelta(days=int(days * 1.6) + 40)).isoformat()
        df = None
        try:
            df = _fetch_ohlc_tencent(symbol, start, today, retries=2)
        except Exception:
            df = None
        if df is None or df.empty:
            return {"ok": False, "error": "数据源不可用"}   # 200 返回，不抛 500
        # 中文列 → 英文列并升序（_fetch_ohlc_tencent 不保证顺序，须显式排序）
        df = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                                "最高": "high", "最低": "low",
                                "成交量": "volume", "成交额": "amount"})
        df["date"] = df["date"].astype(str)
        df = df.sort_values("date").reset_index(drop=True).tail(days).reset_index(drop=True)
        df = attach_all_indicators(df)
        df = generate_signals(df)
        # 名称：与 stock_detail/_ticker_name 同款腾讯快照字段位（拿不到回落代码）
        name = None
        try:
            import requests
            r = requests.get(f"https://qt.gtimg.cn/q={symbol}",
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            parts = r.content.decode("gbk", errors="ignore").split("~")
            if len(parts) > 1 and parts[1]:
                name = parts[1]
        except Exception:
            name = None
        payload = backtest_payload(df, bare, name or bare)
        payload["days"] = days   # 响应里的 days 回报请求口径（clamp 后）
        return payload

    key = f"web:backtest:{symbol}:{days}"
    try:
        return cached(key, 3600, _fetch)
    except Exception as e:
        logging.getLogger("stockflow").warning("backtest 失败 %s: %s", symbol, _scrub(str(e)))
        return {"ok": False, "error": "数据源不可用"}
