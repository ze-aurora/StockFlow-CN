"""定时/批量分析调度器测试：全 mock（注入假分析函数），无网络、无真实 mongo、无真实 LLM。

风格沿用 test_quotes_api.py / test_accuracy_api.py：TestClient + monkeypatch。
鉴权走真实链路：往 server._SESSIONS 塞一个假会话 token，scheduler 的 _check_token
（=server._existing_session）原样校验。
"""

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp import scheduler
from webapp import server as server_mod

TOKEN = "tok-sched-test-0001"

JOB_KEYS = {"id", "name", "kind", "symbols", "time", "days", "cron", "enabled",
            "max_stocks", "last_run", "last_status", "next_run"}
RUN_KEYS = {"run_id", "job_id", "job_name", "started", "finished", "status",
            "symbols_total", "symbols_done", "symbols_failed",
            "stopped_reason", "details", "task_ids"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "_DATA_DIR", tmp_path)
    scheduler._JOBS.clear()
    scheduler._RUNS.clear()
    scheduler._RUNNING_JOBS.clear()
    calls = []

    def fake_analyzer(token, ticker):
        calls.append((token, ticker))

    monkeypatch.setattr(scheduler, "_analyzer", fake_analyzer)
    server_mod._SESSIONS[TOKEN] = {
        "llm": None, "history": [],
        "created_at": datetime.now(), "last_active": datetime.now(),
    }
    app = FastAPI()
    app.include_router(scheduler.router)
    client = TestClient(app)
    yield client, calls
    scheduler.stop_scheduler(timeout=1)
    scheduler._STOP_EVENT.clear()


def mk_job(client, **over):
    body = {"name": "晚间盘后批量", "kind": "batch",
            "symbols": ["600036", "000001", "600519"], "time": "15:30",
            "days": None, "max_stocks": None, "enabled": True,
            "interval_sec": 0}
    body.update(over)
    r = client.post("/api/schedule/jobs", params={"token": TOKEN}, json=body)
    assert r.status_code == 200, r.text
    return r.json()["job"]


def wait_finished(client, run_id, timeout=8.0):
    deadline = datetime.now() + timedelta(seconds=timeout)
    while datetime.now() < deadline:
        runs = client.get("/api/schedule/runs",
                          params={"token": TOKEN}).json()["runs"]
        rec = next(r for r in runs if r["run_id"] == run_id)
        if rec["status"] != "running":
            return rec
        import time as _t
        _t.sleep(0.05)
    raise AssertionError(f"run {run_id} 未在 {timeout}s 内结束")


# ---------- 1. 新建 + 列表契约 ----------

def test_create_and_list_jobs_contract(env):
    client, _ = env
    job = mk_job(client)
    assert set(job.keys()) == JOB_KEYS
    assert job["cron"] == "30 15 * * *"
    assert job["max_stocks"] == 10          # 预算保护默认上限
    assert job["last_run"] is None and job["last_status"] is None
    assert job["next_run"] is not None and job["next_run"] > datetime.now().isoformat()
    data = client.get("/api/schedule/jobs", params={"token": TOKEN}).json()
    assert data["total"] == 1
    assert data["jobs"][0]["id"] == job["id"]
    assert set(data["jobs"][0].keys()) == JOB_KEYS


# ---------- 2. 参数校验失败 → 422 中文 detail ----------

@pytest.mark.parametrize("bad,frag", [
    ({"time": "25:70"}, "time"),
    ({"kind": "weekly"}, "kind"),
    ({"kind": "single", "symbols": ["600036", "000001"]}, "single"),
    ({"symbols": ["60036"]}, "60036"),
    ({"max_stocks": 999}, "max_stocks"),
    ({"days": [9]}, "days"),
    ({"name": "  "}, "name"),
])
def test_invalid_params_422_chinese(env, bad, frag):
    client, _ = env
    r = client.post("/api/schedule/jobs", params={"token": TOKEN},
                    json={**{"name": "x", "kind": "batch",
                             "symbols": ["600036"], "time": "09:30"}, **bad})
    assert r.status_code == 422
    assert frag in r.json()["detail"]
    assert any("\u4e00" <= c <= "\u9fff" for c in r.json()["detail"])


