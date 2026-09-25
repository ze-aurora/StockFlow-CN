"""原生选股器 GET /api/screen（免费替代第三方付费"选股助手"，基于东财全市场快照）。

接口契约（前端严格依赖，字段名与错误文案不许改）：
  GET /api/screen?token=&industry=&min_mv=&max_mv=&pe_min=&pe_max=&sort_by=&order=&limit=
  → {"total":int, "asof":"YYYY-MM-DD", "fresh":bool, "cached_at":ISO,
     "items":[{code,name,price,pct_chg,total_mv,circ_mv,pe,pb,
               turnover_rate,volume_ratio,industry}]}
- min_mv/max_mv 单位亿元（内部从东财"元"换算）；pe 可为负（亏损股），空值=不筛选。
- total = 命中筛选条件的行数（截断前）；items = 按 sort_by/order 排序后取前 limit 条。
- sort_by 白名单 pct_chg|price|total_mv|circ_mv|pe|pb|turnover_rate|volume_ratio
  （默认 pct_chg）；order desc|asc（默认 desc）；limit 默认 50 硬上限 300。
  非法参数 → 422 {"detail":"中文文案"}（前端直接展示 detail）。
- fresh=false 表示本次结果来自磁盘快照缓存（SNAPSHOT_TTL=300s 实时口径，后台刷新）；
  cached_at 为快照抓取时刻。
- 行情失败 → 502 固定文案「行情获取失败，请稍后重试」，异常原文只进脱敏日志。
- token 校验复用 webapp.server._existing_session（同 scheduler._check_token，无效 404）。

行业口径：items.industry 与 industry= 参数优先用申万一级（如"医药生物"，
akshare sw_index_first_info + index_component_sw，按代码 join，缓存 24h），
申万未覆盖的股票（北交所等）回退东财行业字段 f100；industry= 子串同时匹配两者。

数据源说明（本机实测）：akshare stock_zh_a_spot_em 走 https://82.push2.eastmoney.com，
本机代理与直连的 443 均被东财侧掐断（RemoteDisconnected），但 80 端口 http 同接口可用；
故主路径为直连 clist http 分页（与 webapp/server.py _zt_pool 同一先例），并多取
f100（行业）/f124（行情时间戳）两列；akshare 原函数仅作最后兜底，中间还有新浪
分页备源。clist 并发过大会把出口 IP 打进东财黑名单（实测发生），故 2 路+页间
节流；快照磁盘缓存 300s。

接线（main.py，一行）：
    from webapp import screen
    web.include_router(screen.router)
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, HTTPException

logger = logging.getLogger("stockflow")

router = APIRouter()

SORT_FIELDS = ("pct_chg", "price", "total_mv", "circ_mv", "pe", "pb",
               "turnover_rate", "volume_ratio")
LIMIT_DEFAULT = 50
LIMIT_MAX = 300
SNAPSHOT_TTL = 300            # 视为"够新"的秒数；超过则回源旧快照 + 后台刷新
SNAPSHOT_KEEP = 12 * 3600     # 旧快照最多留多久（磁盘），防限流：绝不每次都阻塞拉几十页
SW_MAP_TTL = 24 * 3600        # 申万行业映射变动极低频
_DATA_ERR = "行情获取失败，请稍后重试"
_SNAP_KEY = "screen:spot_snapshot"
_SW_KEY = "screen:sw_l1_map"
_refresh_lock = threading.Lock()
_refreshing = False

# 东财 clist：82.push2 的 https 在本机被掐，直连 http 实测可用；多镜像轮询防单点/限流
_EM_HOSTS = ("82.push2.eastmoney.com", "push2.eastmoney.com",
             "17.push2.eastmoney.com", "push2delay.eastmoney.com")
_EM_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"   # 沪深主板+创业板+科创板+北证
_EM_FIELDS = "f2,f3,f8,f9,f10,f12,f14,f20,f21,f23,f100,f124"
_EM_UT = "bd1d9ddb04089700cf9c27f6f7426281"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _check_token(token: str) -> dict:
    from webapp import server
    return server._existing_session(token)


def _num(v) -> Optional[float]:
    """东财快照里的数值：停牌/'-'/缺列一律 None，绝不抛。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f    # NaN → None


