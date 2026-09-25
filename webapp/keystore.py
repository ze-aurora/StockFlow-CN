"""LLM API Key 配置库（Windows DPAPI 加密落盘）。

设计约定（任务 spec）：
- 多个 LLM profile 持久化到 data/llm_keys.json，api key 只以 Windows DPAPI
  （CryptProtectData / CryptUnprotectData，绑定当前用户）加密后的 base64 密文
  形式落盘——绝不明文、绝不进 Mongo、绝不进日志。
- 加密失败（非 Windows / DPAPI 异常）则拒绝存储并抛错，绝不降级存明文。
- 文件读写全程持锁（线程安全）；文件损坏时把原文件备份为
  llm_keys.json.corrupt-<时间戳> 后重置为空库——一个坏文件绝不搞死启动。
- 本地单用户应用：key 库全局单份（与 token 无关），接口层 token 仅作轻校验。
"""

import base64
import json
import logging
import re
import secrets
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger("stockflow")

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+|eyJ[A-Za-z0-9_\-]{10,}"
    r"|[0-9a-f]{32}\.[A-Za-z0-9]{16})")

MAX_PROFILES = 10
VERSION = 1
KEY_FILE = Path(__file__).parent.parent / "data" / "llm_keys.json"

_lock = threading.RLock()


def _scrub(s: str) -> str:
    return _SECRET_RE.sub("***", s)


def mask(key: str) -> str:
    """key 掩码：首 4 + *** + 末 4；过短（<=8）全打星。用于 API 回显/日志。"""
    k = (key or "").strip()
    if len(k) <= 8:
        return "*" * max(len(k), 4)
    return f"{k[:4]}***{k[-4:]}"


# ---------- Windows DPAPI（stdlib ctypes，无新依赖） ----------

def _dpapi_call(data: bytes, protect: bool) -> bytes:
    """CryptProtectData / CryptUnprotectData。仅当前 Windows 用户可解密。
    抛 RuntimeError（含 GetLastError 码）——由调用方决定拒绝存储。"""
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(wintypes.BYTE))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data),
                    ctypes.cast(buf, ctypes.POINTER(wintypes.BYTE)))
    blob_out = _Blob()
    if protect:
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out))
    else:
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out))
    if not ok:
        raise ctypes.WinError()   # OSError(code, message)
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(
            ctypes.cast(blob_out.pbData, wintypes.HLOCAL))


def encrypt_key(raw: str) -> str:
    """明文 key → base64(DPAPI 密文)。失败抛 RuntimeError——绝不降级存明文。"""
    try:
        enc = _dpapi_call(raw.encode("utf-8"), protect=True)
        return base64.b64encode(enc).decode("ascii")
    except Exception as e:
        raise RuntimeError(f"DPAPI 加密失败，拒绝存储（绝不存明文）: {e!r}") from e


def decrypt_key(key_enc: str) -> str:
    """base64(DPAPI 密文) → 明文 key。失败抛 RuntimeError（文件损坏/换机器）。"""
    try:
        return _dpapi_call(base64.b64decode(key_enc), protect=False).decode("utf-8")
    except Exception as e:
        raise RuntimeError(f"DPAPI 解密失败: {e!r}") from e


# ---------- key 库文件（{version, profiles[], active_id}） ----------

def _empty_store() -> dict:
    return {"version": VERSION, "profiles": [], "active_id": None}


