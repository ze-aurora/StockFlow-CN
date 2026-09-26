"""StockFlow-CN Web 入口：API + 前端单页托管（一个进程搞定）。

启动：py -m uvicorn webapp.main:web --host 0.0.0.0 --port 8823

MongoDB 持久化（会话/历史/自选/模拟盘重启不丢）：
- 按需拉起 mongod：127.0.0.1:27017 已有实例则直接复用（关停不杀）；
  否则以普通子进程启动（dbpath=data/mongo，绝不碰 Windows 服务），退出时 taskkill 树杀。
- mongod 拉不起 / pymongo 缺失 → 只记一条脱敏日志，后端照常纯内存模式运行
  （启动卡死等待是致命 bug）。mongod 路径可用环境变量 STOCKFLOW_MONGOD 覆盖。
- LLM key 不落盘：storage 落库前整个剔除 llm 字段，重启后须重新输入（有意为之）。
"""

import logging
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

sys.path.insert(0, str(Path(__file__).parent.parent))

_MONGOD_DEFAULT = r"D:\MongoDB\bin\mongod.exe"
_MONGO_URI = "mongodb://127.0.0.1:27017/"
_MONGO_PORT_WAIT_S = 20.0
logger = logging.getLogger("stockflow")

# api_app 导入后 _SESSIONS 才存在；lifespan 里经 server 模块引用同一对象
from webapp import storage
from webapp.server import _SESSIONS, _LOCK


def _spawn_mongod() -> subprocess.Popen:
    dbpath = Path(__file__).parent.parent / "data" / "mongo"
    dbpath.mkdir(parents=True, exist_ok=True)
    exe = os.environ.get("STOCKFLOW_MONGOD", _MONGOD_DEFAULT)
    return subprocess.Popen(
        [exe, "--dbpath", str(dbpath), "--bind_ip", "127.0.0.1",
         "--port", "27017",
         "--logpath", str(dbpath / "mongod.log"), "--logappend"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=0x08000000)   # CREATE_NO_WINDOW


@asynccontextmanager
async def lifespan(web: FastAPI):
    mongod_proc = None
    try:
        # 已有实例 → 直接复用（关停时绝不杀它）
        if storage.ping(_MONGO_URI, timeout_ms=2000):
            logger.info("检测到已运行的 MongoDB(127.0.0.1:27017)，直接复用")
        elif Path(os.environ.get("STOCKFLOW_MONGOD", _MONGOD_DEFAULT)).exists():
            try:
                mongod_proc = _spawn_mongod()
            except Exception as e:
                logger.warning("mongod 启动失败，纯内存模式运行: %r", e)
        else:
            logger.warning("找不到 mongod（%s），纯内存模式运行",
                           os.environ.get("STOCKFLOW_MONGOD", _MONGOD_DEFAULT))
        # 就绪轮询：仅当本进程已拉起 mongod 才等它（0.5s 间隔，上限 20s）；
        # mongod 没起/不存在时绝不空等 20s——直接一次 connect()（失败即降级）。
        if mongod_proc is not None:
            deadline = time.monotonic() + _MONGO_PORT_WAIT_S
            while time.monotonic() < deadline:
                if storage.ping(_MONGO_URI, timeout_ms=1000):
                    break
                if mongod_proc.poll() is not None:
                    break   # mongod 进程已退出，不再空等
                time.sleep(0.5)
        if storage.connect():
            # 恢复持久化会话进内存热缓存（llm 一律 None：key 不落盘，须重新输入）
            restored = storage.load_all_sessions()
            if restored:
                with _LOCK:
                    for tok, doc in restored.items():
                        _SESSIONS.setdefault(tok, doc)
                logger.info("已从 MongoDB 恢复 %s 个会话", len(restored))
    except Exception as e:
        logger.warning("MongoDB 初始化异常，纯内存模式运行: %r", e)
        mongod_proc = None   # 异常路径不掌握进程句柄 → 关停不杀（宁漏勿误杀）
    # 调度线程寄生在本进程内（不注册 Windows 计划任务、不另起进程，
    # 否则与启动器的 Job Object / 「点停止就真停」语义打架）
    try:
        from webapp import scheduler
        scheduler.start_scheduler()
    except Exception as e:
        logger.warning("定时调度启动失败，不影响其余功能: %r", e)
    try:
        yield
    finally:
        try:
            from webapp import scheduler
            scheduler.stop_scheduler()
        except Exception:
            pass
        try:
            storage.close()
        finally:
            if mongod_proc is not None and mongod_proc.poll() is None:
                # 本进程拉起的 mongod 才树杀（复用的实例不动）；先关 MongoClient 连接
                subprocess.run(["taskkill", "/PID", str(mongod_proc.pid), "/T", "/F"],
                              capture_output=True, creationflags=0x08000000)


web = FastAPI(title="StockFlow-CN Web", lifespan=lifespan)
web.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])

# API 路由在 server.py 里已带 /api 前缀，这里无前缀引入即可
# （勿用 mount：它会给子应用路由再加一层前缀导致 /api/api/*）
from webapp.server import app as api_app
web.include_router(api_app.router)

# 资料库、定时任务、选股、用户偏好、链路追踪、运维（缓存/日志）的 router
# 自带 /api 前缀（同样勿 mount）
from webapp import library, scheduler, screen, prefs, trace, ops
web.include_router(library.router)
web.include_router(scheduler.router)
web.include_router(screen.router)
web.include_router(prefs.router)
web.include_router(trace.router)
web.include_router(ops.router)

_INDEX_HTML = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


@web.get("/", response_class=HTMLResponse)
def index():
    return _INDEX_HTML


@web.get("/health")
def health():
    return {"ok": True}
