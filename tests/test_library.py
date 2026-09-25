# 课程/资料库只读后端套件（/api/library 与 /api/library/{slug}）
# 全部用 tmp 目录造假 library：无网络、无 MongoDB、不依赖真实 data/library 内容。
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from webapp import library


@pytest.fixture()
def lib_root(tmp_path, monkeypatch):
    """造假资料库：<tmp>/library/{courses,docs}/<分类>/<标题>.md，另放一个库外机密文件。"""
    root = tmp_path / "library"
    docs = {
        "courses/01-基础篇/01-基础篇.md": "# 第一部分：交易计划基础\n\n先建立研究框架，再谈买卖。\n",
        "courses/01-基础篇/lesson-01.md": "# 第1课：从散户到有研究框架的决策者\n\n关键词：仓位纪律。\n",
        "courses/02-选股篇/lesson-03.md": "# 第二部分：选股篇 - 第3课：单股研究深度应用\n\n这里讲了现金流折现与市盈率。",
        "docs/80-安装与部署/installation-guide.md": "---\ntitle: front matter\n---\n# 安装配置指南\n\n正文提到 MongoDB 与 akshare。",
        "courses/01-基础篇/images/README.md": "# 配图说明\n\n图片占位，不该进索引。",
    }
    for rel, text in docs.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (root / "courses" / "01-基础篇" / "images" / "a.png").write_bytes(b"\x89PNG fake")
    # 库外机密：任何接口都不该把它吐出来
    (tmp_path / "secret.env").write_text("TOP_SECRET_DB_PASSWORD=abc123\n", encoding="utf-8")
    monkeypatch.setenv("STOCKFLOW_LIBRARY_DIR", str(root))
    library.reset_cache()
    yield root
    library.reset_cache()


@pytest.fixture()
def client(lib_root):
    app = FastAPI()
    app.include_router(library.router)
    return TestClient(app)


# ---------- 列表 ----------

def test_list_contract_fields(lib_root):
    """列表契约：items 字段名严格为 slug/title/category/chars/updated，total 与 categories 齐备。"""
    body = library.list_library()
    assert set(body) == {"items", "total", "categories"}
    assert body["total"] == len(body["items"]) == 4          # images 下的 md 不算资料
    for it in body["items"]:
        assert set(it) == {"slug", "title", "category", "chars", "updated"}
        assert isinstance(it["slug"], str) and isinstance(it["chars"], int)
        assert it["category"].startswith(("courses/", "docs/"))
    assert body["categories"] == ["courses/01-基础篇", "courses/02-选股篇", "docs/80-安装与部署"]
    one = next(i for i in body["items"] if i["slug"] == "01-基础篇")
    assert one["title"] == "第一部分：交易计划基础"           # 标题取文内首个 # 行
    assert one["chars"] == len((lib_root / "courses" / "01-基础篇" / "01-基础篇.md")
                               .read_text(encoding="utf-8"))


def test_list_route_shape(client):
    """经 HTTP 拿到的列表结构与纯函数一致（前端可直接 JSON.parse）。"""
    r = client.get("/api/library")
    assert r.status_code == 200
    assert r.json() == library.list_library()


# ---------- 搜索 ----------

def test_search_matches_body_in_chinese(lib_root):
    """?q= 中文搜索：标题没有该词也能从正文命中，且响应结构不变。"""
    hit = library.list_library(q="现金流折现")
    assert hit["total"] == 1 and hit["items"][0]["slug"] == "lesson-03"
    assert set(hit) == {"items", "total", "categories"}
    assert set(hit["items"][0]) == {"slug", "title", "category", "chars", "updated"}
    assert library.list_library(q="研究框架")["total"] == 2   # 标题与正文各命中一篇
    assert library.list_library(q="不存在的词某某")["items"] == []
    assert library.list_library(q="配图说明")["total"] == 0   # images 目录不进索引


def test_search_route_is_case_insensitive(client):
    """英文关键词大小写不敏感（mongodb → MongoDB）。"""
    r = client.get("/api/library", params={"q": "mongodb"})
    assert r.status_code == 200
    assert [i["slug"] for i in r.json()["items"]] == ["installation-guide"]


# ---------- 单篇 ----------

def test_detail_returns_markdown_unchanged(lib_root):
    """单篇：markdown 与磁盘原文逐字一致（不润色），chars 与长度对齐。"""
    doc = library.get_document("installation-guide")
    raw = (lib_root / "docs" / "80-安装与部署" / "installation-guide.md").read_text(encoding="utf-8")
    assert set(doc) == {"slug", "title", "category", "chars", "markdown"}
    assert doc["markdown"] == raw
    assert doc["chars"] == len(raw) and doc["category"] == "docs/80-安装与部署"
    assert doc["title"] == "安装配置指南"                      # front matter 之后的真实标题


