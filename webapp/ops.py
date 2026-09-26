"""运维接口：缓存体检/清理 + 日志查看（配套前端"缓存日志页"）。

边界（工单红线，改动前必读）：
- 本模块**只碰 .cache/ 下的 diskcache 快照缓存**和 *.log 文本文件。
  data/（prefs、报告、课程库）与 MongoDB 都不在管辖范围内——结构上就碰不到：
  清理走 diskcache 单例的 directory，删除再狠也只删 Cache 表里的快照行。
- 快照缓存是**派生数据**（行情/基本面/新闻快照），删了只会多跑一次取数，
  不丢用户资产；因此清理只删"已过期"或"存了超过 days 天"的行，且 key 必须
  落在 SNAPSHOT_PREFIXES 命名空间里，白名单外的 key 一律不动。
- 体检走**只读** SQLite 连接（mode=ro）：diskcache 没有公开的逐条时间戳 API，
  而 store_time/expire_time/size 正是这些字段，只读取数据不写，绝不锁死在线进程。
- 删除只用 diskcache 公开 API（cache.delete），不开写连接、不跑 VACUUM。
  因此 freed_bytes 是"逻辑释放"，cache.db 文件本身不会自动收缩（见返回 note）。
- 日志只列 *.log，文件名严格白名单（不含路径分隔符）→ 结构上无法穿越到 .env；
  内容回显前统一过 _scrub + 环境变量密钥值替换，双保险。

接口契约（token 走 query 参数，鉴权与其它路由同用 webapp.server._existing_session）：
  GET  /api/cache/stats?token=      → CacheStats
  POST /api/cache/cleanup?token=    body {"days": 7} 或 query ?days=7（body 优先）
                                    → {"ok": true, ...CleanupResult}
  GET  /api/logs?token=             → {"dir": str, "files": [{name, bytes, modified_at}]}
  GET  /api/logs/{name}?token=&keyword=&level=&tail=&max_bytes=
                                    → {"name": ..., "content": str, ...}
  别名：/api/cache/stats/{token}、/api/logs/{token}/{name}（与 prefs/trace 同款容错）
  错误：token 无效 404；days 非法/文件名非法/体积超限 422；日志文件不存在 404。
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

logger = __import__("logging").getLogger("stockflow")

router = APIRouter()

_ROOT = Path(__file__).resolve().parent.parent

# 快照命名空间白名单：只有这些前缀的 key 才是"可清理的快照缓存"。
# 取值来自 stockflow/dataflows/akshare_source.py、risk_factors.py 与 webapp/*.py
# 里 cached(key, ...) 的实际用法；新增取数命名空间时在这里登记，否则 cleanup 不认。
SNAPSHOT_PREFIXES = (
    "market", "market_regime", "fundamentals", "news", "sentiment",
    "screen", "web", "risk",
)
_MAX_CLEANUP_KEYS = 200_000        # 单次清理硬上限（防 days=0 时把她在用的缓存全清）
_LOG_NAME_RE = re.compile(r"[A-Za-z0-9._\-]{1,80}\.log\Z")
_LOG_LIST_MAX = 200
_LOG_DEFAULT_BYTES = 512 * 1024
_LOG_MAX_BYTES = 4 * 1024 * 1024
_LOG_DEFAULT_TAIL = 500
_LOG_MAX_TAIL = 5000
_LEVELS = ("debug", "info", "warning", "error", "critical")

_CACHE_NOTE = ("只统计 .cache/ 下的 diskcache 快照（行情/基本面/新闻等派生数据）。"
               "data/ 与 MongoDB 不在此接口管辖范围，任何清理动作都碰不到它们。")
_FREED_NOTE = ("freed_bytes 为已删除快照行的逻辑体积；SQLite 文件不会自动收缩"
               "（本接口不跑 VACUUM，避免与在线进程争锁），需要物理回收请人工处理。")


def _check_token(token: Optional[str]) -> None:
    if not token:
        raise HTTPException(422, "缺少 token 参数")
    from webapp import server
    server._existing_session(token)


def _token_of(token: Optional[str], request: Optional[Request]) -> None:
    if token is None and request is not None:
        token = request.query_params.get("token")
    _check_token(token)


# ---------- 缓存：只读体检 ----------

def _cache_dir() -> Path:
    from stockflow.dataflows.cache import get_cache
    # directory 可能是相对路径（launcher 传 STOCKFLOW_CACHE_DIR=.cache），按进程
    # 工作目录解析成绝对路径，避免体检连到别的库。
    return Path(os.path.abspath(get_cache().directory))


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return None


def _decode_key(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw)


def _read_rows(db: Path) -> list:
    """只读连接取 (key, store_time, expire_time, bytes)。

    体积：diskcache 的 size 列只在"值外置成文件"时非 0，内联在 value 列的值 size=0，
    所以这里取 max(size, length(value))——两头都不漏，且全程只读。
    """
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return []
    try:
        con.execute("PRAGMA query_only = ON")
        rows = list(con.execute(
            "SELECT key, store_time, expire_time, size, length(value) FROM Cache"))
    except sqlite3.Error as exc:
        logger.warning("缓存体检读取失败：%s", str(exc)[:120])
        return []
    finally:
        con.close()
    return [(k, st, et, max(int(sz or 0), int(val or 0))) for k, st, et, sz, val in rows]


def cache_stats() -> dict:
    d = _cache_dir()
    db = d / "cache.db"
    rows = _read_rows(db) if db.is_file() else []
    now = time.time()
    namespaces: dict = {}
    expired = 0
    logical_bytes = 0
    newest = None
    oldest = None
    for raw, store_time, expire_time, size in rows:
        key = _decode_key(raw)
        ns = key.split(":", 1)[0]
        is_expired = expire_time is not None and expire_time <= now
        expired += 1 if is_expired else 0
        size = int(size or 0)
        logical_bytes += size
        bucket = namespaces.setdefault(ns, {"items": 0, "expired": 0, "bytes": 0,
                                            "cleanable": ns in SNAPSHOT_PREFIXES})
        bucket["items"] += 1
        bucket["expired"] += 1 if is_expired else 0
        bucket["bytes"] += size
        st = float(store_time or 0) or None
        if st is not None:
            newest = st if newest is None or st > newest else newest
            oldest = st if oldest is None or st < oldest else oldest
    try:
        file_bytes = db.stat().st_size if db.is_file() else 0
    except OSError:
        file_bytes = 0
    return {
        "directory": str(d),
        "items": len(rows),
        "expired_items": expired,
        "logical_bytes": logical_bytes,
        "db_file_bytes": file_bytes,
        "oldest_stored_at": _iso(oldest),
        "newest_stored_at": _iso(newest),
        "by_namespace": namespaces,
        "cleanable_prefixes": list(SNAPSHOT_PREFIXES),
        "note": _CACHE_NOTE,
    }


def cleanup_cache(days: float = 7.0, dry_run: bool = False) -> dict:
    """删除快照缓存里"已过期"或"入库超过 days 天"的行（限 SNAPSHOT_PREFIXES）。

    days<=0 表示"全部过期项 + 全部快照项"（前端"一键清空缓存"），仍受
    _MAX_CLEANUP_KEYS 上限保护，且依旧只限快照命名空间。
    """
    if isinstance(days, bool):
        raise HTTPException(422, "days 必须是不小于 0 的天数")
    try:
        days = float(days)
    except (TypeError, ValueError):
        raise HTTPException(422, "days 必须是不小于 0 的天数")
    if not (days >= 0):                                  # 拒负数与 NaN
        raise HTTPException(422, "days 必须是不小于 0 的天数")
    d = _cache_dir()
    db = d / "cache.db"
    rows = _read_rows(db) if db.is_file() else []
    now = time.time()
    cutoff = now - float(days) * 86400.0
    victims = []
    for raw, store_time, expire_time, size in rows:
        key = _decode_key(raw)
        if key.split(":", 1)[0] not in SNAPSHOT_PREFIXES:
            continue
        expired = expire_time is not None and expire_time <= now
        stale = float(store_time or 0) < cutoff
        if expired or stale:
            victims.append((key, int(size or 0)))
    if len(victims) > _MAX_CLEANUP_KEYS:
        raise HTTPException(422, f"待清理条目 {len(victims)} 条超过单次上限 "
                                 f"{_MAX_CLEANUP_KEYS} 条，请缩小 days 或分批清理")
    would_free = sum(s for _, s in victims)
    deleted, freed = 0, 0
    if victims and not dry_run:
        from stockflow.dataflows.cache import get_cache
        cache = get_cache()
        for key, size in victims:
            try:
                if cache.delete(key):
                    deleted += 1
                    freed += size
            except Exception as exc:            # 单条失败不阻断整批
                logger.warning("缓存清理单条失败 %s: %s", key[:40], str(exc)[:80])
    return {
        "ok": True,
        "days": days,
        "dry_run": dry_run,
        "scanned": len(rows),
        "matched": len(victims),
        "deleted": deleted,
        "freed_bytes": freed,
        "would_free_bytes": would_free,
        "remaining": len(rows) - deleted,
        "scope": list(SNAPSHOT_PREFIXES),
        "note": _FREED_NOTE,
    }


@router.get("/api/cache/stats")
def cache_stats_api(token: Optional[str] = None, request: Request = None):
    _token_of(token, request)
    return cache_stats()


@router.get("/api/cache/stats/{token}")
def cache_stats_alias(token: str):
    _check_token(token)
    return cache_stats()


@router.post("/api/cache/cleanup")
async def cache_cleanup_api(token: Optional[str] = None, request: Request = None,
                            days: float = 7.0, dry_run: bool = False):
    _token_of(token, request)
    body_days, body_dry = days, dry_run
    if request is not None:
        body = None
        raw = await request.body()
        if raw.strip():
            import json
            try:
                body = json.loads(raw)
            except ValueError:
                raise HTTPException(422, "请求体必须是 JSON 对象或留空")
            if not isinstance(body, dict):
                raise HTTPException(422, "请求体必须是 JSON 对象")
            if "days" in body:
                body_days = body["days"]
            if "dry_run" in body:
                body_dry = bool(body["dry_run"])
    return cleanup_cache(body_days, body_dry)


@router.post("/api/cache/cleanup/{token}")
async def cache_cleanup_alias(token: str, request: Request,
                              days: float = 7.0, dry_run: bool = False):
    _check_token(token)
    return await cache_cleanup_api(token, request, days, dry_run)


# ---------- 日志 ----------

def _log_dir() -> Path:
    return Path(os.environ.get("SF_LOG_DIR") or _ROOT)


def _redact(text: str) -> str:
    from webapp import server
    out = server._scrub(text)
    for name, value in os.environ.items():
        if (value and len(value) >= 12
                and re.search(r"KEY|TOKEN|SECRET|PASSWORD", name, re.I)):
            out = out.replace(value, "***")
    return out


def _safe_log_path(name: str) -> Path:
    if not _LOG_NAME_RE.match(name or ""):
        raise HTTPException(422, "非法日志文件名（只允许 *.log，不含路径）")
    path = _log_dir() / name
    if not path.is_file():
        raise HTTPException(404, "日志文件不存在")
    return path


def _tail_bytes(path: Path, max_bytes: int) -> tuple:
    """从文件末尾读最多 max_bytes，返回 (文本, 是否截头)。"""
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            truncated = True
        else:
            truncated = False
        data = f.read()
    return data.decode("utf-8", "replace"), truncated


def list_logs() -> dict:
    d = _log_dir()
    files = []
    try:
        entries = sorted(d.glob("*.log"), key=lambda p: p.stat().st_mtime,
                         reverse=True)
    except OSError:
        entries = []
    for p in entries[:_LOG_LIST_MAX]:
        try:
            st = p.stat()
        except OSError:
            continue
        files.append({"name": p.name, "bytes": st.st_size,
                      "modified_at": datetime.fromtimestamp(
                          st.st_mtime).isoformat(timespec="seconds")})
    return {"dir": str(d), "files": files, "truncated": len(entries) > _LOG_LIST_MAX,
            "note": "只列 *.log；.env / data/ 结构上不可经本接口读取。"}


def read_log(name: str, keyword: Optional[str] = None, level: Optional[str] = None,
             tail: int = _LOG_DEFAULT_TAIL, max_bytes: int = _LOG_DEFAULT_BYTES) -> dict:
    path = _safe_log_path(name)
    tail = max(1, min(int(tail), _LOG_MAX_TAIL))
    max_bytes = max(1024, min(int(max_bytes), _LOG_MAX_BYTES))
    text, truncated = _tail_bytes(path, max_bytes)
    lines = text.splitlines()
    matched = len(lines)
    total_lines = matched
    if level:
        lv = level.strip().lower()
        if lv not in _LEVELS:
            raise HTTPException(422, f"level 只支持 {'/'.join(_LEVELS)}")
        # 行内级别标记可能是 INFO/WARNING/ERROR，也可能是 uvicorn 的 " - " 前缀格式
        pat = re.compile(rf"\b{lv}\b", re.I)
        lines = [ln for ln in lines if pat.search(ln)]
        matched = len(lines)
    if keyword:
        kw = keyword.lower()
        lines = [ln for ln in lines if kw in ln.lower()]
        matched = len(lines)
    shown = lines[-tail:]
    return {
        "name": path.name,
        "bytes": path.stat().st_size,
        "modified_at": _iso(path.stat().st_mtime),
        "keyword": keyword,
        "level": level,
        "matched_lines": matched,
        "returned_lines": len(shown),
        "scanned_lines": total_lines,
        "truncated_head": truncated,
        "content": _redact("\n".join(shown)),
    }


@router.get("/api/logs")
def logs_api(token: Optional[str] = None, request: Request = None):
    _token_of(token, request)
    return list_logs()


@router.get("/api/logs/{name}")
def log_detail_api(name: str, token: Optional[str] = None, request: Request = None,
                   keyword: Optional[str] = None, level: Optional[str] = None,
                   tail: int = _LOG_DEFAULT_TAIL, max_bytes: int = _LOG_DEFAULT_BYTES):
    _token_of(token, request)
    return read_log(name, keyword, level, tail, max_bytes)


@router.get("/api/logs/{token}/{name}")
def log_detail_alias(token: str, name: str, keyword: Optional[str] = None,
                     level: Optional[str] = None, tail: int = _LOG_DEFAULT_TAIL,
                     max_bytes: int = _LOG_DEFAULT_BYTES):
    _check_token(token)
    return read_log(name, keyword, level, tail, max_bytes)
