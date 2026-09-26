"""运维接口（/api/cache/stats、/api/cache/cleanup、/api/logs）离线测试。

红线（工单原话："cleanup 只准清 .cache/ 下快照缓存，严禁碰 data/ 与 Mongo；
测试里绝不整库 clear"）：
- 测试用 monkeypatch 把 diskcache 单例目录指到 tmp_path，全程不碰她真实的 .cache，
  也绝不调用 cache.clear()；
- 断言 cleanup 之后：白名单外的 key 仍在、tmp data/ 目录里的偏好与报告文件仍在；
- 日志接口只认 *.log 文件名，路径穿越与 .env 一律 422/404，内容回显前脱敏。
"""

import json
import os
import time
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp import ops
from webapp import server as server_mod

TOKEN = "tok-ops-test-0000000001"
OTHER = "tok-ops-other-000000002"


def _reset_cache():
    from stockflow.dataflows import cache as cache_mod
    if cache_mod._CACHE is not None:
        try:
            cache_mod._CACHE.close()
        except Exception:
            pass
    cache_mod._CACHE = None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """diskcache 目录与日志目录都指到 tmp；会话表塞两个 token。"""
    from stockflow.dataflows import cache as cache_mod
    monkeypatch.setattr(cache_mod, "DATA_CACHE_DIR", tmp_path / "snap")
    monkeypatch.setenv("SF_LOG_DIR", str(tmp_path / "logs"))
    _reset_cache()
    # tmp data/ 里放"绝不能被清理碰到"的用户资产（偏好 + 报告）
    data = tmp_path / "data"
    (data / "reports").mkdir(parents=True)
    (data / "prefs.json").write_text(json.dumps({"fees": {"min_commission": 9}}),
                                     encoding="utf-8")
    (data / "reports" / "abc123.json").write_text('{"status": "done"}', encoding="utf-8")
    (tmp_path / "logs").mkdir()
    server_mod._SESSIONS[TOKEN] = {"llm": None, "history": [],
                                   "created_at": datetime.now(),
                                   "last_active": datetime.now()}
    server_mod._SESSIONS[OTHER] = {"llm": None, "history": [],
                                   "created_at": datetime.now(),
                                   "last_active": datetime.now()}
    app = FastAPI()
    app.include_router(ops.router)
    yield TestClient(app), tmp_path
    _reset_cache()
    server_mod._SESSIONS.pop(TOKEN, None)
    server_mod._SESSIONS.pop(OTHER, None)


def _seed_cache():
    """四条快照：两条 TTL 极短、一条长期、一条白名单外（必须留下）。"""
    from stockflow.dataflows.cache import get_cache
    c = get_cache()
    c.set("web:snapshot:600519", {"price": 1.0}, expire=1)          # 很快过期
    c.set("market:600519:20260926:60", [[1, 2, 3]] * 50)            # 无过期（长期有效）
    c.set("screen:spot_snapshot", {"rows": [[4, 5]] * 200}, expire=10)
    c.set("custom:keepme", {"用户自己塞的": 1})                      # 白名单外
    return c


# ---------- 1. 体检 ----------

def test_cache_stats_counts_real_items(env):
    client, _ = env
    _seed_cache()
    body = client.get("/api/cache/stats", params={"token": TOKEN}).json()
    assert body["items"] == 4
    assert body["directory"].endswith("snap")
    assert set(body["by_namespace"]) == {"web", "market", "screen", "custom"}
    for ns, bucket in body["by_namespace"].items():
        assert set(bucket) == {"items", "expired", "bytes", "cleanable"}
        assert bucket["cleanable"] is (ns != "custom")
    assert body["by_namespace"]["market"]["items"] == 1
    assert body["logical_bytes"] > 0 and body["db_file_bytes"] > 0
    assert body["expired_items"] == 0
    # 时间戳如实来自 store_time
    assert body["oldest_stored_at"] <= body["newest_stored_at"]
    assert "MongoDB" in body["note"]


def test_cache_stats_expired_count(env):
    client, _ = env
    _seed_cache()
    time.sleep(1.2)                       # 只让 expire=1 的那条真过期
    body = client.get("/api/cache/stats", params={"token": TOKEN}).json()
    assert body["expired_items"] == 1