def test_bad_token_404(env):
    client, _ = env
    r = client.get("/api/schedule/jobs", params={"token": "ghost-token"})
    assert r.status_code == 404


# ---------- 3. run-now 触发：逐只调用注入的分析函数 ----------

def test_run_now_calls_analyzer_per_symbol(env):
    client, calls = env
    job = mk_job(client)
    r = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                    params={"token": TOKEN})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and isinstance(body["run_id"], str)
    rec = wait_finished(client, body["run_id"])
    assert rec["status"] == "done"
    assert [t for _, t in calls] == job["symbols"]
    assert rec["symbols_done"] == 3 and rec["symbols_failed"] == 0
    assert rec["finished"] is not None and rec["stopped_reason"] is None
    # 回写任务状态 + history 路由契约
    jobs = client.get("/api/schedule/jobs", params={"token": TOKEN}).json()["jobs"]
    assert jobs[0]["last_status"] == "done" and jobs[0]["last_run"] is not None
    hist = client.get(f"/api/schedule/jobs/{job['id']}/history",
                      params={"token": TOKEN}).json()
    assert hist["total"] == 1 and set(hist["runs"][0].keys()) == RUN_KEYS


# ---------- 4. 单只失败不炸整轮 ----------

def test_single_failure_does_not_abort_round(env, monkeypatch):
    client, _ = env
    def flaky(token, ticker):
        if ticker == "000001":
            raise RuntimeError("数据源超时")
    monkeypatch.setattr(scheduler, "_analyzer", flaky)
    job = mk_job(client)
    body = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                       params={"token": TOKEN}).json()
    rec = wait_finished(client, body["run_id"])
    assert rec["status"] == "partial"
    assert rec["symbols_done"] == 2 and rec["symbols_failed"] == 1
    assert any("000001" in d and "失败" in d for d in rec["details"])
    assert any("数据源超时" in d for d in rec["details"])


# ---------- 5. 预算上限截断 ----------

def test_max_stocks_budget_truncation(env):
    client, calls = env
    job = mk_job(client, symbols=[f"6000{i:02d}" for i in range(5)],
                 max_stocks=2)
    body = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                       params={"token": TOKEN}).json()
    rec = wait_finished(client, body["run_id"])
    assert len(calls) == 2                          # 只跑 2 只，预算保护生效
    assert rec["symbols_total"] == 5 and rec["symbols_done"] == 2
    assert rec["status"] == "partial"
    assert "上限" in rec["stopped_reason"] and "截断" in rec["stopped_reason"]


# ---------- 6. 连续失败 → 判定额度耗尽提前停止 ----------

def test_consecutive_failure_budget_stop(env, monkeypatch):
    client, calls = env
    def broke(token, ticker):
        calls.append((token, ticker))
        raise RuntimeError("余额不足")
    monkeypatch.setattr(scheduler, "_analyzer", broke)
    job = mk_job(client, symbols=[f"6000{i:02d}" for i in range(5)])
    body = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                       params={"token": TOKEN}).json()
    rec = wait_finished(client, body["run_id"])
    assert len(calls) == scheduler.MAX_CONSECUTIVE_FAILURES   # 连续 3 只失败即止损
    assert rec["status"] == "failed"
    assert "额度" in rec["stopped_reason"] or "预算" in rec["stopped_reason"]


# ---------- 7. 重启恢复：任务/runs 从磁盘还原，next_run 重算，遗留 running 标中断 ----------

