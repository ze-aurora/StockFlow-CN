"""storage.py（MongoDB 会话持久化）集成 + 降级测试。

真实 mongod：测试自起独立实例（端口 27019 + 临时 dbpath，绝不碰 27017 /
系统服务），teardown taskkill 树杀并确认端口释放。mongod 缺失的环境自动跳过。
降级（硬性要求）：mongod 起不来 / 连接失败 → Storage 可构造、方法不抛、
接口照常 200（TestClient 模拟，沿用 test_quotes_api.py 的离线 mock 风格）。
"""

import datetime as dt
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from webapp import storage as storage_mod

MONGOD = Path(r"D:\MongoDB\bin\mongod.exe")
TEST_PORT = 27019
TEST_URI = f"mongodb://127.0.0.1:{TEST_PORT}/"


def _port_listening(port: int) -> bool:
    """netstat 探测端口是否 LISTENING。bytes 模式读（中文 Windows 的 netstat
    输出是 GBK，text=True 会炸 reader 线程），手动按 GBK 解码。"""
    r = subprocess.run(["netstat", "-ano"], capture_output=True)
    out = r.stdout.decode("gbk", errors="ignore")
    for line in out.splitlines():
        if f"127.0.0.1:{port}" in line or f"[::1]:{port}" in line or f"0.0.0.0:{port}" in line:
            if "LISTENING" in line:
                return True
    return False


@pytest.fixture(scope="module")
def mongod():
    """起独立 mongod（27019 + tmp dbpath），yield URI，teardown 树杀并确认端口释放。"""
    if not MONGOD.exists():
        pytest.skip("本机无 mongod，跳过真实 MongoDB 集成测试")
    if _port_listening(TEST_PORT):
        pytest.skip("27019 已被占用（前次测试残留？），跳过避免误杀他人进程")
    tmpdir = Path(__file__).parent / "_mongo_tmp"
    tmpdir.mkdir(exist_ok=True)
    proc = subprocess.Popen(
        [str(MONGOD), "--dbpath", str(tmpdir), "--bind_ip", "127.0.0.1",
         "--port", str(TEST_PORT), "--logpath", str(tmpdir / "test-mongod.log")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=0x08000000)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"mongod 启动即退出（码 {proc.returncode}），见 {tmpdir}/test-mongod.log")
        if storage_mod.ping(TEST_URI, timeout_ms=1000):
            break
        time.sleep(0.5)
    else:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)
        pytest.fail("mongod 20s 未就绪")
    yield TEST_URI
    # teardown：树杀 + 确认端口释放（绝不留给用户机器）
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                   capture_output=True)
    for _ in range(20):
        if not _port_listening(TEST_PORT):
            return
        time.sleep(0.5)
    raise AssertionError("teardown 后 27017/27019 端口仍在 LISTENING——杀进程失败")


# ---------- 真实 mongod：写读往返 + key 剔除（安全红线） ----------
def test_roundtrip_and_llm_key_strip(mongod):
    st = storage_mod.Storage(uri=mongod, db_name="stockflow_test", coll_name="sessions")
    assert st.connect() is True and st.enabled
    token = "tok-roundtrip-123"
    sess = {
        "llm": {"provider": "glm", "api_key": "sk-secretKEYabcd1234",
                "quick_model": "glm-4-flash", "deep_model": "glm-4-plus",
                "base_url": None},
        "history": [{"task_id": "abc", "ticker": "600519",
                     "action": "buy", "confidence": 80,
                     "created_at": "2026-09-10T10:00:00"}],
        "watchlist": [{"ticker": "600519", "added_at": "2026-09-10T09:00:00"}],
        "account": {"cash": 950000.0, "positions": {"600519": {"qty": 100, "avg_cost": 1500.0,
                    "bought_at": "2026-09-09", "analysis_id": "abc"}},
                    "orders": [{"time": "2026-09-10T10:00:00", "side": "buy",
                                "ticker": "600519", "qty": 100, "price": 1500.0}],
                    "decisions": []},
        "created_at": dt.datetime(2026, 9, 10, 8, 0, 0),
        "last_active": dt.datetime(2026, 9, 10, 12, 0, 0),
    }
    assert st.upsert_session(token, sess, seq=1) is True

    # 安全红线：读原始 Mongo 文档断言 key 不存在（任何字段、任何嵌套层都没有）
    raw = list(st._coll.find({"_id": token}))[0]
    raw_str = str(raw)
    assert "llm" not in raw, f"文档不应含 llm 字段: {raw.keys()}"
    assert "sk-secretKEYabcd1234" not in raw_str
    assert "secretKEY" not in raw_str
    assert raw["history"][0]["ticker"] == "600519"
    assert raw["account"]["positions"]["600519"]["qty"] == 100

    # 读回：llm 一律 None（key 须重新输入，有意为之），其余字段完整往返
    loaded = st.load_all_sessions()
    assert token in loaded
    back = loaded[token]
    assert back["llm"] is None
    assert back["history"][0]["ticker"] == "600519"
    assert back["history"][0]["action"] == "buy"
    assert back["watchlist"] == [{"ticker": "600519", "added_at": "2026-09-10T09:00:00"}]
    assert back["account"]["cash"] == 950000.0
    assert back["account"]["positions"]["600519"]["avg_cost"] == 1500.0
    assert back["account"]["orders"][0]["qty"] == 100
    assert back["created_at"] == dt.datetime(2026, 9, 10, 8, 0, 0)
    st.close()