def _parse_em_row(r: dict) -> Optional[dict]:
    """clist 原始行（f 码）→ 我方字段；市值 元→亿元；缺代码视为脏行丢弃。"""
    code = str(r.get("f12") or "").strip()
    if len(code) != 6 or not code.isdigit():
        return None
    ts = _num(r.get("f124"))
    mv = _num(r.get("f20"))
    cmv = _num(r.get("f21"))
    ind = str(r.get("f100") or "").strip()
    return {
        "code": code, "name": str(r.get("f14") or "").strip(),
        "price": _num(r.get("f2")), "pct_chg": _num(r.get("f3")),
        "turnover_rate": _num(r.get("f8")), "pe": _num(r.get("f9")),
        "volume_ratio": _num(r.get("f10")),
        "total_mv": None if mv is None else round(mv / 1e8, 2),
        "circ_mv": None if cmv is None else round(cmv / 1e8, 2),
        "pb": _num(r.get("f23")),
        "industry": None if not ind else ind,        # 东财行业（申万 join 后覆盖）
        "ts": None if ts is None else int(ts),
    }


# akshare stock_zh_a_spot_em 中文列 → 我方字段（列名随版本漂移，缺列置 None 降级）
_AK_COLS = {"代码": "code", "名称": "name", "最新价": "price", "涨跌幅": "pct_chg",
            "换手率": "turnover_rate", "市盈率-动态": "pe", "量比": "volume_ratio",
            "总市值": "total_mv", "流通市值": "circ_mv", "市净率": "pb"}


def _rows_from_akshare() -> Optional[tuple[list, Optional[str]]]:
    import akshare as ak
    df = ak.stock_zh_a_spot_em()
    if df is None or df.empty:
        return None
    rows = []
    for raw in df.to_dict("records"):
        code = str(raw.get("代码") or "").strip()
        if len(code) != 6 or not code.isdigit():
            continue
        mv = _num(raw.get("总市值"))
        cmv = _num(raw.get("流通市值"))
        rows.append({
            "code": code, "name": str(raw.get("名称") or "").strip(),
            "price": _num(raw.get("最新价")), "pct_chg": _num(raw.get("涨跌幅")),
            "turnover_rate": _num(raw.get("换手率")), "pe": _num(raw.get("市盈率-动态")),
            "volume_ratio": _num(raw.get("量比")),
            "total_mv": None if mv is None else round(mv / 1e8, 2),
            "circ_mv": None if cmv is None else round(cmv / 1e8, 2),
            "pb": _num(raw.get("市净率")), "industry": None, "ts": None})
    return (rows, None) if rows else None


def _fetch_em_page(pn: int) -> tuple[list, int]:
    """取一页 clist → (diff 行, 全市场总数)；镜像主机轮询 + 单页重试 2 次。"""
    import time
    import requests
    params = {"pn": str(pn), "pz": "100", "po": "1", "np": "1", "ut": _EM_UT,
              "fltt": "2", "invt": "2", "fid": "f12", "fs": _EM_FS,
              "fields": _EM_FIELDS}
    last_err = None
    for attempt in range(2):
        for host in _EM_HOSTS:
            try:
                r = requests.get(f"http://{host}/api/qt/clist/get", params=params,
                                 headers=_UA, timeout=8)
                r.raise_for_status()
                data = (r.json() or {}).get("data") or {}
                return data.get("diff") or [], int(data.get("total") or 0)
            except Exception as e:
                last_err = e
        if attempt == 0:
            time.sleep(1)   # 全镜像失败退避一次再试
    raise RuntimeError(f"clist 第 {pn} 页失败: {last_err}")


def _rows_from_http() -> Optional[tuple[list, Optional[str]]]:
    """直连东财 clist（http）：先取 1 页拿 total，再 2 路慢速分页。

    实测 8 路并发 × 60 页会触发东财 clist 的 IP 限流（连 80/http 都回空 502，
    冷却可达小时级）；宁可冷启动慢几秒，不能把她 IP 打进黑名单。
    """
    import math
    import time
    from concurrent.futures import ThreadPoolExecutor
    first, total = _fetch_em_page(1)
    if not first:
        return None
    pages = [first]
    n_pages = min(math.ceil(total / 100) if total else 1, 120)   # 上限防脏 total
    if n_pages > 1:
        def slow(pn: int):
            time.sleep(0.1)                        # 页间节流，冷启动约 10-15s
            return _fetch_em_page(pn)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pages.extend(diff for diff, _ in
                         pool.map(slow, range(2, n_pages + 1)) if diff)
    rows, ts_max, seen = [], None, set()
    for pg in pages:
        for raw in pg:
            row = _parse_em_row(raw)
            if row is None or row["code"] in seen:
                continue
            seen.add(row["code"])
            if row["ts"]:
                ts_max = max(ts_max or row["ts"], row["ts"])
            rows.append(row)
    asof = (datetime.fromtimestamp(ts_max).date().isoformat() if ts_max
            else date.today().isoformat())
    return (rows, asof) if rows else None


_SINA_HQ = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"


def _sina_page(pn: int) -> list:
    import requests
    try:
        r = requests.get(_SINA_HQ, params={
            "page": str(pn), "num": "100", "sort": "symbol", "asc": "1", "node": "hs_a"},
            headers={"Referer": "https://finance.sina.com.cn/", **_UA}, timeout=10)
        r.raise_for_status()
        js = r.json()
        return js if isinstance(js, list) else []
    except Exception:
        return []      # 空页时 sina 返回非法 JSON，视为到底