def test_restart_recovery(env):
    client, _ = env
    job = mk_job(client)
    body = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                       params={"token": TOKEN}).json()
    wait_finished(client, body["run_id"])
    # 模拟遗留孤儿 running 记录
    with scheduler._LOCK:
        scheduler._RUNS.append(scheduler._new_run(job, datetime.now(), "running"))
        scheduler._save_runs()
    stale = scheduler._JOBS[job["id"]]["next_run"]
    # 模拟进程重启：内存全清，从磁盘加载
    scheduler._JOBS.clear()
    scheduler._RUNS.clear()
    scheduler.reload()
    restored = scheduler._JOBS[job["id"]]
    assert restored["symbols"] == job["symbols"] and restored["name"] == job["name"]
    assert restored["next_run"] is not None and restored["next_run"] > stale \
        or datetime.fromisoformat(restored["next_run"]) > datetime.now()  # 重算且不早于当前
    runs = client.get("/api/schedule/runs", params={"token": TOKEN}).json()["runs"]
    orphan = next(r for r in runs if r["status"] != "done" and r["symbols_total"] == 3)
    assert orphan["status"] == "failed" and "进程重启" in orphan["stopped_reason"]


# ---------- 8. 到点叠轮跳过（skipped），不并发跑两轮 ----------

def test_overlap_skipped_not_double_run(env, monkeypatch):
    client, calls = env
    import threading as th
    gate = th.Event()
    def slow(token, ticker):
        calls.append((token, ticker))
        assert gate.wait(timeout=8), "测试未放行"
    monkeypatch.setattr(scheduler, "_analyzer", slow)
    job = mk_job(client)
    rid1 = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                       params={"token": TOKEN}).json()["run_id"]
    deadline = datetime.now() + timedelta(seconds=5)
    while not calls and datetime.now() < deadline:
        import time as _t; _t.sleep(0.02)
    assert calls, "第一轮未被触发"
    try:
        r2 = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                         params={"token": TOKEN})
        assert r2.status_code == 200 and r2.json()["ok"] is True
        rec2 = wait_finished(client, r2.json()["run_id"], timeout=2)
        assert rec2["status"] == "failed"
        assert rec2["stopped_reason"].startswith("skipped")
        jobs = client.get("/api/schedule/jobs", params={"token": TOKEN}).json()["jobs"]
        assert jobs[0]["last_status"] == "skipped"
        assert len(calls) == 1                    # 未叠第二轮：只调了 1 只一次
    finally:
        gate.set()
    wait_finished(client, rid1)


# ---------- 9. 到点触发（_tick_once）与 next_run 前移 ----------

def test_tick_triggers_due_job(env):
    client, calls = env
    job = mk_job(client, time="03:00", days=[0, 2, 4])
    past = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    scheduler._JOBS[job["id"]]["next_run"] = past
    n = scheduler._tick_once()
    assert n == 1
    runs = client.get("/api/schedule/runs", params={"token": TOKEN}).json()["runs"]
    rec = next(r for r in runs if r["job_id"] == job["id"])
    wait_finished(client, rec["run_id"])
    assert [t for _, t in calls] == job["symbols"]
    nj = scheduler._JOBS[job["id"]]["next_run"]
    assert nj > past and datetime.fromisoformat(nj) > datetime.now()


# ---------- 10. PUT/DELETE 与 runs 过滤/limit ----------

def test_put_delete_and_runs_filters(env):
    client, _ = env
    job = mk_job(client)
    rid = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                      params={"token": TOKEN}).json()["run_id"]
    wait_finished(client, rid)
    r2 = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                     params={"token": TOKEN}).json()["run_id"]
    wait_finished(client, r2)
    runs_all = client.get("/api/schedule/runs", params={"token": TOKEN}).json()
    assert runs_all["total"] == 2
    limited = client.get("/api/schedule/runs",
                         params={"token": TOKEN, "limit": 1}).json()
    assert limited["total"] == 2 and len(limited["runs"]) == 1
    other = client.get("/api/schedule/runs",
                       params={"token": TOKEN, "job_id": "nope"}).json()
    assert other["total"] == 0 and other["runs"] == []
    upd = client.put(f"/api/schedule/jobs/{job['id']}", params={"token": TOKEN},
                     json={"name": "改名了", "time": "08:00", "days": [1, 2, 3]})
    assert upd.status_code == 200
    assert upd.json()["job"]["name"] == "改名了"
    assert upd.json()["job"]["cron"] == "0 8 * * 1,2,3"
    assert set(upd.json()["job"].keys()) == JOB_KEYS
    assert client.put("/api/schedule/jobs/ghost", params={"token": TOKEN},
                      json={"name": "x"}).status_code == 404
    assert client.delete(f"/api/schedule/jobs/{job['id']}",
                         params={"token": TOKEN}).json() == {"ok": True}
    assert client.get("/api/schedule/jobs",
                      params={"token": TOKEN}).json()["total"] == 0
    assert client.delete(f"/api/schedule/jobs/{job['id']}",
                         params={"token": TOKEN}).status_code == 404


