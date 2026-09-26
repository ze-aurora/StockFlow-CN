"""分析链路追踪接口：把一次分析的逐环节步骤名/耗时/原始返回摊开给前端任务中心。

数据来源与诚实口径（改动前必读）：
- 只从**已存在**的落盘报告 data/reports/{task_id}.json（webapp.server._save_report
  白名单产物）与内存 _TASKS 里取，绝不新造字段值。
- 缺的字段一律返回 null，并在 note 里说明为什么缺：
  * `prompt`：提示词原文当前不持久化（要存需改流水线并重启，未批）；
  * `tokens`：LLM 响应里的 usage 未被捕获（同上），所以 token 数不是 0 而是 null
    ——0 会被前端当成"这步没花钱"，null 才是"没记录"。
  * `duration_ms`：2026-09-26 之前落盘的旧报告没有 steps 时刻，也算不出来 → null。
- 原始返回（raw_output）就是报告正文/辩论发言原文，真实存在，逐字回传不截断。

接口契约（前端严格依赖；token 鉴权与 /api/report 同一套 _existing_session）：
  GET /api/tasks/{task_id}/trace?token=      → 见下方 TraceResponse
  GET /api/tasks/{token}/{task_id}/trace     → 等价别名
  TraceResponse = {
    task_id, ticker, trade_date, status,
    started_at, finished_at, total_duration_ms,
    steps:   [{key, name, at, duration_ms, tokens, prompt, raw_output}],
    debate:  {invest: [{side, round, duration_ms, tokens, prompt, raw_output}],
              risk:   [同结构]},
    decision: {...} | null,
    note: str
  }
  错误：token 无效/会话过期 404；task 不存在 404；未完成 409（与 /api/report 一致）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException

logger = __import__("logging").getLogger("stockflow")

router = APIRouter()

_MISSING_NOTE = ("prompt 与 tokens 当前未持久化（代码未捕获 LLM usage，也不落提示词原文），"
                 "一律返回 null；null 表示“没有记录”，不表示 0 或空。"
                 "旧报告（无 steps 时刻）的 duration_ms 同样为 null。")


def _check_token(token: str) -> None:
    from webapp import server
    server._existing_session(token)


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _ms(delta: Optional[float]) -> Optional[int]:
    return None if delta is None else int(round(delta * 1000))


def _step_duration_ms(steps: list, i: int, finished_at: Optional[datetime]) -> Optional[int]:
    """环节耗时 = 本环节时刻到下一环节时刻（末环节到 finished_at）。

    任一端缺时刻或时间为负（跨天/时钟异常）→ None，绝不猜。
    """
    cur = _parse_iso(steps[i].get("at_iso"))
    if cur is None:
        return None
    nxt = None
    if i + 1 < len(steps):
        nxt = _parse_iso(steps[i + 1].get("at_iso"))
    elif finished_at is not None:
        nxt = finished_at
    if nxt is None:
        return None
    delta = (nxt - cur).total_seconds()
    return _ms(delta) if delta >= 0 else None


def _load_trace_payload(task_id: str, token: str) -> dict:
    """内存 _TASKS 优先（进度最全），未命中回落磁盘报告。

    鉴权与 /api/report 完全同构：token 不符/文件坏/无此任务 → 404（不区分原因，
    免得用 404 与 403 的差异枚举他人 task_id）；内存里仍 running → 409。
    """
    from webapp import server
    task = server._TASKS.get(task_id)
    if task is not None:
        if task.get("token") != token:
            raise HTTPException(404, "任务不存在")
        if task.get("status") != "done":
            raise HTTPException(409, f"任务未完成: {task.get('status')}")
        return task
    stored = server._load_report(task_id)
    if (stored is None or stored.get("token") != token
            or stored.get("status") != "done"):
        raise HTTPException(404, "任务不存在")
    return stored


@router.get("/api/tasks/{task_id}/trace")
def task_trace(task_id: str, token: Optional[str] = None):
    if not token:
        raise HTTPException(422, "缺少 token 参数")
    _check_token(token)
    data = _load_trace_payload(task_id, token)

    steps = data.get("steps") or []
    reports = data.get("reports") or {}
    finished_at = _parse_iso(data.get("finished_at"))
    started_at = _parse_iso(data.get("created_at"))

    out_steps = []
    for i, st in enumerate(steps):
        key = st.get("key")
        out_steps.append({
            "key": key,
            "name": st.get("name"),
            "at": st.get("at"),
            "duration_ms": _step_duration_ms(steps, i, finished_at),
            "tokens": None,                 # 未捕获 usage（见 note），绝不填 0
            "prompt": None,                 # 提示词原文未持久化
            "raw_output": reports.get(key),  # final_decision_structured 无正文 → None
        })

    total_ms = None
    if started_at and finished_at:
        delta = (finished_at - started_at).total_seconds()
        total_ms = _ms(delta) if delta >= 0 else None

    debate = data.get("debate") or {}
    out_debate = {}
    for group in ("invest", "risk"):
        rows = []
        for item in debate.get(group) or []:
            rows.append({"side": item.get("side"), "round": item.get("round"),
                         "duration_ms": None, "tokens": None, "prompt": None,
                         "raw_output": item.get("text")})
        out_debate[group] = rows

    return {
        "task_id": task_id,
        "ticker": data.get("ticker"),
        "trade_date": data.get("trade_date"),
        "status": data.get("status"),
        "started_at": data.get("created_at"),
        "finished_at": data.get("finished_at"),
        "total_duration_ms": total_ms,
        "steps": out_steps,
        "debate": out_debate,
        "decision": data.get("decision"),
        "note": _MISSING_NOTE,
    }


@router.get("/api/tasks/{token}/{task_id}/trace")
def task_trace_alias(token: str, task_id: str):
    return task_trace(task_id, token=token)
