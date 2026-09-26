"""用户偏好存储 + 模拟盘交易费率（配套前端设置页）。

设计约束：
- 偏好是**键值宽松透传**：后端只负责存/取 data/prefs.json，绝不解释内容、绝不校验
  业务字段（前端加新设置项不需要改后端）。唯一硬约束是可 JSON 序列化 + 体积上限。
- 坏文件不当错处理：prefs.json 损坏/不可读 → 视作空 dict 并记一条脱敏日志，
  接口照常 200，绝不 500、绝不覆盖写回把好数据带没了（写回只发生在 POST）。
- 写入原子：tmp + os.replace，绝不留半截 JSON（沿用 server.py 报告落盘的做法）。
- 费率为纯函数（resolve_rates/calc_fees），不在取数路径里读盘，由调用方把
  解析结果传进去——便于单测且不隐藏副作用。

接口契约（前端严格依赖；token 走 query 参数，鉴权与 scheduler 路由同用
webapp.server._existing_session）：
  GET  /api/prefs?token=          → {"prefs": {...}}                全量偏好
  POST /api/prefs?token=          body {...顶层键值...} 或 {"prefs": {...}}
                                  → {"ok": true, "prefs": {...合并后全量...}}
  别名（等价，防前端拼错）：GET/POST /api/prefs/{token}
合并语义：**顶层键整体替换**（嵌套对象不深合并）；POST 传 null 值即删除该键。
费率字段约定（放在 prefs 的 "fees" 键下，全部可选，缺省用 DEFAULT_FEES）：
  fees.commission_rate   佣金费率（双向，如 0.00025 = 万分之 2.5）
  fees.min_commission    单笔最低佣金（元，默认 5.0）
  fees.stamp_duty_rate   印花税费率（仅卖出，默认 0.0005 = 万分之 5）
  fees.transfer_fee_rate 过户费费率（双向，默认 0.00001 = 十万分之 1）

接线（main.py）：web.include_router(prefs.router)
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

logger = logging.getLogger("stockflow")

router = APIRouter()

_ROOT = Path(__file__).resolve().parent.parent
_PREFS_PATH: Optional[Path] = None        # 测试可 set_prefs_path() 指到 tmp
_LOCK = threading.RLock()

PREFS_MAX_BYTES = 128 * 1024              # 偏好文件上限 128KB（防前端把行情塞进来）

# ---------- 费率默认值（A 股公开标准口径） ----------
DEFAULT_FEES = {
    "commission_rate": 0.00025,      # 佣金 万分之 2.5，买卖双向
    "min_commission": 5.0,           # 单笔最低佣金 5 元
    "stamp_duty_rate": 0.0005,       # 印花税 万分之 5，仅卖出
    "transfer_fee_rate": 0.00001,    # 过户费 十万分之 1，双向
}
_FEE_FIELDS = tuple(DEFAULT_FEES.keys())


def set_prefs_path(path) -> None:
    """覆盖偏好文件路径（测试注入 tmp_path 用）。"""
    global _PREFS_PATH
    _PREFS_PATH = Path(path) if path else None


def _prefs_path() -> Path:
    if _PREFS_PATH is not None:
        return _PREFS_PATH
    env = (os.environ.get("SF_PREFS_PATH") or "").strip()
    if env:
        return Path(env)
    return _ROOT / "data" / "prefs.json"


def _read_prefs() -> dict:
    """读偏好；不存在/损坏/结构非 object 一律空 dict（不抛、不改盘）。"""
    path = _prefs_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        logger.warning("偏好文件读取失败，按空偏好处理: %s", e)
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("偏好文件 JSON 损坏，按空偏好处理（不覆盖写回）")
        return {}
    return data if isinstance(data, dict) else {}


def _write_prefs(data: dict) -> None:
    """原子写偏好（tmp + os.replace）。失败抛 HTTPException 由调用方回 500。"""
    path = _prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    if len(payload.encode("utf-8")) > PREFS_MAX_BYTES:
        raise HTTPException(422, f"偏好内容超过 {PREFS_MAX_BYTES // 1024}KB 上限，"
                                 "请勿把行情/报告类数据存进偏好")
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        logger.warning("偏好写入失败: %s", e)
        raise HTTPException(500, "偏好保存失败（磁盘写入异常），本次未改动已存内容")


def get_prefs() -> dict:
    """供其它模块（模拟盘费率等）读取当前偏好。"""
    with _LOCK:
        return _read_prefs()


def merge_prefs(patch: dict) -> dict:
    """顶层键整体替换合并；值为 None 视为删除该键。返回合并后的全量。"""
    with _LOCK:
        data = _read_prefs()
        for k, v in patch.items():
            if v is None:
                data.pop(str(k), None)
            else:
                data[str(k)] = v
        _write_prefs(data)
        return data


# ---------- 费率解析与计算（纯函数） ----------

def resolve_rates(prefs: Optional[dict] = None) -> dict:
    """偏好 → 实际生效费率。

    只接受数字（含 int/float 字符串），非法值/负值/超 5% 的离谱值一律忽略并回落默认，
    以免前端填错把模拟盘盈亏算成负数。返回体带每项来源（prefs/default），
    供 run 结果如实回传"实际使用的费率"。
    """
    raw = (prefs or {}).get("fees") if isinstance((prefs or {}).get("fees"), dict) else {}
    out, sources = {}, {}
    for field in _FEE_FIELDS:
        value = raw.get(field)
        parsed = None
        if isinstance(value, bool):
            parsed = None
        elif isinstance(value, (int, float)):
            parsed = float(value)
        elif isinstance(value, str):
            try:
                parsed = float(value.strip())
            except ValueError:
                parsed = None
        if parsed is None or parsed < 0:
            out[field] = DEFAULT_FEES[field]
            sources[field] = "default"
        elif field == "min_commission":
            if parsed > 10000:
                out[field] = DEFAULT_FEES[field]
                sources[field] = "default"
            else:
                out[field] = round(parsed, 2)
                sources[field] = "prefs"
        else:
            if parsed > 0.05:               # 单笔费率 >5% 视为填错
                out[field] = DEFAULT_FEES[field]
                sources[field] = "default"
            else:
                out[field] = round(parsed, 8)
                sources[field] = "prefs"
    out["sources"] = sources
    return out


def calc_fees(side: str, gross: float, rates: dict) -> dict:
    """按成交额算各项费用（side: buy/sell；gross = 价 × 量）。

    佣金：双向，且不低于 min_commission（gross>0 时才收，零成交不收）。
    印花税：仅卖出。过户费：双向。
    """
    gross = max(0.0, float(gross))
    commission = 0.0
    if gross > 0:
        commission = max(gross * rates["commission_rate"], rates["min_commission"])
    stamp = gross * rates["stamp_duty_rate"] if (side == "sell" and gross > 0) else 0.0
    transfer = gross * rates["transfer_fee_rate"]
    total = commission + stamp + transfer
    return {"commission": round(commission, 2), "stamp_duty": round(stamp, 2),
            "transfer_fee": round(transfer, 2), "total": round(total, 2)}


# ---------- 路由 ----------

def _check_token(token: str) -> None:
    from webapp import server
    server._existing_session(token)


def _token_of(token: Optional[str], request: Request) -> str:
    tok = token if token is not None else request.query_params.get("token", "")
    if not tok:
        raise HTTPException(422, "缺少 token 参数")
    _check_token(tok)
    return tok


@router.get("/api/prefs")
def prefs_read(token: Optional[str] = None, request: Request = None):
    _token_of(token, request)
    return {"prefs": get_prefs()}


@router.post("/api/prefs")
async def prefs_write(token: Optional[str] = None, request: Request = None):
    _token_of(token, request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "请求体必须是 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(422, "请求体必须是 JSON 对象（键值对）")
    patch = body["prefs"] if isinstance(body.get("prefs"), dict) else body
    merged = merge_prefs(patch)
    return {"ok": True, "prefs": merged}


# 别名路径（前端两处写法都能命中，语义与上面完全一致）

@router.get("/api/prefs/{token}")
def prefs_read_alias(token: str):
    _check_token(token)
    return {"prefs": get_prefs()}


@router.post("/api/prefs/{token}")
async def prefs_write_alias(token: str, request: Request):
    _check_token(token)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "请求体必须是 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(422, "请求体必须是 JSON 对象（键值对）")
    patch = body["prefs"] if isinstance(body.get("prefs"), dict) else body
    merged = merge_prefs(patch)
    return {"ok": True, "prefs": merged}
