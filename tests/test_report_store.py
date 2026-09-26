"""报告落盘 + /api/report 磁盘回落离线测试（webapp/server.py 报告仓库）。

风格沿用 test_report_export.py / test_scheduler.py：TestClient + 直塞
_SESSIONS/_TASKS，落盘目录经 SF_REPORT_DIR 指到 tmp_path（绝不写真实
data/reports/）。全程无网络、无 LLM、无真实 mongo（_persist 打桩）。

覆盖：
- 真实完成链路：假 TradingGraph 跑 _run_analysis → 磁盘文件生成、字段齐全，
  清内存后 GET JSON 与内存路径逐字段一致（回落透明）
- 无密钥落盘：会话 llm.api_key 绝不出现在报告文件字节里（白名单构造）
- md 导出走磁盘回落：与内存渲染逐字节一致（同一渲染器）
- 鉴权/语义：外来 token 404、坏 JSON（torn file）404 不 500、
  盘上 status!=done 404、内存 running 仍 409
- 原子写：成功后目录零 .tmp 残留；陈旧 .tmp 由 prune 回收，无关文件不碰
- 保留上限：SF_REPORT_MAX / 显式 max_keep，finished_at 最旧先删
"""

import json
import os
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from webapp import server as server_mod

TOKEN = "tok-report-store-0001"
TASK_ID = "e2etesttask01"
FAKE_KEY = "sk-E2ETESTKEY0123456789abcdef"   # 假 key：只用于断言绝不落盘


def _mk_task(**over):
    """按 _run_analysis 完成态写点构造任务 dict（形状对齐 test_report_export）。"""
    task = {
        "token": TOKEN, "status": "done", "ticker": "600519",
        "trade_date": "2026-09-25",
        "created_at": "2026-09-26T10:00:00",
        "finished_at": "2026-09-26T10:03:00",
        "decision": {
            "ticker": "600519", "action": "买入", "target_price": 1680.5,
            "confidence": 0.78, "risk_score": 0.32,
            "reasoning": "趋势与基本面共振。",
            "agreement": 1.0, "suggested_position": "标准仓位（10%-20%）",
        },
        "reports": {
            "market_report": "## 技术面\nMA 呈多头排列。",
            "news_report": "近期无重大公告。",
            "fundamentals_report": "",
            "sentiment_report": "情绪得分 0.20。",
            "investment_plan": "最终裁决: 买入",
            "trader_investment_plan": "投资建议：分批建仓。",
            "final_trade_decision": "最终交易决策: 买入",
        },
        "debate": {
            "invest": [{"side": "Bull", "text": "品牌壁垒深厚。", "round": 1}],
            "risk": [{"side": "Safe", "text": "建议轻仓。", "round": 1}],
        },
    }
    task.update(over)
    return task


@pytest.fixture()
def rdir(tmp_path, monkeypatch):
    """报告目录 → tmp；内存表清空。测试结束 tmp 自动回收，不留真实 data/。"""
    d = tmp_path / "reports"
    monkeypatch.setenv("SF_REPORT_DIR", str(d))
    monkeypatch.delenv("SF_REPORT_MAX", raising=False)
    server_mod._SESSIONS.clear()
    server_mod._TASKS.clear()
    server_mod._SESSIONS[TOKEN] = {
        "llm": None, "history": [],
        "created_at": datetime.now(), "last_active": datetime.now(),
    }
    yield d
    server_mod._SESSIONS.clear()
    server_mod._TASKS.clear()


@pytest.fixture()
def client(rdir):
    with TestClient(server_mod.app) as c:
        yield c


# ---------- 1. 真实完成链路：_run_analysis → 落盘 → 清内存 → 回落一致 ----------

class _FakeGraph:
    """假 TradingGraph：propagate 返回与真实同构的 final_state/decision。

    顺带按真实流水线的做法回调 on_progress，验证环节时刻能一路落到盘上
    （/api/tasks/{id}/trace 的耗时全靠它）。
    """

    def __init__(self, config=None, save_results=False, llm_quick=None,
                 llm_deep=None):
        self.save_results = save_results
        self.config = config or {}

    def propagate(self, ticker, trade_date):
        final_state = {
            "risk_factors_report": "【风险维度体检】\n### 停牌｜状态：ok",
            "market_report": "技术面：多头排列。", "news_report": "无重大公告。",
            "fundamentals_report": "基本面稳健。", "sentiment_report": "情绪中性。",
            "investment_plan": "最终裁决: 买入", "trader_investment_plan": "分批建仓",
            "final_trade_decision": "最终交易决策: 买入",
            "investment_debate_state": {
                "history": "Bull Analyst: 看多理由。\nBear Analyst: 看空理由。"},
            "risk_debate_state": {
                "history": "Risky Analyst: 激进。\nSafe Analyst: 保守。"},
        }
        decision = {"action": "买入", "confidence": 0.7, "target_price": None,
                    "risk_score": 0.4, "agreement": 1.0, "reasoning": "r",
                    "suggested_position": "标准仓位"}
        on_progress = self.config.get("on_progress")
        if on_progress:
            # 真实 stream 按 key 排序回调，顺序对齐才能验证步骤名映射
            for k in sorted(final_state):
                if k in server_mod.STEP_NAMES:
                    on_progress(k)
        return final_state, decision