def _load_unlocked() -> dict:
    """读文件（不持锁，由公共入口持锁调用）。损坏 → 备份原文件 + 重置空库。"""
    if not KEY_FILE.exists():
        return _empty_store()
    try:
        data = json.loads(KEY_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
            raise ValueError("结构非法")
        data.setdefault("active_id", None)
        return data
    except Exception as e:
        # 一个坏文件绝不搞死启动：备份原件后重置为空库
        backup = KEY_FILE.with_name(
            f"{KEY_FILE.name}.corrupt-{datetime.now():%Y%m%d%H%M%S}")
        try:
            shutil.copy2(KEY_FILE, backup)
        except Exception:
            backup = None
        logger.warning("llm_keys.json 损坏（%s），已重置为空库%s",
                       _scrub(repr(e)),
                       f"，原文件备份为 {backup.name}" if backup else "")
        return _empty_store()


def _save_unlocked(store: dict) -> None:
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(
        json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- key 库公共接口（全程持锁） ----------

def list_profiles() -> dict:
    """全部 profile（不含 raw key）+ active_id。返回可直接进 API 响应的安全结构。"""
    with _lock:
        store = _load_unlocked()
        active = store.get("active_id")
        items = [{
            "id": p.get("id"),
            "name": p.get("name"),
            "base_url": p.get("base_url"),
            "model": p.get("model"),
            "created_at": p.get("created_at"),
            "key_mask": mask(_safe_decrypt(p.get("key_enc", ""))),
            "active": p.get("id") == active,
        } for p in store["profiles"] if isinstance(p, dict) and p.get("id")]
        return {"items": items, "active_id": active}


def _safe_decrypt(key_enc: str) -> str:
    """列表展示用解密：失败回空串（掩码变 ****），绝不抛——坏条目不拖垮列表。"""
    try:
        return decrypt_key(key_enc)
    except Exception:
        return ""


def get_active_profile() -> Optional[dict]:
    """取 active profile（含解密后的 raw key），供恢复会话 llm 用。无/解密失败 → None。"""
    with _lock:
        store = _load_unlocked()
        active_id = store.get("active_id")
        for p in store["profiles"]:
            if isinstance(p, dict) and p.get("id") == active_id:
                try:
                    out = {k: p.get(k) for k in ("id", "name", "base_url", "model")}
                    out["api_key"] = decrypt_key(p.get("key_enc", ""))
                    return out
                except Exception as e:
                    logger.warning("active profile 解密失败，忽略: %s", _scrub(repr(e)))
                    return None
        return None


def add_profile(name: str, base_url: Optional[str], api_key: str,
                model: Optional[str]) -> dict:
    """新增 profile（name 去重、上限 MAX_PROFILES、key 必须 DPAPI 加密成功）。
    返回安全结构（key_mask，无 raw key）。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("名称不能为空")
    key = (api_key or "").strip()
    if not key:
        raise ValueError("api_key 不能为空")
    key_enc = encrypt_key(key)   # 加密失败直接抛——绝不降级存明文
    pid = secrets.token_hex(4)   # 8 位 hex
    with _lock:
        store = _load_unlocked()
        if any((p.get("name") or "").strip() == name for p in store["profiles"]):
            raise ValueError(f"名称已存在: {name}")
        if len(store["profiles"]) >= MAX_PROFILES:
            raise ValueError(f"配置已达上限（{MAX_PROFILES} 个）")
        store["profiles"].append({
            "id": pid, "name": name, "base_url": base_url,
            "key_enc": key_enc, "model": model,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        })
        _save_unlocked(store)
    return {"id": pid, "name": name, "key_mask": mask(key)}


def delete_profile(pid: str) -> bool:
    """删除 profile。删的是 active 时同步清空 active_id。返回是否删到。"""
    with _lock:
        store = _load_unlocked()
        before = len(store["profiles"])
        store["profiles"] = [p for p in store["profiles"]
                            if not (isinstance(p, dict) and p.get("id") == pid)]
        if len(store["profiles"]) == before:
            return False
        if store.get("active_id") == pid:
            store["active_id"] = None
        _save_unlocked(store)
        return True


def activate_profile(pid: str) -> Optional[dict]:
    """置 active_id 并返回该 profile（含 raw key），供写会话 llm。不存在 → None。"""
    with _lock:
        store = _load_unlocked()
        for p in store["profiles"]:
            if isinstance(p, dict) and p.get("id") == pid:
                out = {k: p.get(k) for k in ("id", "name", "base_url", "model")}
                out["api_key"] = decrypt_key(p.get("key_enc", ""))
                store["active_id"] = pid
                _save_unlocked(store)
                return out
        return None
