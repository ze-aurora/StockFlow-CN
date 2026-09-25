"""课程/资料库只读后端：把 data/library 下的 markdown 资料当原生内容库对外提供。

设计原则：
- 只读：只扫描目录 + 返回文本，绝不写盘、绝不做任何网络请求（与行情/分析链路完全解耦）
- 安全：slug → 文件 的白名单映射在进程内构建，用户输入永不拼进文件路径；
        遍历只从固定的 courses/ docs/ 两棵子树向下走，且一律 follow_symlinks=False，
        符号链接文件直接跳过 —— 软链外指也读不到库目录以外的东西
- 性能：一趟 os.scandir 同时产出目录签名（路径 + mtime_ns + size）与文件清单，
        签名没变就用缓存里的索引与正文，请求不读任何正文；
        配图目录（images/ 等）不进内容索引，只当静态资源
- 内容边界：本库内容是第三方软件随附文档，仅限个人学习使用，不可再分发
        （见 data/library/README.md）

路由（路由函数自带 /api 前缀，与 webapp/server.py 风格一致）：
  GET /api/library        → 列表；?q=关键词 同时匹配标题与正文（支持中文）
  GET /api/library/{slug} → 单篇 markdown 正文；找不到 404 {"detail": "资料不存在"}

接线方式（由 server.py 一侧负责，本模块不改动他人文件）：
  from webapp import library
  app.include_router(library.router)

库目录默认 <项目根>/data/library，可用环境变量 STOCKFLOW_LIBRARY_DIR 覆盖（便于测试）。
"""

import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException

logger = logging.getLogger("stockflow")

# 项目根 = webapp/ 的上一级（与 webapp/main.py 里 mongod dbpath 的定位方式一致）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_ROOT = _PROJECT_ROOT / "data" / "library"
_SCAN_DIRS = ("courses", "docs")        # 只扫这两棵子树，库根的 README.md 不进索引
_SKIP_DIR_NAMES = {"images", "assets", "static"}   # 配图目录只当静态资源，不进内容索引
_NOT_FOUND = "资料不存在"               # 404 契约文案，前端依赖，勿改

router = APIRouter()

# 进程内缓存：resolved_root → {"sig": 目录签名, "entries": [条目]}
_CACHE: Dict[str, Dict[str, Any]] = {}
_LOCK = threading.RLock()

# 首个标题行（Markdown ATX），用于取条目显示名
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")


# ---------- 目录扫描 ----------

def _library_root(root: Optional[str] = None) -> Path:
    """解析资料库根目录：入参 > 环境变量 > 默认 <项目根>/data/library。"""
    if root:
        return Path(root).resolve()
    env = os.environ.get("STOCKFLOW_LIBRARY_DIR")
    return Path(env).resolve() if env else _DEFAULT_ROOT.resolve()