def _run_real_completion(client, monkeypatch, task_id=TASK_ID):
    """打桩 LLM 依赖后同步跑真实 _run_analysis 完成链路。"""
    import stockflow.graph.trading_graph as tg
    import stockflow.llm as llm_mod
    monkeypatch.setattr(tg, "TradingGraph", _FakeGraph)
    monkeypatch.setattr(llm_mod, "create_llm", lambda *a, **k: object())
    monkeypatch.setattr(server_mod, "_persist", lambda token, session: None)
    server_mod._SESSIONS[TOKEN]["llm"] = {
        "provider": "glm", "api_key": FAKE_KEY,
        "quick_model": None, "deep_model": None, "base_url": None}
    server_mod._TASKS[task_id] = {
        "token": TOKEN, "status": "running", "ticker": "600519",
        "created_at": datetime.now().isoformat(timespec="seconds")}
    server_mod._run_analysis(task_id, TOKEN, "600519", "2026-09-25")
    assert server_mod._TASKS[task_id]["status"] == "done"


def test_completion_writes_disk_file(client, monkeypatch, rdir):
    _run_real_completion(client, monkeypatch)
    path = rdir / f"{TASK_ID}.json"
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["task_id"] == TASK_ID and data["token"] == TOKEN
    assert data["ticker"] == "600519" and data["trade_date"] == "2026-09-25"
    assert data["status"] == "done"
    assert data["created_at"] and data["finished_at"]
    assert set(data["decision"]) and len(data["reports"]) == 8
    assert "risk_factors_report" in data["reports"]
    assert data["debate"]["invest"][0]["side"] == "Bull"


def test_disk_fallback_json_identical_to_memory(client, monkeypatch):
    _run_real_completion(client, monkeypatch)
    r_mem = client.get(f"/api/report/{TOKEN}/{TASK_ID}")
    assert r_mem.status_code == 200
    server_mod._TASKS.clear()   # 模拟 2h TTL 过期 / 进程重启
    r_disk = client.get(f"/api/report/{TOKEN}/{TASK_ID}")
    assert r_disk.status_code == 200
    assert r_disk.json() == r_mem.json()
    # 响应形状严格为旧契约四键（落盘多出的元数据不外泄）
    assert set(r_disk.json()) == {"ticker", "decision", "reports", "debate"}


def test_no_secrets_on_disk(client, monkeypatch, rdir):
    _run_real_completion(client, monkeypatch)
    raw = (rdir / f"{TASK_ID}.json").read_bytes()
    assert FAKE_KEY.encode() not in raw
    assert b"api_key" not in raw and b'"llm"' not in raw
    data = json.loads(raw)
    assert set(data) == {"task_id", "token", "ticker", "trade_date",
                         "created_at", "finished_at", "status", "decision",
                         "reports", "debate", "steps"}
    # steps 是白名单里唯一带时刻的字段：环节耗时靠它，形状必须锁死
    assert data["steps"], "进度回调未贯通：盘上 steps 为空 → trace 永远算不出耗时"
    assert all(set(s) == {"key", "name", "at", "at_iso"} for s in data["steps"])
    got = [(s["key"], s["name"]) for s in data["steps"]]
    assert {k for k, _ in got} == set(server_mod.STEP_NAMES) - {"final_decision_structured"}
    # 真实 stream 按 key 字典序回调，步骤名逐个对上 STEP_NAMES（漂移即失败）
    assert got == [(k, server_mod.STEP_NAMES[k]) for k in sorted(dict.fromkeys(k for k, _ in got))]


def test_md_export_from_disk_fallback_matches_memory(client, monkeypatch, rdir):
    _run_real_completion(client, monkeypatch)
    mem = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"})
    assert mem.status_code == 200
    server_mod._TASKS.clear()
    disk = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"})
    assert disk.status_code == 200
    assert disk.content == mem.content
    assert disk.headers["content-type"] == "text/markdown; charset=utf-8"
    assert disk.headers["content-disposition"] == \
        f'attachment; filename="600519-{TASK_ID}.md"'


# ---------- 2. 回落语义：404/409 与鉴权 ----------

def test_foreign_token_disk_404(client, rdir):
    server_mod._save_report(TASK_ID, _mk_task())
    r = client.get(f"/api/report/ghost-token/{TASK_ID}")
    assert r.status_code == 404
    assert r.json()["detail"] == "任务不存在"
    # md 导出同样吃 404
    assert client.get(f"/api/report/ghost-token/{TASK_ID}",
                      params={"format": "md"}).status_code == 404


def test_torn_file_404_not_500(client, rdir):
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / f"{TASK_ID}.json").write_text(
        '{"task_id": "' + TASK_ID + '", "ticker": "600519", "de', encoding="utf-8")
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}")
    assert r.status_code == 404
    assert r.json()["detail"] == "任务不存在"