def test_cache_stats_empty_cache_is_zero_not_crash(env):
    client, _ = env
    body = client.get("/api/cache/stats", params={"token": TOKEN}).json()
    assert body["items"] == 0 and body["by_namespace"] == {}
    assert body["oldest_stored_at"] is None


# ---------- 2. 清理：只清快照，绝不碰别的 ----------

def test_cleanup_days_zero_keeps_non_snapshot(env):
    client, tmp_path = env
    cache = _seed_cache()
    r = client.post("/api/cache/cleanup", params={"token": TOKEN}, json={"days": 0})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["days"] == 0
    assert body["scanned"] == 4 and body["matched"] == 3
    assert body["deleted"] == 3
    assert body["freed_bytes"] == body["would_free_bytes"] > 0
    assert body["remaining"] == 1
    # 白名单外的 key 还在；三条快照（含无过期时间的 market:）都被清掉
    assert cache.get("custom:keepme") == {"用户自己塞的": 1}
    assert cache.get("market:600519:20260926:60") is None
    assert cache.get("screen:spot_snapshot") is None
    assert cache.get("web:snapshot:600519") is None
    # data/ 下的用户资产结构上碰不到
    assert (tmp_path / "data" / "prefs.json").is_file()
    assert (tmp_path / "data" / "reports" / "abc123.json").is_file()


def test_cleanup_only_stale_items(env):
    client, _ = env
    from stockflow.dataflows.cache import get_cache
    c = get_cache()
    c.set("web:snapshot:600036", {"price": 2.0}, expire=3600)
    c.set("news:600036:20:latest", ["a"] * 30, expire=3600)
    body = client.post("/api/cache/cleanup", params={"token": TOKEN},
                       json={"days": 1}).json()
    assert body["matched"] == 0 and body["deleted"] == 0
    assert c.get("web:snapshot:600036") is not None
    assert c.get("news:600036:20:latest") is not None


def test_cleanup_dry_run_deletes_nothing(env):
    client, _ = env
    cache = _seed_cache()
    body = client.post("/api/cache/cleanup", params={"token": TOKEN},
                       json={"days": 0, "dry_run": True}).json()
    assert body["matched"] == 3 and body["deleted"] == 0
    assert body["freed_bytes"] == 0 and body["would_free_bytes"] > 0
    assert cache.get("web:snapshot:600519") is not None
    assert client.get("/api/cache/stats", params={"token": TOKEN}).json()["items"] == 4


def test_cleanup_accepts_query_days_and_empty_body(env):
    client, _ = env
    cache = _seed_cache()
    assert client.post("/api/cache/cleanup", params={"token": TOKEN, "days": 2}
                       ).status_code == 200
    assert cache.get("custom:keepme") is not None
    body = client.post("/api/cache/cleanup", params={"token": TOKEN, "days": 0}).json()
    assert body["deleted"] == 3


@pytest.mark.parametrize("bad", [-1, "abc", None, True, {"x": 1}])
def test_cleanup_rejects_bad_days(env, bad):
    client, _ = env
    _seed_cache()
    r = client.post("/api/cache/cleanup", params={"token": TOKEN}, json={"days": bad})
    assert r.status_code == 422
    assert r.json()["detail"].startswith("days")


