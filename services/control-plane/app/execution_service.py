"""Temporary operator-only worker gateway. No preview/OAuth/task-create routes."""
import json
import os
import secrets
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
import httpx

from . import main as api


@asynccontextmanager
async def lifespan(app):
    cfg=json.loads(Path(os.environ.get('FDE_RUNTIME_FILE','/run/secrets/runtime.json')).read_text())
    if cfg.get('db_name') != 'fde_control' or cfg.get('db_user') != 'fde_execution':
        raise RuntimeError('Dedicated production execution role required')
    with ConnectionPool('',kwargs=dict(host=cfg['db_host'],dbname=cfg['db_name'],user=cfg['db_user'],
            password=cfg['db_password'],row_factory=dict_row,connect_timeout=5),min_size=1,max_size=4,timeout=8) as pool:
        with pool.connection() as conn:
            if conn.execute('SELECT version FROM execution_component_versions ORDER BY version').fetchall()!=[{'version':1}]:
                raise RuntimeError('Execution component not installed')
        app.state.pool=api.app.state.pool=pool
        app.state.settings=api.app.state.settings=cfg
        yield


app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
app.router.routes.extend(r for r in api.app.routes if r.path.startswith(('/internal/worker/','/internal/supervisor/')))


@app.middleware('http')
async def boundary(request: Request,call_next):
    if request.headers.get('host') not in ('127.0.0.1:18093','127.0.0.1:18090','localhost:8000'):
        return JSONResponse({'detail':'Host not allowed'},status_code=400)
    if request.url.path.startswith('/internal/'):
        cfg=app.state.settings
        from .supervisor_capability import rpc_credential
        import base64
        if request.url.path.startswith('/internal/worker/'):
            wid=request.headers.get('x-fde-worker-id','')
            expected=cfg['worker_tokens'].get(wid,'')
            authenticated=bool(expected) and secrets.compare_digest(expected,request.headers.get('x-fde-worker-auth',''))
        else:
            expected=rpc_credential(base64.b64decode(cfg['supervisor_bridge_key']))
            authenticated=secrets.compare_digest(expected,request.headers.get('x-fde-bridge-auth',''))
        if not authenticated:return JSONResponse({'detail':'Execution identity denied'},status_code=401)
        with app.state.pool.connection() as conn:
            row=conn.execute('SELECT t.*,l.grant_data FROM tasks t JOIN intake_execution_links l ON l.task_id=t.id WHERE t.id=%s',(cfg['execution_task_id'],)).fetchone()
        if not row:return JSONResponse({'detail':'Execution grant missing'},status_code=409)
        match=re.fullmatch('/internal/worker/leases/([a-fA-F0-9-]{36})/(heartbeat|result|cancel|supervisor)',request.url.path)
        if match:
            with app.state.pool.connection() as conn:
                lease=conn.execute('SELECT task_id FROM worker_leases WHERE id=%s',(match[1],)).fetchone()
            if not lease or str(lease['task_id'])!=cfg['execution_task_id']:
                return JSONResponse({'detail':'Lease scope denied'},status_code=403)
        if request.url.path=='/internal/worker/claim':
            body=await request.json()
            if body.get('task_id')!=cfg['execution_task_id']:
                return JSONResponse({'detail':'Explicit task scope required'},status_code=403)
        resource=row['grant_data']['resource']
        try:
            async with httpx.AsyncClient(timeout=8,trust_env=False,follow_redirects=False,
                    headers={'Authorization':'Bearer '+cfg['gitlab_read_token']}) as client:
                for uid,level in ((row['creator_id'],30),(resource['owner_id'],30),(resource['reviewer_id'],40)):
                    response=await client.get(cfg['gitlab_internal']+f'/api/v4/projects/2/members/all/{uid}')
                    member=response.json()
                    if (response.status_code!=200 or member.get('id')!=uid or member.get('state')!='active'
                            or member.get('bot',False) or member.get('access_level',0)<level
                            or (uid==row['creator_id'] and member.get('username')!=row['creator_name'])):
                        return JSONResponse({'detail':'Current human membership denied'},status_code=403)
                response=await client.get(cfg['gitlab_internal']+'/api/v4/projects/2/repository/branches/main')
                if response.status_code!=200 or response.json().get('commit',{}).get('id')!=row['base_sha']:
                    return JSONResponse({'detail':'Main baseline changed'},status_code=409)
        except (httpx.HTTPError,ValueError,TypeError):
            return JSONResponse({'detail':'Current authorization unavailable'},status_code=503)
    response=await call_next(request)
    response.headers['Cache-Control']='no-store'
    return response


@app.get('/health')
def health():
    with app.state.pool.connection() as conn:conn.execute('SELECT 1')
    return {'status':'ok','mode':'operator-controlled-supplied-patch','resident_codegen':False}