def _rows_from_sina() -> Optional[tuple[list, Optional[str]]]:
    """新浪沪深A股列表分页（东财被限流时的备源；无量比/行业，行业靠申万 join 补）。"""
    rows, seen = [], set()
    for pn in range(1, 80):
        page = _sina_page(pn)
        if not page:
            break
        for raw in page:
            code = str(raw.get("code") or "").zfill(6)
            if len(code) != 6 or not code.isdigit() or code in seen:
                continue
            seen.add(code)
            mk, nmc = _num(raw.get("mktcap")), _num(raw.get("nmc"))   # 单位：万元
            rows.append({
                "code": code, "name": str(raw.get("name") or ""),
                "price": _num(raw.get("trade")), "pct_chg": _num(raw.get("changepercent")),
                "turnover_rate": _num(raw.get("turnoverratio")),
                "pe": _num(raw.get("per")), "volume_ratio": None,
                "total_mv": None if mk is None else round(mk / 1e4, 2),    # 万元→亿元
                "circ_mv": None if nmc is None else round(nmc / 1e4, 2),
                "pb": _num(raw.get("pb")), "industry": None, "ts": None})
    return (rows, date.today().isoformat()) if rows else None


def _fetch_spot_rows() -> tuple[list, Optional[str]]:
    """全市场快照行（市值已换算亿元）。

    本机实测东财 https（akshare 硬编码）被掐、http 可达 → 主路径 http clist；
    失败依次降级 新浪分页 → akshare；全挂/空 → 抛 RuntimeError（端点转 502）。
    """
    from webapp import server
    for name, fn in (("http-clist", _rows_from_http),
                     ("sina", _rows_from_sina),
                     ("akshare", _rows_from_akshare)):
        try:
            out = fn()
            if out:
                return out
        except Exception as e:
            logger.warning("spot %s 路径失败: %s", name, server._scrub(str(e)))
    raise RuntimeError("spot 快照获取失败/为空")


def _fetch_sw_map() -> dict:
    """申万一级 行业代码→名称 + 逐行业成分 → {股票代码: 申万一级名}；单行业失败跳过。"""
    import akshare as ak
    from concurrent.futures import ThreadPoolExecutor
    info = ak.sw_index_first_info()
    names = {str(r["行业代码"]).split(".")[0]: str(r["行业名称"])
             for _, r in info.iterrows()}
    if not names:
        return {}

    def one(code: str) -> dict:
        import time
        time.sleep(0.3)          # 每条请求前错峰：并发 2 路仍可能触发上游限流
        try:
            comp = ak.index_component_sw(symbol=code)
            return {str(c).strip().zfill(6): names[code] for c in comp["证券代码"]}
        except Exception:
            return {}

    # 2 并发 + 错峰：8 并发打行情接口会把本机 IP 临时打进黑名单（本机实测踩过）
    out: dict = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for part in pool.map(one, list(names)):
            out.update(part)
    return out


def _get_sw_map() -> dict:
    """申万映射（磁盘缓存 24h；拉取失败返回 {} 降级用东财行业，不缓存失败）。"""
    from stockflow.dataflows.cache import get_cache
    from webapp import server
    cache = get_cache()
    hit = cache.get(_SW_KEY)
    if hit is not None:
        return hit
    try:
        m = _fetch_sw_map()
    except Exception as e:
        logger.warning("申万行业映射获取失败（降级东财行业）: %s", server._scrub(str(e)))
        return {}
    if m:
        cache.set(_SW_KEY, m, expire=SW_MAP_TTL)
    return m


def _build_snapshot() -> tuple[list, str, str]:
    """拉全市场 + 补申万行业 + 落盘。返回 (rows, asof, cached_at)。"""
    from stockflow.dataflows.cache import get_cache
    rows, asof = _fetch_spot_rows()
    if not rows:
        raise RuntimeError("spot 快照为空")
    sw = _get_sw_map()
    for r in rows:
        r["industry_em"] = r["industry"]   # 东财行业留底：申万名覆盖后仍可子串匹配
        r["industry"] = sw.get(r["code"]) or r["industry"]
    asof = asof or date.today().isoformat()
    cached_at = datetime.now().isoformat(timespec="seconds")
    get_cache().set(_SNAP_KEY, {"rows": rows, "asof": asof, "cached_at": cached_at},
                    expire=SNAPSHOT_KEEP)
    return rows, asof, cached_at


