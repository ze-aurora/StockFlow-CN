"""数据缓存：diskcache 封装（TTL 分数据类型），替代原项目的 Mongo/Redis 三层缓存。"""

from typing import Any, Optional

from diskcache import Cache

from stockflow.config import DATA_CACHE_DIR

_CACHE: Optional[Cache] = None


def get_cache() -> Cache:
    """进程级单例缓存（目录可由 STOCKFLOW_CACHE_DIR 环境变量覆盖）。"""
    global _CACHE
    if _CACHE is None:
        DATA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _CACHE = Cache(str(DATA_CACHE_DIR))
    return _CACHE


def cached(key: str, ttl: int, producer) -> Any:
    """读缓存命中直接返回，未命中执行 producer 并写缓存。producer 返回 None 则不缓存。"""
    cache = get_cache()
    value = cache.get(key, default=None)
    if value is not None:
        return value
    value = producer()
    if value is not None:
        cache.set(key, value, expire=ttl)
    return value
