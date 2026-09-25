"""StockFlow 会话的 MongoDB 持久化层（fail-safe）。

设计约定（见任务 spec）：
- _SESSIONS（server.py）保留为热缓存；本模块是唯一接触 MongoDB 的代码，
  server.py 里的会话写点在写完内存后经 storage.upsert_session 写穿落盘。
- 一个会话 = 一个文档：库 stockflow / 集合 sessions，_id = 会话 token
  （本地单用户应用），整个会话 dict 存成单文档（禁止拆多个集合）。
- 安全红线：`llm` 字段（含用户 LLM API key）在写库前整个剔除——key 只存在于
  内存、绝不落盘；重启后该会话 llm 为空、用户须重新输入 key（有意为之）。
- fail-safe：pymongo 缺失 / mongod 起不来 / 连接失败 → 只记一条脱敏日志，
  enabled=False，之后所有方法静默 no-op，后端照常纯内存模式运行；
  绝不阻塞、绝不抛异常（启动卡死等待是致命 bug）。
"""

import logging
import re
import threading
from datetime import datetime

logger = logging.getLogger("stockflow")

# 日志脱敏：与 server._scrub 同规则（sk-key / Bearer / JWT 等先掩码再输出）
_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+|eyJ[A-Za-z0-9_\-]{10,}"
    r"|[0-9a-f]{32}\.[A-Za-z0-9]{16})")


def scrub(s: str) -> str:
    return _SECRET_RE.sub("***", s)


try:
    from pymongo import MongoClient
    _HAVE_PYMONGO = True
except ImportError:  # pymongo 未安装 → 纯内存模式，模块仍可导入
    _HAVE_PYMONGO = False


def _bson_safe(value):
    """递归转成 MongoDB 可存类型：datetime → ISO 字符串（规避 BSON UTC 时区偏移，
    读回再 fromisoformat 还原，往返无损）；其余非基本类型防御性转 str。永不抛异常。"""
    if isinstance(value, dict):
        return {str(k): _bson_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bson_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _as_datetime(v) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v)
        except ValueError:
            pass
    return datetime.now()


