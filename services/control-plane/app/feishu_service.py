"""Dedicated intake-only service sharing the schema3 task fact store."""
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .feishu_route import register
from . import product_runtime

@asynccontextmanager
async def lifespan(app):
    cfg=json.loads(Path(os.environ.get('FDE_RUNTIME_FILE','/run/secrets/runtime.json')).read_text())
    if cfg.get('db_user')!='fde_feishu_intake':raise RuntimeError('Dedicated intake database role required')
    app.state.settings=cfg
    with ConnectionPool('',kwargs=dict(host=cfg['db_host'],dbname=cfg['db_name'],
            user=cfg['db_user'],password=cfg['db_password'],row_factory=dict_row,connect_timeout=5),
            min_size=1,max_size=5,timeout=8) as pool:
        app.state.pool=pool
        with pool.connection() as conn:
            if conn.execute('SELECT version FROM feishu_schema_versions ORDER BY version').fetchall()!=[{'version':1}]:
                raise RuntimeError('Unexpected intake component schema')
        yield

app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

@app.middleware('http')
async def boundary(request: Request,call_next):
    allowed = {'127.0.0.1:18092', 'host.example.local:18092', '127.0.0.1:8000', 'testserver'}
    if product_runtime.enabled():
        allowed.add('fde-feishu-intake:8000')
        allowed.add('127.0.0.1:' + os.getenv('FDE_FEISHU_PORT', '18092'))
        app.state.settings = product_runtime.read_role("feishu")
    if request.headers.get('host','') not in allowed:
        return JSONResponse({'detail':'Host not allowed'},status_code=400)
    response=await call_next(request)
    response.headers['Cache-Control']='no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    return response

def git_request(method,path,token=None,data=None):
    try:
        with httpx.Client(timeout=8,follow_redirects=False,trust_env=False) as client:
            response=client.request(method,app.state.settings['gitlab_internal']+path,
                headers={'Authorization':'Bearer '+token})
        if response.status_code in (401,403,404):raise HTTPException(403,'GitLab identity denied')
        if response.status_code!=200:raise HTTPException(503,'GitLab unavailable')
        return response.json()
    except (httpx.RequestError,ValueError):raise HTTPException(503,'GitLab unavailable') from None

@app.get('/health')
def health():
    with app.state.pool.connection() as conn:conn.execute('SELECT 1')
    return dict(status='ok',mode='intake-only',worker_enabled=False,external_execution=False)

register(app,git_request)