def _scan_md_files(root: Path) -> List[Tuple[Path, int, int]]:
    """一趟 scandir 收齐 (md 文件, mtime_ns, size)——签名与索引共用，不重复 stat。

    安全：只从固定的 courses/ docs/ 两棵子树向下走；文件与目录符号链接一律跳过
    （follow_symlinks=False），所以任何软链外指都读不到库外内容；配图目录不进索引。
    """
    out: List[Tuple[Path, int, int]] = []
    stack: List[Path] = [root / sub for sub in _SCAN_DIRS if (root / sub).is_dir()]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                children = list(it)
        except OSError:                   # 目录被删/无权限：跳过而不让接口 500
            logger.warning("资料库目录不可读，已跳过: %s", d)
            continue
        for de in children:
            try:
                if de.is_dir(follow_symlinks=False):
                    if de.name.lower() not in _SKIP_DIR_NAMES:   # 配图/静态目录不算资料
                        stack.append(Path(de.path))
                elif de.name.lower().endswith(".md"):
                    if de.is_symlink():                          # 挡符号链接逃逸出库目录
                        logger.warning("资料库跳过符号链接文件: %s", de.path)
                        continue
                    st = de.stat(follow_symlinks=False)
                    out.append((Path(de.path), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    out.sort(key=lambda t: str(t[0]).lower())
    return out


def _signature(scanned: List[Tuple[Path, int, int]]) -> Tuple:
    """目录签名：扫描结果本身就是签名（路径 + mtime_ns + size），零额外系统调用。"""
    return tuple((str(p), mtime, size) for p, mtime, size in scanned)


# ---------- 内容解析 ----------

def _read_text(path: Path) -> str:
    """读正文；第三方文档偶有异常字节，用 replace 兜底而不是让接口 500。"""
    return path.read_text(encoding="utf-8", errors="replace")


def _title_of(text: str, fallback: str) -> str:
    """取文内首个 Markdown 标题作显示名；无标题（或 YAML front matter 挡在前面）则退回文件名。"""
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == "---":       # 跳过 front matter
        for j in range(1, min(len(lines), 60)):
            if lines[j].strip() == "---":
                start = j + 1
                break
    for line in lines[start:start + 40]:
        m = _HEADING_RE.match(line)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return fallback


def _updated_of(mtime_ns: int) -> str:
    """mtime_ns → 本地可读串（复用扫描阶段已取到的 stat，不再二次系统调用）。"""
    return datetime.fromtimestamp(mtime_ns / 1_000_000_000).strftime("%Y-%m-%d %H:%M")


def _make_slug(stem: str, category: str, used: set) -> str:
    """由文件名生成 slug；跨分类重名时用「分类__文件名」消歧，保证唯一。"""
    if stem not in used:
        used.add(stem)
        return stem
    alt = f"{category.replace('/', '__')}__{stem}"
    if alt not in used:
        used.add(alt)
        return alt
    n = 2
    while f"{alt}-{n}" in used:
        n += 1
    used.add(f"{alt}-{n}")
    return f"{alt}-{n}"


def _build_index(root: Path, scanned: List[Tuple[Path, int, int]]) -> List[Dict[str, Any]]:
    """全量建索引（仅在目录签名变化时调用）：读正文 → 抽标题 → 建 slug 白名单。"""
    resolved_root = root.resolve()
    used: set = set()
    entries: List[Dict[str, Any]] = []
    for p, mtime_ns, _size in scanned:
        category = p.parent.relative_to(resolved_root).as_posix()
        text = _read_text(p)
        slug = _make_slug(p.stem, category, used)
        entries.append({
            "slug": slug,
            "title": _title_of(text, p.stem),
            "category": category,
            "chars": len(text),
            "updated": _updated_of(mtime_ns),
            "_text": text,          # 下划线开头：内部字段，不进响应
            "_hay": "",             # 搜索命中串，建完条目统一填（见下方）
            "_path": str(p),
        })
    for e in entries:               # 搜索用的小写命中串：建索引时算一次，别每请求重复 casefold
        e["_hay"] = (e["title"] + "\n" + e["_text"]).casefold()
    logger.info("资料库索引已重建: %s 篇（%s）", len(entries), root)
    return entries


def _get_index(root: Path) -> List[Dict[str, Any]]:
    """取索引：目录签名未变则直接命中进程内缓存（不读正文）。"""
    files = _scan_md_files(root)
    sig = _signature(files)
    with _LOCK:
        cached = _CACHE.get(str(root))
        if cached and cached["sig"] == sig:
            return cached["entries"]
        entries = _build_index(root, files)
        _CACHE[str(root)] = {"sig": sig, "entries": entries}
        return entries


# ---------- 对外纯函数 ----------

def _public(entry: Dict[str, Any]) -> Dict[str, Any]:
    """条目 → 列表响应项（严格契约字段，剥掉内部字段）。"""
    return {"slug": entry["slug"], "title": entry["title"], "category": entry["category"],
            "chars": entry["chars"], "updated": entry["updated"]}


def list_library(q: str = "", root: Optional[str] = None) -> Dict[str, Any]:
    """列表/搜索：返回 {"items", "total", "categories"}；q 非空时按标题与正文过滤（中文可搜）。"""
    entries = _get_index(_library_root(root))
    categories = sorted({e["category"] for e in entries})
    kw = (q or "").strip().casefold()
    if kw:
        items = [e for e in entries if kw in e["_hay"]]
    else:
        items = entries
    return {"items": [_public(e) for e in items], "total": len(items), "categories": categories}


def get_document(slug: str, root: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """取单篇：slug 走白名单映射（绝不拼路径），命中返回契约结构，未命中返回 None。"""
    if not slug:
        return None
    entries = _get_index(_library_root(root))
    for e in entries:
        if e["slug"] == slug:
            return {"slug": e["slug"], "title": e["title"], "category": e["category"],
                    "chars": e["chars"], "markdown": e["_text"]}
    return None


def reset_cache(root: Optional[str] = None) -> None:
    """清空进程内缓存（供测试与手工运维用；生产靠 mtime 签名自动失效）。"""
    with _LOCK:
        if root:
            _CACHE.pop(str(_library_root(root)), None)
        else:
            _CACHE.clear()


# ---------- 路由 ----------

@router.get("/api/library")
def api_library_list(q: str = ""):
    """资料库列表；?q= 关键词搜索（匹配标题与正文）。"""
    return list_library(q)


@router.get("/api/library/{slug:path}")
def api_library_detail(slug: str):
    """资料库单篇正文。

    用 {slug:path} 而非 {slug}：带 `/` 的穿越载荷（`../../x`、`..%2f..%2f`）也会进到本函数，
    从而统一拿到契约里的 404「资料不存在」，而不是路由不匹配时的通用 404。
    进到本函数后依旧只查 slug 白名单，路径段绝不参与拼路径。
    """
    doc = get_document(slug)
    if doc is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return doc
