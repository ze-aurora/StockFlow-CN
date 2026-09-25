"""定时分析 + 批量分析进程内调度器（替代第三方付费软件的同名功能，0 元实现）。

设计约束（改动前必读）：
- 零新增第三方依赖：只用 Python 标准库 + 项目已有的 FastAPI/ThreadPoolExecutor 模式
  （项目没有 apscheduler，也绝不引入）。
- 调度循环寄生在 web 进程内：一条 daemon 线程轮询 + threading.Event 优雅停止。
  绝不注册 Windows 计划任务、绝不再起进程（会和启动器 Job Object 打架）。
- 逐只分析复用她已有的分析入口 webapp.server._run_analysis（server.py:198），
  与 /api/batch/{token} 批量分析同一套语义（写 _TASKS、会话 history、Mongo 写穿）。
  测试可用 set_analyzer() 注入假分析函数，绝不真调 LLM。
- 状态持久化为明文 JSON：data/schedule/jobs.json 与 data/schedule/runs.json，
  不塞进她现有 Mongo 集合（避免和 mongod 生命周期绑死）。重启自动恢复，
  next_run 重算；上次遗留的 running 运行记录标记为中断。
- 预算保护（token 是真金白银）：
  * 单轮最多跑 max_stocks 只（默认 10，硬上限 20，可经 SF_SCHEDULE_MAX_STOCKS 放宽），
    超出部分截断并在 stopped_reason 里说明；
  * 逐只之间可配间隔 interval_sec（默认 5s，可经 SF_SCHEDULE_INTERVAL 调整，不打满限流）；
  * 连续 3 只失败视为额度/预算耗尽，提前停止整轮并写明原因。
- 禁止叠轮：到点时上一轮还没跑完 → 跳过本轮，job.last_status="skipped"，
  并落一条 stopped_reason="skipped: ..." 的运行记录。

接口契约（前端严格依赖，字段名不许改；token 走 query 参数，鉴权与其它路由同用
webapp.server._existing_session）：
  GET    /api/schedule/jobs                 → {"jobs":[{id,name,kind,symbols,time,days,cron,
                                enabled,max_stocks,last_run,last_status,next_run}],"total":int}
  POST   /api/schedule/jobs                 body {name,kind,symbols,time,days,max_stocks,enabled}
                                → {"ok":true,"job":{...}}；参数非法 422 {"detail":"中文原因"}
  PUT    /api/schedule/jobs/{id}            → 同上 job 结构
  DELETE /api/schedule/jobs/{id}            → {"ok":true}
  POST   /api/schedule/jobs/{id}/run-now    → {"ok":true,"run_id":str}（异步立刻返回）
  GET    /api/schedule/runs?job_id=&limit=  → {"runs":[{run_id,job_id,job_name,started,finished,
                                status,symbols_total,symbols_done,symbols_failed,
                                stopped_reason,details,task_ids}],"total":int}
                                task_ids = {股票代码: 该次分析的 task_id}，供前端跳 /api/report。
  GET    /api/schedule/jobs/{id}/history    → 同上 runs 结构
status ∈ running|done|partial|failed；跳过轮以 status=failed + stopped_reason 以 "skipped" 开头记录。

days 约定：cron/JS getDay 惯例，0=周日、1=周一 … 6=周六；None/空 = 每天。

接线（main.py，由用户自己加）：
    from webapp import scheduler
    # lifespan 启动段末尾： scheduler.start_scheduler()
    # lifespan 关停段（yield 之后）： scheduler.stop_scheduler()
    web.include_router(scheduler.router)
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger("stockflow")

router = APIRouter()

# ---------- 模块级状态 ----------
_ROOT = Path(__file__).resolve().parent.parent
_DATA_DIR = _ROOT / "data" / "schedule"   # 测试可 monkeypatch 到 tmp_path

_JOBS: Dict[str, dict] = {}               # job_id → 内部 job（含 token/created_at 等非契约字段）
_RUNS: List[dict] = []                   # 追加式运行历史（时间序）
_RUNNING_JOBS: set = set()               # 正在跑（含已排队）的 job_id → 防叠轮
_LOCK = threading.RLock()                  # 保护 _JOBS/_RUNS/_RUNNING_JOBS（可重入：路由持锁内调 _start_run）
_STOP_EVENT = threading.Event()           # 调度线程与单轮执行的优雅停止信号
_loop_thread: Optional[threading.Thread] = None
_RUN_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sf-run")

_analyzer: Optional[Callable[[str, str], None]] = None   # (token, ticker)；None 用默认

_RUNS_KEEP = 500                         # 运行历史上限（超出裁最旧）
_DETAILS_KEEP = 100                      # 单轮 details 条数上限
MAX_CONSECUTIVE_FAILURES = 3             # 预算/额度耗尽保护：连续 N 只失败提前停
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

JOB_FIELDS = ("id", "name", "kind", "symbols", "time", "days", "cron", "enabled",
              "max_stocks", "last_run", "last_status", "next_run")
RUN_FIELDS = ("run_id", "job_id", "job_name", "started", "finished", "status",
              "symbols_total", "symbols_done", "symbols_failed",
              "stopped_reason", "details", "task_ids")


def _default_max_stocks() -> int:
    return int(os.environ.get("SF_SCHEDULE_MAX_STOCKS", "20"))


def _default_interval() -> float:
    return float(os.environ.get("SF_SCHEDULE_INTERVAL", "5"))


def _tick_seconds() -> float:
    return float(os.environ.get("SF_SCHEDULE_TICK", "15"))


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _scrub_msg(s: str) -> str:
    """异常文本入详情前先脱敏（复用 server._scrub，导不到就截断兜底）。"""
    try:
        from webapp import server
        return server._scrub(s)
    except Exception:
        return s


# ---------- 持久化（明文 JSON，原子写） ----------
def _jobs_path() -> Path:
    return _DATA_DIR / "jobs.json"


def _runs_path() -> Path:
    return _DATA_DIR / "runs.json"


def _write_json(path: Path, data) -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        if not path.exists():
            return default
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, type(default)) else default
    except Exception as e:
        logger.warning("调度状态文件损坏，忽略（%s: %r）", path, e)
        return default


def _save_jobs() -> None:
    _write_json(_jobs_path(), list(_JOBS.values()))


def _save_runs() -> None:
    if len(_RUNS) > _RUNS_KEEP:
        del _RUNS[:-_RUNS_KEEP]
    _write_json(_runs_path(), _RUNS)


def _load_state() -> None:
    """从磁盘恢复任务与运行历史；next_run 一律按当前时间重算，
    上次进程遗留的 running 记录标为中断（进程已死，没人能把它写完）。"""
    now = datetime.now()
    with _LOCK:
        _JOBS.clear()
        for j in _read_json(_jobs_path(), []):
            if isinstance(j, dict) and j.get("id"):
                _JOBS[j["id"]] = j
        for job in _JOBS.values():
            if job.get("enabled") and job.get("time"):
                job["next_run"] = _compute_next_run(job["time"], job.get("days"), now)
            else:
                job["next_run"] = None
        runs = _read_json(_runs_path(), [])
        _RUNS.clear()
        changed = False
        for r in runs:
            if isinstance(r, dict) and r.get("run_id"):
                if r.get("status") == "running":
                    r["status"] = "failed"
                    r["finished"] = _iso(now)
                    r["stopped_reason"] = "进程重启，运行中断"
                    changed = True
                _RUNS.append(r)
        _RUNNING_JOBS.clear()   # 新进程里没有真实在跑的运行
        if _JOBS:
            _save_jobs()
        if changed:
            _save_runs()


def reload() -> None:  # 便于测试/热重载
    _load_state()


# ---------- 时间/校验工具 ----------
def _compute_next_run(time_str: str, days: Optional[List[int]],
                      base: datetime) -> Optional[str]:
    """从 base 起找下一个（严格晚于 base 的）合法触发时刻。days: None=每天，0=周日。"""
    m = _TIME_RE.match(time_str or "")
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    for offset in range(8):   # 最多向后找一周
        d = base.date() + timedelta(days=offset)
        if days:
            js_dow = (d.weekday() + 1) % 7   # Python 周一=0 → cron/JS 周日=0
            if js_dow not in days:
                continue
        candidate = datetime(d.year, d.month, d.day, hour, minute)
        if candidate > base:
            return _iso(candidate)
    return None


def _build_cron(time_str: str, days: Optional[List[int]]) -> Optional[str]:
    m = _TIME_RE.match(time_str or "")
    if not m:
        return None
    dow = ",".join(str(d) for d in sorted(set(days))) if days else "*"
    return f"{int(m.group(2))} {int(m.group(1))} * * {dow}"


def _v_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(422, "任务名 name 不能为空")
    if len(name.strip()) > 40:
        raise HTTPException(422, "任务名 name 不能超过 40 字")
    return name.strip()


def _v_kind(kind) -> str:
    if kind not in ("batch", "single"):
        raise HTTPException(422, "kind 只能是 batch（批量）或 single（单股）")
    return kind


def _v_symbols(symbols, kind: str) -> List[str]:
    if not isinstance(symbols, list) or not symbols:
        raise HTTPException(422, "symbols 不能为空，至少 1 只股票")
    if len(symbols) > 100:
        raise HTTPException(422, "symbols 超过 100 只，请拆分成多个任务")
    out = []
    for s in symbols:
        if not isinstance(s, str) or not (len(s.strip()) == 6 and s.strip().isdigit()):
            raise HTTPException(422, f"非法 A 股代码 {s!r}：须为 6 位数字（如 600036）")
        s = s.strip()
        if s not in out:
            out.append(s)
    if kind == "single" and len(out) != 1:
        raise HTTPException(422, "single 任务的 symbols 必须且只能 1 只股票")
    return out


def _v_time(time_str) -> str:
    m = _TIME_RE.match(time_str or "")
    if not m:
        raise HTTPException(422, "time 必须为 HH:MM 格式（如 15:30）")
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise HTTPException(422, "time 超出合法范围（00:00 ~ 23:59）")
    return f"{h:02d}:{mi:02d}"


def _v_days(days):
    if days is None:
        return None
    if not isinstance(days, list):
        raise HTTPException(422, "days 必须是整数列表（0=周日，1=周一 … 6=周六），或不传表示每天")
    out = []
    for d in days:
        if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6:
            raise HTTPException(422, "days 每项须为 0-6 的整数（0=周日，cron 惯例）")
        out.append(d)
    return sorted(set(out)) or None


def _v_max_stocks(v) -> int:
    hard = _default_max_stocks()
    if v is None:
        return min(10, hard)
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= hard:
        raise HTTPException(422, f"max_stocks 须在 1-{hard} 之间（token 预算保护上限，"
                                 "如需放宽请设环境变量 SF_SCHEDULE_MAX_STOCKS）")
    return v


def _v_interval(v):
    if v is None:
        return _default_interval()
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 3600:
        raise HTTPException(422, "interval_sec 须在 0-3600 秒之间")
    return float(v)


# ---------- 契约视图 ----------
def _public_job(job: dict) -> dict:
    return {k: job.get(k) for k in JOB_FIELDS}


def _public_run(run: dict) -> dict:
    return {k: run.get(k) for k in RUN_FIELDS}


# ---------- 分析依赖（可注入） ----------
def set_analyzer(fn: Optional[Callable[[str, str], None]]) -> None:
    """注入/恢复分析函数 fn(token, ticker)，异常视为该只失败。测试用假函数，绝不打真 LLM。"""
    global _analyzer
    _analyzer = fn


def _get_analyzer() -> Callable[[str, str], None]:
    if _analyzer is not None:
        return _analyzer
    return _default_analyzer


def _default_analyzer(token: str, ticker: str) -> Optional[str]:
    """复用 server._run_analysis（server.py:198），与她的批量分析路由同一入口。
    返回 task_id 供运行记录写入（回看报告要用它去 /api/report）。"""
    from webapp import server
    task_id = uuid.uuid4().hex[:12]
    server._TASKS[task_id] = {"token": token, "status": "running", "ticker": ticker,
                              "created_at": _iso(datetime.now())}
    server._run_analysis(task_id, token, ticker, None)
    task = server._TASKS.get(task_id) or {}
    if task.get("status") != "done":
        raise RuntimeError(task.get("error") or "分析未成功完成")
    return task_id


# ---------- 运行执行 ----------
def _new_run(job: dict, now: datetime, status: str,
             stopped_reason: Optional[str] = None,
             details: Optional[List[str]] = None) -> dict:
    return {
        "run_id": uuid.uuid4().hex[:12],
        "job_id": job["id"], "job_name": job["name"],
        "started": _iso(now),
        "finished": None if status == "running" else _iso(now),
        "status": status,
        "symbols_total": len(job.get("symbols") or []),
        "symbols_done": 0, "symbols_failed": 0,
        "stopped_reason": stopped_reason,
        "details": details or [],
        "task_ids": {},
    }


def _find_run(run_id: str) -> Optional[dict]:
    for r in reversed(_RUNS):
        if r.get("run_id") == run_id:
            return r
    return None


def _add_detail(rec: Optional[dict], line: str) -> None:
    if rec is None:
        return
    if len(rec["details"]) < _DETAILS_KEEP:
        rec["details"].append(line)
    elif len(rec["details"]) == _DETAILS_KEEP:
        rec["details"].append(f"（详情超过 {_DETAILS_KEEP} 条，后续已省略）")


def _start_run(job: dict) -> str:
    """开一轮运行（排队到单 worker 池，跨任务也串行，保护 LLM 额度）。
    叠轮保护：该 job 上一轮没跑完 → 落 skipped 记录，不重复提交。返回 run_id。"""
    now = datetime.now()
    job_id = job["id"]
    with _LOCK:
        if job_id in _RUNNING_JOBS:
            reason = "skipped: 到点时上一轮尚未结束，本轮跳过"
            rec = _new_run(job, now, "failed", stopped_reason=reason,
                           details=[reason])
            _RUNS.append(rec)
            _save_runs()
            live = _JOBS.get(job_id)
            if live is not None:
                live["last_run"] = _iso(now)
                live["last_status"] = "skipped"
                _save_jobs()
            logger.warning("调度跳过：%s（job=%s）", reason, job_id)
            return rec["run_id"]
        rec = _new_run(job, now, "running")
        _RUNS.append(rec)
        _RUNNING_JOBS.add(job_id)
        _save_runs()
    _RUN_POOL.submit(_execute_run, dict(job), rec["run_id"])
    return rec["run_id"]


def _resolve_token(job: dict) -> str:
    """运行时解析该往哪个会话写结果。

    建任务时存的 token 会随会话空闲 12h 过期（连 Mongo 文档一起删），
    继续用它跑分析 = 结果写进一个已死会话，她在 UI 里永远看不到。
    只在原会话**已不存在**时才改用最近活跃的已配 key 会话并把 job 的 token 自愈；
    会话还在但没配 key 就照旧失败（"LLM 未配置"），不悄悄花别的会话的额度。
    """
    from webapp import server
    wanted = job.get("token", "")
    with server._LOCK:
        if wanted in server._SESSIONS:
            return wanted
        usable = {t: s for t, s in server._SESSIONS.items() if s.get("llm")}
        if not usable:
            return wanted
        best = max(usable.items(),
                   key=lambda kv: kv[1].get("last_active") or kv[1]["created_at"])[0]
    logger.info("定时任务 %s 的原会话已失效，改用当前活跃会话写入结果", job.get("id"))
    with _LOCK:
        live = _JOBS.get(job.get("id"))
        if live is not None:
            live["token"] = best
            _save_jobs()
    return best


def _execute_run(job: dict, run_id: str) -> None:
    rec = None
    with _LOCK:
        rec = _find_run(run_id)
    symbols = list(job.get("symbols") or [])
    limit = max(1, int(job.get("max_stocks") or 10))
    run_symbols = symbols[:limit]
    interval = float(job.get("interval_sec", _default_interval()))
    token = _resolve_token(job)
    analyzer = _get_analyzer()
    stopped = None
    consec = 0
    try:
        for i, ticker in enumerate(run_symbols):
            if _STOP_EVENT.is_set():
                stopped = "进程停止，本轮中断"
                break
            try:
                task_id = analyzer(token, ticker)
                consec = 0
                with _LOCK:
                    if rec:
                        rec["symbols_done"] += 1
                        # 注入的假分析器可返回 None（测试用），真实入口回 task_id
                        if isinstance(task_id, str) and task_id:
                            rec["task_ids"][ticker] = task_id
                    _add_detail(rec, f"{ticker}: 分析完成"
                              + (f" (task {task_id})" if isinstance(task_id, str) else ""))
            except Exception as e:
                consec += 1
                with _LOCK:
                    if rec:
                        rec["symbols_failed"] += 1
                    _add_detail(rec, f"{ticker}: 失败 - {_scrub_msg(str(e))[:150]}")
                logger.warning("调度分析失败 job=%s ticker=%s: %s",
                               job.get("id"), ticker, _scrub_msg(str(e)))
                if consec >= MAX_CONSECUTIVE_FAILURES:
                    stopped = (f"连续 {consec} 只失败，疑似 LLM 额度/预算耗尽，"
                               "提前停止整轮")
                    break
            if interval > 0 and i < len(run_symbols) - 1:
                if _STOP_EVENT.wait(interval):
                    stopped = "进程停止，本轮中断"
                    break
    except Exception as e:   # 兜底：执行器自身炸了也不能漏掉收尾
        stopped = f"运行器异常：{_scrub_msg(str(e))[:150]}"
    finally:
        done = rec["symbols_done"] if rec else 0
        failed = rec["symbols_failed"] if rec else 0
        if stopped:
            status = "partial" if done else "failed"
            reason = stopped
        elif len(symbols) > limit:
            status = "partial"
            reason = (f"单次上限 {limit} 只（预算保护）：共 {len(symbols)} 只，"
                      f"本次仅跑前 {limit} 只，其余 {len(symbols) - limit} 只已截断")
        elif failed and done:
            status, reason = "partial", None
        elif failed:
            status, reason = "failed", "全部标的分析失败"
        elif not symbols:
            status, reason = "failed", "任务没有可跑的股票"
        else:
            status, reason = "done", None
        with _LOCK:
            if rec:
                rec["status"] = status
                rec["finished"] = _iso(datetime.now())
                rec["stopped_reason"] = reason
                _save_runs()
            live = _JOBS.get(job.get("id"))
            if live is not None:
                live["last_run"] = rec["started"] if rec else _iso(datetime.now())
                live["last_status"] = status
                _save_jobs()
            _RUNNING_JOBS.discard(job.get("id"))


# ---------- 调度循环（寄生线程） ----------
def _tick_once(now: Optional[datetime] = None) -> int:
    """扫一遍到期任务（供循环线程与测试调用），返回触发数。"""
    now = now or datetime.now()
    due: List[dict] = []
    with _LOCK:
        for job in list(_JOBS.values()):
            if not job.get("enabled") or not job.get("next_run"):
                continue
            try:
                due_dt = datetime.fromisoformat(job["next_run"])
            except ValueError:
                continue
            if due_dt <= now:
                job["next_run"] = _compute_next_run(job["time"], job.get("days"),
                                                    now + timedelta(seconds=1))
                due.append(dict(job))
        if due:
            _save_jobs()
    for job in due:
        _start_run(job)
    return len(due)


def _loop() -> None:
    logger.info("定时分析调度线程启动（tick=%ss）", _tick_seconds())
    while not _STOP_EVENT.wait(_tick_seconds()):
        try:
            _tick_once()
        except Exception as e:
            logger.warning("调度 tick 异常（不致命，继续跑）: %r", e)
    logger.info("定时分析调度线程已优雅退出")


def start_scheduler() -> threading.Thread:
    """恢复磁盘状态（next_run 重算）并启动调度线程。幂等，重复调用安全。
    在 main.py lifespan 启动段调用。"""
    global _loop_thread
    _load_state()
    _STOP_EVENT.clear()
    if _loop_thread is None or not _loop_thread.is_alive():
        _loop_thread = threading.Thread(target=_loop, name="sf-scheduler", daemon=True)
        _loop_thread.start()
    return _loop_thread


def stop_scheduler(timeout: float = 5.0) -> None:
    """优雅停止：Event 唤醒调度线程退出；进行中的单轮在标的间隙看到信号后收尾。
    在 main.py lifespan 关停段调用。"""
    _STOP_EVENT.set()
    t = _loop_thread
    if t is not None and t.is_alive():
        t.join(timeout)


# ---------- API 路由 ----------
class JobBody(BaseModel):
    """POST/PUT 请求体。类型刻意放宽，全部字段手动校验 → 422 保证中文 detail。"""
    name: Optional[str] = None
    kind: Optional[str] = None
    symbols: Optional[list] = None
    time: Optional[str] = None
    days: Optional[list] = None
    max_stocks: Optional[int] = None
    enabled: Optional[bool] = None
    interval_sec: Optional[float] = None   # 契约外的可选扩展：逐只间隔秒数


def _check_token(token: str) -> dict:
    from webapp import server
    return server._existing_session(token)


@router.get("/api/schedule/jobs")
def list_jobs(token: str):
    _check_token(token)
    with _LOCK:
        jobs = [_public_job(j) for j in _JOBS.values()]
    return {"jobs": jobs, "total": len(jobs)}


@router.post("/api/schedule/jobs")
def create_job(token: str, body: JobBody):
    _check_token(token)
    name = _v_name(body.name)
    kind = _v_kind(body.kind if body.kind is not None else "batch")
    symbols = _v_symbols(body.symbols, kind)
    time_str = _v_time(body.time)
    days = _v_days(body.days)
    max_stocks = _v_max_stocks(body.max_stocks)
    interval = _v_interval(body.interval_sec)
    enabled = True if body.enabled is None else bool(body.enabled)
    now = datetime.now()
    job = {
        "id": uuid.uuid4().hex[:12],
        "name": name, "kind": kind, "symbols": symbols,
        "time": time_str, "days": days,
        "cron": _build_cron(time_str, days),
        "enabled": enabled, "max_stocks": max_stocks, "interval_sec": interval,
        "last_run": None, "last_status": None,
        "next_run": _compute_next_run(time_str, days, now) if enabled else None,
        # 非契约内部字段
        "token": token, "created_at": _iso(now),
    }
    with _LOCK:
        _JOBS[job["id"]] = job
        _save_jobs()
    return {"ok": True, "job": _public_job(job)}


@router.put("/api/schedule/jobs/{job_id}")
def update_job(job_id: str, token: str, body: JobBody):
    _check_token(token)
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise HTTPException(404, "任务不存在")
        merged = dict(job)
        if body.name is not None:
            merged["name"] = _v_name(body.name)
        if body.kind is not None:
            merged["kind"] = _v_kind(body.kind)
        if body.symbols is not None:
            merged["symbols"] = _v_symbols(body.symbols, merged["kind"])
        if body.time is not None:
            merged["time"] = _v_time(body.time)
        if body.days is not None:
            merged["days"] = _v_days(body.days)
        if body.max_stocks is not None:
            merged["max_stocks"] = _v_max_stocks(body.max_stocks)
        if body.interval_sec is not None:
            merged["interval_sec"] = _v_interval(body.interval_sec)
        if body.enabled is not None:
            merged["enabled"] = bool(body.enabled)
        merged["cron"] = _build_cron(merged["time"], merged.get("days"))
        merged["next_run"] = (_compute_next_run(merged["time"], merged.get("days"),
                                                datetime.now())
                              if merged["enabled"] else None)
        _JOBS[job_id] = merged
        _save_jobs()
        return {"ok": True, "job": _public_job(merged)}


@router.delete("/api/schedule/jobs/{job_id}")
def delete_job(job_id: str, token: str):
    _check_token(token)
    with _LOCK:
        if _JOBS.pop(job_id, None) is None:
            raise HTTPException(404, "任务不存在")
        _save_jobs()
    return {"ok": True}


@router.post("/api/schedule/jobs/{job_id}/run-now")
def run_now(job_id: str, token: str):
    """立刻异步跑一轮（不阻塞请求）。上一轮未结束则落 skipped 记录。"""
    _check_token(token)
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise HTTPException(404, "任务不存在")
        return {"ok": True, "run_id": _start_run(dict(job))}


def _runs_payload(job_id: Optional[str], limit: int) -> dict:
    limit = max(1, min(int(limit or 50), _RUNS_KEEP))
    with _LOCK:
        items = [r for r in _RUNS if not job_id or r.get("job_id") == job_id]
        total = len(items)
        page = [_public_run(r) for r in reversed(items)][:limit]
    return {"runs": page, "total": total}


@router.get("/api/schedule/runs")
def list_runs(token: str, job_id: Optional[str] = None, limit: int = 50):
    _check_token(token)
    return _runs_payload(job_id, limit)


@router.get("/api/schedule/jobs/{job_id}/history")
def job_history(job_id: str, token: str, limit: int = 50):
    _check_token(token)
    with _LOCK:
        if job_id not in _JOBS and not any(r.get("job_id") == job_id for r in _RUNS):
            raise HTTPException(404, "任务不存在")
    return _runs_payload(job_id, limit)
