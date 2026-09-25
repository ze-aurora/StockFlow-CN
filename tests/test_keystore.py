"""keystore.py（DPAPI key 配置库）+ /api/llm-profiles 四端点测试。

离线 + TestClient（沿用 test_quotes_api.py / test_storage.py 风格）；
key 全用假 key；KEY_FILE 打桩指向临时目录，绝不碰真实 data/llm_keys.json。
安全断言：所有响应全文不含 raw key 子串；落盘文件密文（grep 假 key 明文 0 命中）。
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from webapp import keystore   # noqa: E402

FAKE_KEY = "sk-TESTxxxxabcd1234"
FAKE_KEY2 = "sk-BACKUPkey9876zyxw"
IS_WINDOWS_DPAPI = sys.platform == "win32"   # DPAPI 仅 Windows


@pytest.fixture
def keyfile(tmp_path):
    """把 keystore.KEY_FILE 打桩到临时目录（隔离真实 data/llm_keys.json）。"""
    f = tmp_path / "llm_keys.json"
    with patch.object(keystore, "KEY_FILE", f):
        yield f


@pytest.fixture
def clean_session(tmp_path):
    """TestClient + 每测试独立的临时 key 文件 + 清空内存会话（模块级状态防串扰）。"""
    from fastapi.testclient import TestClient
    from webapp import server

    with patch.object(keystore, "KEY_FILE", tmp_path / "llm_keys.json"):
        server._SESSIONS.clear()
        server._TASKS.clear()
        with TestClient(server.app) as client:
            yield client
        server._SESSIONS.clear()


# ---------- DPAPI roundtrip / mask ----------

def test_dpapi_roundtrip(keyfile):
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    enc = keystore.encrypt_key(FAKE_KEY)
    assert enc != FAKE_KEY and FAKE_KEY not in enc
    import base64
    base64.b64decode(enc)   # 必须是合法 base64
    assert keystore.decrypt_key(enc) == FAKE_KEY


def test_encrypt_refuses_plaintext_fallback():
    """加密失败（非 DPAPI 内容）→ RuntimeError，绝不降级存明文。"""
    with patch.object(keystore, "_dpapi_call", side_effect=OSError("boom")):
        with pytest.raises(RuntimeError, match="拒绝存储"):
            keystore.encrypt_key(FAKE_KEY)


def test_mask():
    assert keystore.mask(FAKE_KEY) == "sk-T***1234"
    assert keystore.mask("short1") == "******"
    assert keystore.mask("") == "****"
    assert keystore.mask(None) == "****"


# ---------- 文件损坏重置 ----------

def test_corrupt_file_backup_and_reset(keyfile):
    keyfile.parent.mkdir(parents=True, exist_ok=True)
    keyfile.write_text("NOT-JSON-{{{", encoding="utf-8")
    store = keystore._load_unlocked()   # 不抛、重置空库
    assert store == {"version": 1, "profiles": [], "active_id": None}
    backups = list(keyfile.parent.glob("llm_keys.json.corrupt-*"))
    assert len(backups) == 1, "原损坏文件必须被备份"


def test_bad_structure_reset(keyfile):
    keyfile.parent.mkdir(parents=True, exist_ok=True)
    keyfile.write_text(json.dumps({"version": 1, "profiles": "not-a-list"}),
                        encoding="utf-8")
    assert keystore._load_unlocked()["profiles"] == []


# ---------- 上限 10 / name 去重 / 删除 active ----------

@pytest.fixture
def seeded(keyfile):
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    p1 = keystore.add_profile("主力", "https://open.bigmodel.cn", FAKE_KEY, "glm-4-flash")
    p2 = keystore.add_profile("备份", None, FAKE_KEY2, None)
    return p1, p2


def test_add_duplicate_name_rejected(seeded):
    with pytest.raises(ValueError, match="已存在"):
        keystore.add_profile("主力", None, FAKE_KEY, None)


def test_max_10_profiles(keyfile):
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    for i in range(10):
        keystore.add_profile(f"p{i}", None, f"sk-KEY{i:04d}abcd", None)
    with pytest.raises(ValueError, match="上限"):
        keystore.add_profile("p10", None, FAKE_KEY, None)
    assert len(keystore.list_profiles()["items"]) == 10


def test_activate_and_delete_active(keyfile):
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    p1 = keystore.add_profile("主力", None, FAKE_KEY, None)
    p2 = keystore.add_profile("备份", None, FAKE_KEY2, None)
    prof = keystore.activate_profile(p1["id"])
    assert prof["api_key"] == FAKE_KEY
    assert keystore.list_profiles()["active_id"] == p1["id"]
    # 删 active → active_id 清空，其余保留
    assert keystore.delete_profile(p1["id"]) is True
    lst = keystore.list_profiles()
    assert lst["active_id"] is None
    assert [i["name"] for i in lst["items"]] == ["备份"]
    assert keystore.delete_profile("no-such") is False


def test_file_stores_only_ciphertext(keyfile):
    """落盘文件：key_enc 是 base64 密文，明文假 key 0 命中（安全红线）。"""
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    keystore.add_profile("主力", None, FAKE_KEY, "glm-4-flash")
    raw = keyfile.read_text(encoding="utf-8")
    assert FAKE_KEY not in raw
    assert "TESTxxxx" not in raw
    doc = json.loads(raw)
    enc = doc["profiles"][0]["key_enc"]
    import base64
    base64.b64decode(enc)   # 合法 base64 密文
    assert keystore.decrypt_key(enc) == FAKE_KEY


# ---------- 四端点：TestClient（正常 / 鉴权失败 / 掩码断言） ----------

def test_endpoint_add_list_activate_delete(clean_session):
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    client = clean_session
    token = client.post("/api/session").json()["token"]

    # 新增 2 个
    r1 = client.post(f"/api/llm-profiles/{token}",
                     json={"name": "主力", "api_key": FAKE_KEY,
                           "base_url": "https://open.bigmodel.cn",
                           "model": "glm-4-flash"})
    assert r1.status_code == 200, r1.text
    assert FAKE_KEY not in r1.text and "sk-T***" in r1.text   # 响应只回掩码
    r2 = client.post(f"/api/llm-profiles/{token}",
                     json={"name": "备份", "api_key": FAKE_KEY2})
    assert r2.status_code == 200 and FAKE_KEY2 not in r2.text
    pid1, pid2 = r1.json()["id"], r2.json()["id"]

    # 列表：掩码、无 raw key
    lst = client.get(f"/api/llm-profiles/{token}")
    assert lst.status_code == 200
    body = lst.text
    assert FAKE_KEY not in body and FAKE_KEY2 not in body
    items = lst.json()["items"]
    assert len(items) == 2
    assert items[0]["key_mask"] == "sk-T***1234"
    assert all(k in items[0] for k in
               ("id", "name", "base_url", "model", "created_at", "key_mask", "active"))

    # 激活第 2 个 → 会话 llm 就位、configured=true、无 raw key
    act = client.post(f"/api/llm-profiles/{token}/{pid2}/activate")
    assert act.status_code == 200
    assert FAKE_KEY2 not in act.text
    assert act.json()["configured"] is True
    info = client.get(f"/api/session/{token}")
    assert info.json()["configured"] is True
    assert FAKE_KEY2 not in info.text and FAKE_KEY not in info.text

    # 再激活第 1 个（切换）
    act1 = client.post(f"/api/llm-profiles/{token}/{pid1}/activate")
    assert act1.status_code == 200
    assert client.get(f"/api/llm-profiles/{token}").json()["active_id"] == pid1

    # 删除 active → ok + active_id 清空；会话内存 llm 不动（configured 仍 true）
    dele = client.delete(f"/api/llm-profiles/{token}/{pid1}")
    assert dele.status_code == 200
    lst = client.get(f"/api/llm-profiles/{token}").json()
    assert lst["active_id"] is None and len(lst["items"]) == 1
    assert client.get(f"/api/session/{token}").json()["configured"] is True

    # 删不存在 → 404
    assert client.delete(f"/api/llm-profiles/{token}/deadbeef").status_code == 404


def test_endpoint_auth_failures(clean_session):
    """token 不存在 → 全部 404（轻校验）。"""
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    client = clean_session
    fake = "no-such-token-abc"
    assert client.get(f"/api/llm-profiles/{fake}").status_code == 404
    assert client.post(f"/api/llm-profiles/{fake}",
                       json={"name": "x", "api_key": FAKE_KEY}).status_code == 404
    assert client.post(f"/api/llm-profiles/{fake}/ab12cd34/activate").status_code == 404
    assert client.delete(f"/api/llm-profiles/{fake}/ab12cd34").status_code == 404


def test_endpoint_validation(clean_session):
    """重名 / 空 key / 上限 / 非法 base_url。"""
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    client = clean_session
    token = client.post("/api/session").json()["token"]
    r = client.post(f"/api/llm-profiles/{token}",
                    json={"name": "智谱", "api_key": FAKE_KEY})
    assert r.status_code == 200
    # 重名 400
    assert client.post(f"/api/llm-profiles/{token}",
                       json={"name": "智谱", "api_key": FAKE_KEY}).status_code == 400
    # 空 key 400
    assert client.post(f"/api/llm-profiles/{token}",
                       json={"name": "空key", "api_key": "  "}).status_code == 400
    # 非法 base_url（SSRF 防护同 llm-config）
    assert client.post(f"/api/llm-profiles/{token}",
                       json={"name": "内网", "api_key": FAKE_KEY,
                             "base_url": "http://127.0.0.1:8823"}).status_code == 400


def test_session_info_never_leaks_raw_key(clean_session):
    """安全自查：配置 llm 后 GET /api/session/{token} 全文不含 raw key。"""
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    client = clean_session
    token = client.post("/api/session").json()["token"]
    r = client.post(f"/api/session/{token}/llm-config",
                    json={"provider": "glm", "api_key": FAKE_KEY})
    assert r.status_code == 200
    info = client.get(f"/api/session/{token}")
    assert info.status_code == 200 and info.json()["configured"] is True
    assert FAKE_KEY not in info.text


def test_new_session_autorestores_active_key(clean_session):
    """key 库有 active → 新建会话 llm 自动就位（重启免重填痛点）。"""
    if not IS_WINDOWS_DPAPI:
        pytest.skip("非 Windows，无 DPAPI")
    client = clean_session
    token_a = client.post("/api/session").json()["token"]
    p = client.post(f"/api/llm-profiles/{token_a}",
                    json={"name": "自动恢复", "api_key": FAKE_KEY}).json()
    client.post(f"/api/llm-profiles/{token_a}/{p['id']}/activate")
    # 新建会话（同后端进程内即模拟下次启动的恢复路径）
    token_b = client.post("/api/session").json()["token"]
    info = client.get(f"/api/session/{token_b}")
    assert info.json()["configured"] is True
    assert FAKE_KEY not in info.text