def test_disk_non_done_status_404(client, rdir):
    server_mod._save_report(TASK_ID, _mk_task(status="failed"))
    assert client.get(f"/api/report/{TOKEN}/{TASK_ID}").status_code == 404


def test_memory_running_still_409(client, rdir):
    server_mod._save_report(TASK_ID, _mk_task())       # 盘上有 done 版
    server_mod._TASKS[TASK_ID] = _mk_task(status="running")
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}")
    assert r.status_code == 409
    assert r.json()["detail"] == "任务未完成: running"


def test_unknown_task_404_no_dir(client, rdir):
    # 目录根本不存在（从未落过盘）也不能 500
    r = client.get(f"/api/report/{TOKEN}/nope123456")
    assert r.status_code == 404


def test_path_traversal_task_id(rdir):
    assert server_mod._load_report("..\\..\\secrets") is None
    assert server_mod._load_report("a/b") is None
    assert server_mod._save_report("../../escape", _mk_task()) is None
    assert not os.path.exists(str(rdir.parent / "escape.json"))


# ---------- 3. 原子写 + prune ----------

def test_atomic_write_leaves_no_temp_junk(client, rdir):
    server_mod._save_report(TASK_ID, _mk_task())
    assert os.listdir(rdir) == [f"{TASK_ID}.json"]


def test_save_survives_unwritable_dir_without_raising(rdir, monkeypatch):
    # 把报告目录指到一个普通文件的子路径 → makedirs 必炸：只记日志返回 None
    rdir.mkdir(parents=True, exist_ok=True)
    blocker = rdir / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("SF_REPORT_DIR", str(blocker / "sub"))
    assert server_mod._save_report(TASK_ID, _mk_task()) is None


def _seed_reports(rdir, n, start_ts):
    for i in range(n):
        ts = start_ts.replace(hour=10, minute=i)   # finished_at 递增
        server_mod._save_report(f"task{i:04d}", _mk_task(finished_at=ts.isoformat()))


def test_prune_keeps_newest_by_finished_at(client, rdir, monkeypatch):
    base = datetime(2026, 9, 26)
    _seed_reports(rdir, 5, base)
    monkeypatch.setenv("SF_REPORT_MAX", "3")
    removed = server_mod._prune_reports()
    assert removed == 2
    left = sorted(os.listdir(rdir))
    assert left == ["task0002.json", "task0003.json", "task0004.json"]
    # 最旧两条确已被删，新的三条仍可回看
    assert client.get(f"/api/report/{TOKEN}/task0000").status_code == 404
    assert client.get(f"/api/report/{TOKEN}/task0004").status_code == 200


def test_prune_explicit_max_keep_overrides_env(client, rdir, monkeypatch):
    base = datetime(2026, 9, 26)
    _seed_reports(rdir, 4, base)
    monkeypatch.setenv("SF_REPORT_MAX", "100")
    assert server_mod._prune_reports(max_keep=1) == 3
    assert os.listdir(rdir) == ["task0003.json"]


def test_prune_garbage_collection_rules(client, rdir):
    base = datetime(2026, 9, 26)
    _seed_reports(rdir, 2, base)
    # 坏 JSON：视作最旧，超额时先删
    (rdir / "corrupt01.json").write_text("{oops", encoding="utf-8")
    # 无关文件：prune 绝不碰（不删 data/ 下任何东西）
    (rdir / "keep.txt").write_text("x", encoding="utf-8")
    # 陈旧 .tmp（原子写崩溃残留，mtime 拨到 4h 前）→ 回收
    old_tmp = rdir / "stale0001.json.1234.5678.tmp"
    old_tmp.write_text("half", encoding="utf-8")
    past = time.time() - 4 * 3600
    os.utime(old_tmp, (past, past))
    # 新鲜 .tmp（可能正在写）→ 保留
    fresh_tmp = rdir / "writing01.json.1234.99.tmp"
    fresh_tmp.write_text("...", encoding="utf-8")
    removed = server_mod._prune_reports(max_keep=1)
    assert (rdir / "keep.txt").is_file()
    assert (rdir / "writing01.json.1234.99.tmp").is_file()
    assert not old_tmp.exists()
    assert not (rdir / "corrupt01.json").exists()   # 坏文件排最旧先删
    assert (rdir / "task0001.json").is_file()       # 最新一条保住
    assert removed == 3                             # 删了 旧+坏+陈旧tmp 共 3 个


def test_prune_missing_dir_is_noop(rdir, monkeypatch):
    monkeypatch.setenv("SF_REPORT_DIR", str(rdir / "never-created"))
    assert server_mod._prune_reports() == 0


# ---------- 4. 保留上限 env 解析 ----------

def test_report_max_env_parsing(monkeypatch):
    monkeypatch.delenv("SF_REPORT_MAX", raising=False)
    assert server_mod._report_max_keep() == server_mod.REPORT_MAX_DEFAULT == 200
    monkeypatch.setenv("SF_REPORT_MAX", "5")
    assert server_mod._report_max_keep() == 5
    monkeypatch.setenv("SF_REPORT_MAX", "not-a-number")
    assert server_mod._report_max_keep() == 200
