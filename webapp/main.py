"""StockFlow-CN Web 入口：API + 前端单页托管（一个进程搞定）。

启动：py -m uvicorn webapp.main:web --host 0.0.0.0 --port 8823
"""

import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

sys.path.insert(0, str(Path(__file__).parent.parent))

web = FastAPI(title="StockFlow-CN Web")
web.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])

# API 路由在 server.py 里已带 /api 前缀，这里无前缀引入即可
# （勿用 mount：它会给子应用路由再加一层前缀导致 /api/api/*）
from webapp.server import app as api_app
web.include_router(api_app.router)

_INDEX_HTML = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


@web.get("/", response_class=HTMLResponse)
def index():
    return _INDEX_HTML


@web.get("/health")
def health():
    return {"ok": True}