def test_cleanup_rejects_non_json_body(env):
    client, _ = env
    _seed_cache()
    r = client.post("/api/cache/cleanup", params={"token": TOKEN},
                    content="not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert client.get("/api/cache/stats", params={"token": TOKEN}).json()["items"] == 4


# ---------- 3. 日志列表与过滤 ----------

_LOG_BLOCK = "\n".join([
    "2026-09-26 04:00:01,001 - stockflow - INFO - 分析开始 600519",
    "2026-09-26 04:00:02,002 - stockflow - ERROR - 数据源不可用: ProxyError",
    "2026-09-26 04:00:03,003 - stockflow - WARNING - token=4d9e220803b24526a22431c36c1234abcd",
    "2026-09-26 04:00:04,004 - uvicorn.access - INFO - 127.0.0.1 - \"GET /api/dashboard HTTP/1.1\" 200",
    "2026-09-26 04:00:05,005 - stockflow - DEBUG - 快照命中 market:600519",
])
LOG_TEXT = "\n".join([_LOG_BLOCK] * 6)


def _write_logs(tmp_path):
    d = tmp_path / "logs"
    (d / "web_run.log").write_text(LOG_TEXT, encoding="utf-8", newline="")
    (d / "ab_run.log").write_text("第一行\n第二行 600036\n第三行", encoding="utf-8",
                                  newline="")
    (d / "notes.txt").write_text("不该出现在列表里", encoding="utf-8")
    (tmp_path / ".env").write_text("ZHIPU_API_KEY=leakmeplease", encoding="utf-8")
    now = time.time()
    os.utime(d / "web_run.log", (now - 60, now - 60))     # 显式定序，免 mtime 抖动
    os.utime(d / "ab_run.log", (now, now))
    return d


def test_logs_list_only_log_files(env):
    client, tmp_path = env
    _write_logs(tmp_path)
    body = client.get("/api/logs", params={"token": TOKEN}).json()
    assert [f["name"] for f in body["files"]] == ["ab_run.log", "web_run.log"]
    assert body["files"][1]["bytes"] == len(LOG_TEXT.encode("utf-8"))
    assert body["files"][0]["modified_at"] > body["files"][1]["modified_at"]
    assert body["truncated"] is False
    assert ".env" in body["note"]


def test_log_detail_keyword_and_level(env):
    client, tmp_path = env
    _write_logs(tmp_path)
    body = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                       "level": "error"}).json()
    assert body["returned_lines"] == 6 and body["scanned_lines"] == 30
    assert all("ERROR" in ln for ln in body["content"].splitlines())
    both = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                       "level": "info",
                                                       "keyword": "dashboard"}).json()
    assert both["matched_lines"] == 6
    none = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                       "keyword": "不存在"}).json()
    assert none["matched_lines"] == 0 and none["content"] == ""
    bad = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                      "level": "all"})
    assert bad.status_code == 422


def test_log_detail_tail_and_head_truncation(env):
    client, tmp_path = env
    _write_logs(tmp_path)
    body = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                       "tail": 3}).json()
    assert body["returned_lines"] == 3 and body["truncated_head"] is False
    assert body["matched_lines"] == 30
    assert "快照命中" in body["content"]
    small = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                        "max_bytes": 200,
                                                        "tail": 100}).json()
    assert small["truncated_head"] is True
    assert 0 < small["returned_lines"] < 30 and small["matched_lines"] < 30


def test_log_detail_rejects_bad_names(env):
    client, tmp_path = env
    _write_logs(tmp_path)
    for bad in (".env", "notes.txt", "web%20run.log", "..env"):
        r = client.get(f"/api/logs/{bad}", params={"token": TOKEN})
        assert r.status_code == 422, bad
    # 带路径分隔的写法：要么被路由挡掉 404，要么被文件名白名单挡掉 422，
    # 唯一不许出现的是 200（把 .env 或别的目录读出来）。
    for sneaky in ("..%2F.env", "sub%2Fweb_run.log", "..%5C.env"):
        r = client.get(f"/api/logs/{sneaky}", params={"token": TOKEN})
        assert r.status_code in (404, 422), (sneaky, r.status_code)
    assert client.get("/api/logs/nope.log", params={"token": TOKEN}).status_code == 404


def test_log_content_scrubbed(env, monkeypatch):
    client, tmp_path = env
    _write_logs(tmp_path)
    monkeypatch.setenv("ZHIPU_API_KEY", "4d9e220803b24526a22431c36c1234abcd")
    body = client.get("/api/logs/web_run.log", params={"token": TOKEN,
                                                       "keyword": "token="}).json()
    assert "4d9e220803b24526a22431c36c1234abcd" not in body["content"]
    assert "***" in body["content"]


def test_ops_auth_matrix(env):
    client, _ = env
    assert client.get("/api/cache/stats").status_code == 422
    assert client.get("/api/cache/stats", params={"token": "bogus"}).status_code == 404
    assert client.get("/api/logs", params={"token": OTHER}).status_code == 200
    a = client.get("/api/cache/stats/" + TOKEN).json()
    b = client.get("/api/cache/stats", params={"token": TOKEN}).json()
    assert a == b
    assert client.post("/api/cache/cleanup/" + TOKEN, json={"days": 0}).status_code == 200
    assert client.get("/api/logs/x.log/" + TOKEN).status_code in (404, 422)