# ---------- 11. 路由路径与契约一致（全部带 /api 前缀） ----------

def test_route_paths_match_contract():
    paths = {r.path for r in scheduler.router.routes}
    assert paths == {
        "/api/schedule/jobs",
        "/api/schedule/jobs/{job_id}",
        "/api/schedule/jobs/{job_id}/run-now",
        "/api/schedule/jobs/{job_id}/history",
        "/api/schedule/runs",
    }


# ---------- 12. 会话过期后运行时改写入活跃会话（否则会写进已死会话） ----------

def _sess(llm=None):
    return {"llm": llm, "history": [],
            "created_at": datetime.now(), "last_active": datetime.now()}


def test_dead_session_self_heals_to_live_one(env, monkeypatch):
    client, calls = env
    job = mk_job(client)                      # 建任务时存的是 TOKEN
    live = "tok-live-after-restart"
    monkeypatch.setattr(server_mod, "_SESSIONS",
                        {live: _sess(llm={"api_key": "k"})})   # TOKEN 已随重启消失
    rid = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                      params={"token": live}).json()["run_id"]
    import time as _t
    deadline = datetime.now() + timedelta(seconds=8)
    run = None
    while datetime.now() < deadline:
        runs = client.get("/api/schedule/runs", params={"token": live}).json()["runs"]
        run = next(r for r in runs if r["run_id"] == rid)
        if run["status"] != "running":
            break
        _t.sleep(0.05)
    assert run and run["status"] == "done", run
    assert {t for t, _ in calls} == {live}, calls
    # job 的 token 自愈（内部字段，不进契约视图），下轮不再漂回死会话
    assert scheduler._JOBS[job["id"]]["token"] == live
    assert "token" not in client.get("/api/schedule/jobs",
                                     params={"token": live}).json()["jobs"][0]


def test_alive_session_without_key_is_not_stolen(env, monkeypatch):
    client, calls = env
    job = mk_job(client)
    other = "tok-other"
    monkeypatch.setattr(server_mod, "_SESSIONS", {
        TOKEN: _sess(),                       # 会话还在，只是没配 key
        other: _sess(llm={"api_key": "k"}),
    })
    rid = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                      params={"token": TOKEN}).json()["run_id"]
    wait_finished(client, rid)
    assert {t for t, _ in calls} == {TOKEN}, calls


# ---------- 13. 运行记录带 task_id（定时结果要能点开回看报告） ----------

def test_run_records_task_ids_for_revisit(env, monkeypatch):
    client, _ = env
    job = mk_job(client)
    monkeypatch.setattr(scheduler, "_analyzer",
                        lambda token, ticker: f"task-{ticker}")
    rid = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                      params={"token": TOKEN}).json()["run_id"]
    run = wait_finished(client, rid)
    assert run["status"] == "done"
    assert run["task_ids"] == {"600036": "task-600036", "000001": "task-000001",
                               "600519": "task-600519"}
    assert all("task task-" in d for d in run["details"])


def test_injected_analyzer_without_task_id_is_tolerated(env):
    client, _ = env                      # fixture 的假分析器返回 None
    job = mk_job(client)
    rid = client.post(f"/api/schedule/jobs/{job['id']}/run-now",
                      params={"token": TOKEN}).json()["run_id"]
    run = wait_finished(client, rid)
    assert run["task_ids"] == {} and run["status"] == "done"