def _refresh_in_background() -> None:
    """同一时刻只允许一条刷新线程；失败只记日志，旧快照继续用。"""
    global _refreshing
    from webapp import server
    with _refresh_lock:
        if _refreshing:
            return
        _refreshing = True

    def worker():
        global _refreshing
        try:
            _build_snapshot()
        except Exception as e:
            logger.warning("选股快照后台刷新失败（继续用旧快照）: %s",
                           server._scrub(str(e)))
        finally:
            with _refresh_lock:
                _refreshing = False
    threading.Thread(target=worker, name="screen-refresh", daemon=True).start()


def _get_snapshot() -> tuple[list, str, str, bool]:
    """返回 (rows, asof, cached_at, fresh)。只有冷启动才阻塞拉全市场（几十页，
    实测最慢 >150s）；快照过了 SNAPSHOT_TTL 就先回旧数据、另起线程刷新：
    既不让她每 5 分钟卡一次，也避免反复打东财接口触发限流。失败抛异常。"""
    from stockflow.dataflows.cache import get_cache
    hit = get_cache().get(_SNAP_KEY)
    if hit is not None:
        rows, asof, cached_at = hit["rows"], hit["asof"], hit["cached_at"]
        try:
            stale = (datetime.now() - datetime.fromisoformat(cached_at)
                     ).total_seconds() > SNAPSHOT_TTL
        except ValueError:
            stale = True
        if stale:
            _refresh_in_background()
        return rows, asof, cached_at, False
    rows, asof, cached_at = _build_snapshot()
    return rows, asof, cached_at, True


def _fnum_param(v: str, label: str) -> Optional[float]:
    s = (v or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        raise HTTPException(422, f"{label}必须是数字（单位亿元/倍市盈率），收到「{s}」")


def _limit_param(v: str) -> int:
    s = (v or "").strip()
    if not s:
        return LIMIT_DEFAULT
    try:
        n = int(s)
    except ValueError:
        raise HTTPException(422, f"返回数量必须是整数，收到「{s}」")
    if n < 1 or n > LIMIT_MAX:
        raise HTTPException(422, f"返回数量须在 1 到 {LIMIT_MAX} 之间，收到 {n}")
    return n


def _round(v):
    return None if v is None else round(float(v), 3)


@router.get("/api/screen")
def screen(token: str = "", industry: str = "", min_mv: str = "", max_mv: str = "",
           pe_min: str = "", pe_max: str = "", sort_by: str = "", order: str = "",
           limit: str = ""):
    _check_token(token)
    sb = (sort_by or "").strip() or "pct_chg"
    if sb not in SORT_FIELDS:
        raise HTTPException(422, "排序字段不支持，可选：" + "、".join(SORT_FIELDS))
    od = (order or "").strip() or "desc"
    if od not in ("desc", "asc"):
        raise HTTPException(422, "排序方向只支持 desc（从高到低）或 asc（从低到高）")
    n = _limit_param(limit)
    lo_mv, hi_mv = _fnum_param(min_mv, "最小市值"), _fnum_param(max_mv, "最大市值")
    lo_pe, hi_pe = _fnum_param(pe_min, "最小市盈率"), _fnum_param(pe_max, "最大市盈率")
    ind_q = (industry or "").strip()

    try:
        rows, asof, cached_at, fresh = _get_snapshot()
    except Exception as e:
        from webapp import server
        logger.warning("screen 快照失败: %s", server._scrub(str(e)))
        raise HTTPException(502, _DATA_ERR)

    hit = []
    for r in rows:
        if ind_q and ind_q not in (r.get("industry") or "") \
                and ind_q not in (r.get("industry_em") or ""):
            continue
        if lo_mv is not None and (r["total_mv"] is None or r["total_mv"] < lo_mv):
            continue
        if hi_mv is not None and (r["total_mv"] is None or r["total_mv"] > hi_mv):
            continue
        if (lo_pe is not None or hi_pe is not None) and r["pe"] is None:
            continue
        if lo_pe is not None and r["pe"] < lo_pe:
            continue
        if hi_pe is not None and r["pe"] > hi_pe:
            continue
        hit.append(r)

    desc = od == "desc"
    hit.sort(key=lambda r: (r.get(sb) is None,
                            -(r.get(sb) or 0) if desc else (r.get(sb) or 0)))
    items = [{
        "code": r["code"], "name": r["name"], "price": _round(r["price"]),
        "pct_chg": _round(r["pct_chg"]), "total_mv": _round(r["total_mv"]),
        "circ_mv": _round(r["circ_mv"]), "pe": _round(r["pe"]), "pb": _round(r["pb"]),
        "turnover_rate": _round(r["turnover_rate"]),
        "volume_ratio": _round(r["volume_ratio"]), "industry": r.get("industry"),
    } for r in hit[:n]]
    return {"total": len(hit), "asof": asof, "fresh": fresh,
            "cached_at": cached_at, "items": items}