class Storage:
    """一个会话一个文档（stockflow.sessions，_id=token）。fail-safe 与安全红线见模块注释。"""

    def __init__(self, uri: str = "mongodb://127.0.0.1:27017/", db_name: str = "stockflow",
                 coll_name: str = "sessions", timeout_ms: int = 3000):
        self._uri = uri
        self._db_name = db_name
        self._coll_name = coll_name
        self._timeout_ms = timeout_ms
        self._client = None
        self._coll = None
        self.enabled = False
        # 写串行锁：Mongo I/O 绝不在 server._LOCK 之内进行（mongod 慢/挂时不拖住业务锁）；
        # 同时配合 _seq/_written 丢弃"迟到且过旧"的快照写（每次写是完整快照，新者胜）。
        self._wlock = threading.Lock()
        self._seq: dict = {}      # token → 已发版本号（在 server._LOCK 之内领取，与写入顺序一致）
        self._written: dict = {}  # token → 已落盘的最高版本号

    # ---------- 生命周期 ----------
    def connect(self) -> bool:
        """建立连接并 ping 一次（fail-safe：失败记一条日志返回 False，绝不抛）。"""
        if not _HAVE_PYMONGO:
            logger.warning("pymongo 未安装 → 会话持久化关闭（纯内存模式）")
            return False
        try:
            self._client = MongoClient(self._uri,
                                       serverSelectionTimeoutMS=self._timeout_ms,
                                       connectTimeoutMS=self._timeout_ms,
                                       socketTimeoutMS=self._timeout_ms)
            self._client.admin.command("ping")
            self._coll = self._client[self._db_name][self._coll_name]
            self.enabled = True
            return True
        except Exception as e:
            self._disable(f"MongoDB 连接失败，切换纯内存模式: {e!r}")
            return False

    def _disable(self, msg: str) -> None:
        """失败即一次性降级：记一条脱敏日志 + 关连接；此后所有方法静默 no-op。"""
        self.enabled = False
        logger.warning("%s", scrub(msg))
        self.close()

    def close(self) -> None:
        try:
            if self._client is not None:
                self._client.close()
        except Exception:
            pass
        self._client = None
        self._coll = None
        self.enabled = False

    # ---------- 写 ----------
    def next_seq(self, token: str) -> int:
        """领取版本号（调用方在 server._LOCK 之内调用，保证版本号与快照顺序一致）。
        单调递增，用于丢弃迟到旧快照的写（新快照已落盘则旧写作废）。"""
        with self._wlock:
            self._seq[token] = self._seq.get(token, 0) + 1
            return self._seq[token]

    def upsert_session(self, token: str, session: dict, seq: int) -> bool:
        """把整个会话快照 upsert 成单文档（_id=token）。session 须为已隔离的快照。
        llm 字段（含 api key）写前整个剔除——key 绝不落盘（安全红线）。"""
        if not self.enabled or self._coll is None:
            return False
        with self._wlock:
            if seq <= self._written.get(token, 0):
                return False  # 更新版本已落盘，丢弃这条迟到旧快照
            doc = _bson_safe(session)
            doc.pop("llm", None)   # 安全红线：LLM 配置（含 api key）整个剔除
            doc["_id"] = token
            doc["_v"] = seq
            try:
                self._coll.replace_one({"_id": token}, doc, upsert=True)
                self._written[token] = seq
                return True
            except Exception as e:
                self._disable(f"Mongo 写入失败，切换纯内存模式: {e!r}")
                return False

    def delete_session(self, token: str) -> bool:
        """删除会话文档（手动 reset / GC 过期）。fail-safe。"""
        if not self.enabled or self._coll is None:
            return False
        with self._wlock:
            try:
                self._coll.delete_one({"_id": token})
                self._seq.pop(token, None)
                self._written.pop(token, None)
                return True
            except Exception as e:
                self._disable(f"Mongo 删除失败，切换纯内存模式: {e!r}")
                return False

    # ---------- 读 ----------
    def load_all_sessions(self) -> dict:
        """读回全部会话：{token → 会话 dict}。llm 不落盘 → 读回一律 llm=None
        （key 须重新输入，有意为之）。失败返回 {}（纯内存模式启动）。"""
        if not self.enabled or self._coll is None:
            return {}
        try:
            out = {}
            for doc in self._coll.find({}):
                token = doc.pop("_id", None)
                if not isinstance(token, str) or not token:
                    continue
                doc.pop("_v", None)
                doc.pop("llm", None)       # 双保险：即使历史数据带 llm 也一律丢弃
                doc["llm"] = None           # 恢复的会话 llm 为空，key 须重新输入
                if not isinstance(doc.get("history"), list):
                    doc["history"] = []
                doc["created_at"] = _as_datetime(doc.get("created_at"))
                doc["last_active"] = _as_datetime(doc.get("last_active"))
                out[token] = doc
            return out
        except Exception as e:
            self._disable(f"Mongo 读回失败，纯内存模式启动: {e!r}")
            return {}


def ping(uri: str, timeout_ms: int = 2000) -> bool:
    """探测目标 URI 是否有可达的 mongod（启动检查 / 就绪轮询用）。永不抛异常。"""
    if not _HAVE_PYMONGO:
        return False
    client = None
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms,
                             connectTimeoutMS=timeout_ms)
        client.admin.command("ping")
        return True
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------- 默认实例 + 模块级门面（server.py 写穿走这里） ----------
_default = Storage()


def have_pymongo() -> bool:
    return _HAVE_PYMONGO


def is_enabled() -> bool:
    return _default.enabled


def connect() -> bool:
    """连接默认实例（127.0.0.1:27017 / stockflow.sessions）。"""
    return _default.connect()


def next_seq(token: str) -> int:
    return _default.next_seq(token)


def upsert_session(token: str, session: dict, seq: int) -> bool:
    return _default.upsert_session(token, session, seq)


def delete_session(token: str) -> bool:
    return _default.delete_session(token)


def load_all_sessions() -> dict:
    return _default.load_all_sessions()


def close() -> None:
    _default.close()
