#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LAN Print Center — 独立运行的浏览器打印中心（无外部 app 依赖）。

启动：
    pip install fastapi uvicorn pycups pymupdf pillow python-multipart
    python3 server.py            # 默认 0.0.0.0:8082

环境变量见 .env.example。所有路径均可通过环境变量覆盖。
"""
import os
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
APP_TITLE = os.environ.get('PRINT_CENTER_TITLE', 'LAN Print Center')

import printing  # noqa: E402  (路由注册在 printing.router)

app = FastAPI(title=APP_TITLE)
app.include_router(printing.router)
app.mount('/static', StaticFiles(directory=str(BASE / 'static')), name='static')


@app.get('/', response_class=HTMLResponse)
async def index():
    return FileResponse(str(BASE / 'index.html'))


@app.get('/printing', response_class=HTMLResponse)
async def printing_alias():
    """兼容旧地址 /printing。"""
    return FileResponse(str(BASE / 'index.html'))


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content={'detail': str(exc)})


if __name__ == '__main__':
    uvicorn.run(app, host=os.environ.get('BIND_HOST', '0.0.0.0'),
                port=int(os.environ.get('BIND_PORT', '8082')))