def test_missing_slug_404_contract(client):
    """找不到 → 404 且 detail 文案为「资料不存在」。"""
    r = client.get("/api/library/根本没有这篇")
    assert r.status_code == 404
    assert r.json() == {"detail": "资料不存在"}
    assert client.get("/api/library/" + "01-基础篇").status_code == 200   # 中文 slug 可用


# ---------- 路径穿越 ----------

ATTACKS = [
    "../../../../secret.env",
    "..%2f..%2f..%2f..%2fsecret.env",
    "%2e%2e%2f%2e%2e%2fsecret.env",
    "..\\..\\..\\secret.env",
    "C:/Users/user/AppData/Local/Temp/pytest-x/library/courses/01-基础篇/01-基础篇.md",
    "courses/01-基础篇/../../docs/80-安装与部署/installation-guide",
    "../secret.env",
]


# 纯点号段（../..）在 httpx 出站前就被 RFC3986 规掉，请求根本进不到本路由，由框架给通用 404；
# 两者都是 404 且不泄漏库外内容，契约文案在下面「函数层」用例里严格断言。
NORMALIZED_BY_CLIENT = {"../../../../secret.env", "../secret.env"}


@pytest.mark.parametrize("payload", ATTACKS)
def test_path_traversal_returns_404_not_found(payload, client, lib_root):
    """穿越载荷（..、绝对路径、反斜杠、百分号编码）一律 404，绝不泄漏库外文件。"""
    r = client.get(f"/api/library/{payload}")
    assert r.status_code == 404
    assert "abc123" not in r.text
    if payload in NORMALIZED_BY_CLIENT:
        assert r.json() == {"detail": "Not Found"}        # 没进路由，框架兜底
    else:
        assert r.json() == {"detail": "资料不存在"}          # 进到路由：走白名单，契约文案


def test_traversal_payloads_never_reach_filesystem(client, lib_root):
    """整条链路零泄漏：列表与搜索里也不含库外机密；纯函数层同样只返回 None。"""
    assert "abc123" not in client.get("/api/library").text
    assert "abc123" not in client.get("/api/library", params={"q": "PASSWORD"}).text
    for payload in ATTACKS:
        assert library.get_document(payload) is None
    with pytest.raises(HTTPException) as ei:
        library.api_library_detail("../../secret.env")
    assert ei.value.status_code == 404 and ei.value.detail == "资料不存在"


# ---------- 缓存 ----------

def test_cache_skips_disk_and_invalidates_on_change(tmp_path, lib_root, monkeypatch):
    """目录没变不重复读盘（读次数 0）；新增文件按 mtime/条目签名自动重建。"""
    assert library.list_library()["total"] == 4              # 先建索引
    calls = {"n": 0}
    real_read = library._read_text

    def counting_read(p):
        calls["n"] += 1
        return real_read(p)

    monkeypatch.setattr(library, "_read_text", counting_read)
    for _ in range(3):
        assert library.list_library()["total"] == 4
    assert calls["n"] == 0                                    # 命中进程内缓存，零读盘

    new = lib_root / "courses" / "09-中长线实战篇" / "lesson-20.md"
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_text("# 第20课：中长线投资系统设计\n\n新增的一课。", encoding="utf-8")
    body = library.list_library()
    assert body["total"] == 5 and calls["n"] == 5             # 签名变了 → 重建一次
    assert library.get_document("lesson-20")["category"] == "courses/09-中长线实战篇"


def test_slug_unique_across_categories(lib_root):
    """跨分类重名文件用「分类__文件名」消歧，slug 全局唯一且仍能取到正文。"""
    (lib_root / "docs" / "90-配置指南").mkdir(parents=True, exist_ok=True)
    (lib_root / "docs" / "90-配置指南" / "01-基础篇.md").write_text("# 撞名文档\n", encoding="utf-8")
    library.reset_cache()
    body = library.list_library()
    slugs = [i["slug"] for i in body["items"]]
    assert len(slugs) == len(set(slugs)) == 5
    assert "01-基础篇" in slugs and "docs__90-配置指南__01-基础篇" in slugs
    assert library.get_document("docs__90-配置指南__01-基础篇")["markdown"] == "# 撞名文档\n"


def test_empty_root_is_graceful(monkeypatch, tmp_path):
    """库目录不存在 → 空列表而非异常（她换机器/未搬运时不能拖挂整个后端）。"""
    monkeypatch.setenv("STOCKFLOW_LIBRARY_DIR", str(tmp_path / "not-yet"))
    library.reset_cache()
    assert library.list_library() == {"items": [], "total": 0, "categories": []}
    assert library.get_document("anything") is None


# ---------- 路由契约 ----------

def test_router_paths_carry_api_prefix():
    """路由路径必须带 /api 前缀（前端契约，且两条都是 GET）。"""
    got = [(r.path, sorted(r.methods)) for r in library.router.routes]
    assert ("/api/library", ["GET"]) in got
    assert ("/api/library/{slug:path}", ["GET"]) in got
    assert all(p.startswith("/api/") for p, _ in got)