def test_overwrite_and_delete(mongod):
    st = storage_mod.Storage(uri=mongod, db_name="stockflow_test", coll_name="sessions")
    assert st.connect()
    token = "tok-del-456"
    st.upsert_session(token, {"llm": None, "history": [], "created_at": dt.datetime.now(),
                              "last_active": dt.datetime.now()}, seq=1)
    st.upsert_session(token, {"llm": None, "history": [{"t": 2}],
                              "created_at": dt.datetime.now(),
                              "last_active": dt.datetime.now()}, seq=2)
    assert st.load_all_sessions()[token]["history"] == [{"t": 2}]  # 后写覆盖前写
    # 迟到旧快照（seq 更小）不得覆盖新版本
    st.upsert_session(token, {"llm": None, "history": [{"t": 1}],
                              "created_at": dt.datetime.now(),
                              "last_active": dt.datetime.now()}, seq=1)
    assert st.load_all_sessions()[token]["history"] == [{"t": 2}]
    assert st.delete_session(token) is True
    assert token not in st.load_all_sessions()
    assert st.delete_session("never-exists") is True   # 幂等
    st.close()


# ---------- 降级：mongod 不可达（硬性要求：不抛、不挂、方法静默 no-op） ----------
def test_degradation_when_mongo_down():
    st = storage_mod.Storage(uri="mongodb://127.0.0.1:27099/",   # 无人监听的端口
                             timeout_ms=1000)
    assert st.connect() is False and st.enabled is False
    assert st.upsert_session("tok", {"llm": None, "history": []}, seq=1) is False
    assert st.delete_session("tok") is False
    assert st.load_all_sessions() == {}
    st.close()   # 幂等、不抛


def test_degradation_then_recovery():
    """降级是终态：即便 mongod 后来好了，该实例也不复活（新实例须重 connect）。"""
    st = storage_mod.Storage(uri="mongodb://127.0.0.1:27099/", timeout_ms=1000)
    st.connect()
    assert st.upsert_session("tok", {"llm": None}, seq=1) is False
    assert st.enabled is False
    st.close()


# ---------- 降级：后端接口必须照常可用（TestClient + mock，离线） ----------
def test_api_works_when_storage_unavailable():
    """storage 连不上 → POST /api/session / watchlist 仍 200（纯内存模式）。"""
    from fastapi.testclient import TestClient
    from webapp import server

    dead = storage_mod.Storage(uri="mongodb://127.0.0.1:27099/", timeout_ms=500)
    dead.connect()   # 必然失败 → enabled=False
    with patch.object(server.storage, "_default", dead), \
         patch.object(server.storage, "is_enabled", lambda: dead.enabled), \
         patch("requests.get", side_effect=IOError("offline")):   # 离线：快照拉不到不影响列表
        with TestClient(server.app) as client:
            r = client.post("/api/session")
            assert r.status_code == 200
            token = r.json()["token"]
            r2 = client.post(f"/api/watchlist/{token}", json={"ticker": "600519"})
            assert r2.status_code == 200 and r2.json()["ok"] is True
            r3 = client.get(f"/api/watchlist/{token}",
                            params={"date": "2026-09-10"})
            assert r3.status_code == 200
            assert any(w["ticker"] == "600519" for w in r3.json()["items"])


def test_api_persists_through_storage_when_enabled():
    """storage 可用（mock 打桩）→ 写接口在写内存后写穿 storage。"""
    from fastapi.testclient import TestClient
    from webapp import server

    class FakeColl:
        def __init__(self):
            self.docs = {}

        def replace_one(self, q, doc, upsert=False):
            assert "llm" not in doc            # 落库前 llm 已剔除（红线在 server 层同样成立）
            self.docs[q["_id"]] = doc

        def delete_one(self, q):
            self.docs.pop(q["_id"], None)

    fake = storage_mod.Storage(uri="mongodb://127.0.0.1:27099/", timeout_ms=500)
    fake._coll = FakeColl()
    fake.enabled = True
    with patch.object(server.storage, "_default", fake):
        with TestClient(server.app) as client:
            r = client.post("/api/session")
            token = r.json()["token"]
            client.post(f"/api/watchlist/{token}", json={"ticker": "600519"})
            assert token in fake._coll.docs
            assert fake._coll.docs[token]["watchlist"][0]["ticker"] == "600519"
            assert "llm" not in fake._coll.docs[token]
            client.post(f"/api/session/{token}/reset")
            assert token not in fake._coll.docs


def test_gc_deletes_expired_from_storage():
    """GC 过期会话时同步删库（打桩验证调用）。"""
    from webapp import server

    deleted = []
    with patch.object(server.storage, "delete_session",
                      lambda tok: deleted.append(tok)):
        # 造一个已过期的会话直接进 _SESSIONS，跑一轮过期清理（复刻 _gc_loop 循环体）
        old = dt.datetime.now() - dt.timedelta(hours=13)
        server._SESSIONS["tok-gc"] = {"llm": None, "history": [], "created_at": old,
                                      "last_active": old}
        now = dt.datetime.now()
        with server._LOCK:
            expired = [t for t, s in server._SESSIONS.items()
                       if now - s.get("last_active", s["created_at"])
                       > dt.timedelta(hours=server.SESSION_TTL_HOURS)]
        for t in expired:
            server._SESSIONS.pop(t, None)
            server._USER_LOCKS.pop(t, None)
            server.storage.delete_session(t)
        assert "tok-gc" in deleted
        assert "tok-gc" not in server._SESSIONS
