"""共享测试夹具。

`isolated_cache`：把 diskcache 快照缓存单例指到 tmp_path 再交给测试。
存在的理由是她真实的 `.cache/` 里有当天行情快照——老测试用 `get_cache().clear()`
防串扰，那一下会连她在用的缓存一起清掉（且不可回退）。要隔离就换目录，
不换整个库。
"""

import pytest


@pytest.fixture()
def isolated_cache(tmp_path, monkeypatch):
    from stockflow.dataflows import cache as cache_mod

    def _drop():
        if cache_mod._CACHE is not None:
            try:
                cache_mod._CACHE.close()
            except Exception:
                pass
        cache_mod._CACHE = None

    _drop()
    monkeypatch.setattr(cache_mod, "DATA_CACHE_DIR", tmp_path / "snap_cache")
    cache = cache_mod.get_cache()
    yield cache
    _drop()
