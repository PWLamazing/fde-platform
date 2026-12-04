import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from . import product_runtime


BASE = Path(__file__).parent


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def payload_digest(value):
    return digest(json.dumps(value, sort_keys=True, separators=(',', ':')))


def encrypt(value):
    nonce = os.urandom(12)
    key = base64.b64decode(app.state.settings['session_key'], validate=True)
    return base64.urlsafe_b64encode(nonce + AESGCM(key).encrypt(nonce, value.encode(), b'fde-p3-v1')).decode()


def decrypt(value):
    blob = base64.urlsafe_b64decode(value)
    key = base64.b64decode(app.state.settings['session_key'], validate=True)
    return AESGCM(key).decrypt(blob[:12], blob[12:], b'fde-p3-v1').decode()


@asynccontextmanager
async def lifespan(application):
    cfg = json.loads(Path(os.getenv('FDE_RUNTIME_FILE', '/run/secrets/runtime.json')).read_text())
    if not product_runtime.enabled():
        assert cfg['public_origin'] == 'http://127.0.0.1:18090', 'Preview is restricted to localhost'
    assert len(base64.b64decode(cfg['session_key'], validate=True)) == 32
    application.state.settings = cfg
    pool = ConnectionPool('', kwargs={
        'host': cfg.get('db_host', 'db'), 'dbname': cfg.get('db_name', 'fde_control'),
        'user': cfg.get('db_user', 'fde_control'), 'password': cfg['db_password'], 'row_factory': dict_row,
        'connect_timeout': 5,
    }, min_size=1, max_size=5, open=False, timeout=8)
    pool.open(wait=True, timeout=20)
    application.state.pool = pool
    with pool.connection() as conn:
        versions = conn.execute('SELECT version FROM schema_versions ORDER BY version').fetchall()
        core = [v['version'] for v in versions]
        profile = cfg.get('db_schema_profile', 'full')
        if profile == 'split-preview-readonly' and core == [1, 2, 3]:
            execution = conn.execute('SELECT version FROM execution_component_versions ORDER BY version').fetchall()
            if execution != [{'version': 1}]:
                raise RuntimeError('Unexpected split preview component version')
        elif profile != 'full' or core != [1, 2, 3, 4, 5, 6, 7, 8]:
            raise RuntimeError('Unexpected database schema version')
    yield
    pool.close()


app = FastAPI(title='FDE P3-A Preview', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware('http')
async def response_headers(request: Request, call_next):
    host = request.headers.get('host', '')
    allowed = {'127.0.0.1:18090', 'localhost:8000', 'testserver'}
    if product_runtime.enabled():
        from urllib.parse import urlsplit
        cfg = product_runtime.read_role("control")
        app.state.settings = cfg
        allowed.update({urlsplit(cfg["public_origin"]).netloc, "fde-api:8000"})
    if host not in allowed:
        return JSONResponse({'detail': 'Host not allowed'}, status_code=400)
    if preview_readonly() and request.url.path.startswith('/internal/'):
        return JSONResponse({'detail': '只读预览未开放内部执行'}, status_code=404,
                            headers={'Cache-Control': 'no-store'})
    response = await call_next(request)
    if (request.url.path.startswith('/internal/worker/') and app.state.settings.get('worker_enabled', False)
            and 400 <= response.status_code < 500):
        worker_id = request.headers.get('x-fde-worker-id', '')
        match = re.fullmatch(r'/internal/worker/(claim|leases/([0-9a-fA-F-]{36})/(heartbeat|result|cancel|supervisor))', request.url.path)
        action = (match[3] or 'claim') if match else 'request'
        data = {'status_code': response.status_code,
                'claimed_worker_id': worker_id if re.fullmatch(r'[A-Za-z0-9._-]{1,120}', worker_id) else 'invalid'}
        if match and match[2]:
            data['lease_id'] = match[2]
        # The handler transaction has rolled back before this independent audit transaction.
        with app.state.pool.connection() as conn:
            conn.execute("INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,'worker-gateway',1,%s,'denied',%s)", ('worker.' + action, Jsonb(data)))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    return response


def git_request(method, path, token=None, data=None):
    cfg = app.state.settings
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = client.request(method, cfg['gitlab_internal'] + path, headers=headers, data=data)
    except httpx.RequestError:
        raise HTTPException(503, 'GitLab 暂不可用，请稍后重试') from None
    if response.status_code in (401, 403, 404):
        raise HTTPException(403, 'GitLab 身份或项目权限不足，请重新登录或联系项目负责人')
    if response.status_code != 200:
        raise HTTPException(503, 'GitLab 身份验证暂不可用')
    try:
        return response.json()
    except ValueError:
        raise HTTPException(503, 'GitLab 返回内容无效') from None


def identity(request: Request):
    sid = request.cookies.get('fde_session', '')
    if not sid:
        raise HTTPException(401, '请先使用 GitLab 登录')
    with app.state.pool.connection() as conn:
        session = conn.execute('SELECT * FROM sessions WHERE sid_hash=%s AND expires_at>now()', (digest(sid),)).fetchone()
    if not session:
        raise HTTPException(401, '登录已过期，请重新登录')
    try:
        token = decrypt(session['token_cipher'])
    except Exception:
        raise HTTPException(401, '会话已失效，请重新登录') from None
    user = git_request('GET', '/api/v4/user', token)
    if user.get('id') != session['user_id'] or user.get('state', 'active') != 'active' or user.get('bot', False):
        raise HTTPException(403, '该身份不可用于后台登录')
    with app.state.pool.connection() as conn:
        registered = conn.execute('SELECT id,gitlab_project_id,path FROM projects ORDER BY id').fetchall()
    levels = {}
    for registered_project in registered:
        try:
            project = git_request('GET', f"/api/v4/projects/{registered_project['gitlab_project_id']}", token)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            continue
        if (project.get('id') != registered_project['gitlab_project_id']
                or project.get('path_with_namespace') != registered_project['path']):
            continue
        permissions = project.get('permissions') or {}
        candidates = [(permissions.get(key) or {}).get('access_level') for key in ('project_access', 'group_access')]
        level = max((value for value in candidates if type(value) is int and 20 <= value <= 50), default=0)
        if level:
            levels[registered_project['id']] = level
    if not levels:
        raise HTTPException(403, '该账号没有试点项目查看权限')
    if user.get('username') in ('fde-bot', 'fde-ci'):
        raise HTTPException(403, '自动化账号不能登录人工管理后台')
    return {'id': user['id'], 'username': user['username'], 'level': max(levels.values()),
            'project_levels': levels, 'csrf': session['csrf'], 'sid_hash': digest(sid), '_token': token}


def write_identity(request: Request, actor=Depends(identity)):
    if request.headers.get('origin') != app.state.settings['public_origin']:
        raise HTTPException(403, '请求来源不匹配')
    if not secrets.compare_digest(request.headers.get('x-csrf-token', ''), actor['csrf']):
        raise HTTPException(403, '请求校验失败，请刷新页面')
    return actor


def require_project(actor, project_id, minimum=20):
    level = actor['project_levels'].get(project_id)
    if level is None:
        raise HTTPException(404, '项目不存在或不可见')
    if level < minimum:
        raise HTTPException(403, '当前项目权限不足')
    return level


def load_task(conn, actor, task_id, minimum=20):
    task = conn.execute('SELECT * FROM tasks WHERE id=%s', (task_id,)).fetchone()
    if not task:
        raise HTTPException(404, '任务不存在或不可见')
    require_project(actor, task['project_id'], minimum)
    return task


def audit(conn, actor, action, task_id=None, data=None, project_id=1):
    conn.execute('INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                 (actor['id'], actor['username'], project_id, task_id, action, 'ok', Jsonb(data or {})))


def preview_readonly():
    return app.state.settings.get('db_schema_profile') == 'split-preview-readonly'


def writable(conn):
    if preview_readonly():
        raise HTTPException(423, '当前为只读预览')
    control = conn.execute('SELECT * FROM control_settings WHERE id=1 FOR SHARE').fetchone()
    if control['frozen']:
        raise HTTPException(423, '恢复或维护冻结中；对账后由项目维护者解除')
    return control


def worker_gate(request: Request):
    settings = app.state.settings
    if not settings.get('worker_enabled', False):
        raise HTTPException(404, 'Worker 接口尚未启用')
    worker_id = request.headers.get('x-fde-worker-id', '')
    supplied = request.headers.get('x-fde-worker-auth', '')
    tokens = settings.get('worker_tokens')
    expected = tokens.get(worker_id, '') if isinstance(tokens, dict) else settings.get('worker_auth_token', '')
    if not worker_id or not expected or not secrets.compare_digest(supplied, expected):
        raise HTTPException(401, 'Worker 身份校验失败')
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,120}', worker_id):
        raise HTTPException(400, 'Worker 标识无效')
    return {'id': 0, 'username': worker_id, 'worker_id': worker_id}


def worker_lease_token(request: Request):
    token = request.headers.get('x-fde-lease-token', '')
    if not token or len(token) < 32:
        raise HTTPException(401, '租约凭据缺失')
    return token


def derive_lease_token(worker_id: str, lease_id: UUID) -> str:
    tokens = app.state.settings.get('worker_tokens')
    secret = (tokens.get(worker_id, '') if isinstance(tokens, dict)
              else app.state.settings.get('worker_auth_token', '')).encode()
    return hmac.new(secret, worker_id.encode() + b':' + lease_id.bytes, hashlib.sha256).hexdigest()


@app.get('/health')
def health():
    with app.state.pool.connection() as conn:
        conn.execute('SELECT 1')
    return {'status': 'ok', 'stage': 'P3-A-preview', 'external_execution': False}


@app.get('/auth/login')
def login():
    if product_runtime.enabled() and not app.state.settings.get("oauth_id"):
        raise HTTPException(503, "请先在 FDE 总控台配置 GitLab OAuth")
    cfg = app.state.settings
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    with app.state.pool.connection() as conn:
        conn.execute('DELETE FROM oauth_states WHERE expires_at<now()')
        conn.execute('DELETE FROM sessions WHERE expires_at<now()')
        conn.execute("INSERT INTO oauth_states VALUES(%s,%s,now()+interval '10 minutes')", (digest(state), encrypt(verifier)))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    url = cfg['gitlab_public'] + '/oauth/authorize?' + urlencode({
        'client_id': cfg['oauth_id'], 'redirect_uri': cfg['public_origin'] + '/auth/callback',
        'response_type': 'code', 'state': state, 'scope': 'read_user read_api',
        'code_challenge': challenge, 'code_challenge_method': 'S256',
    })
    response = RedirectResponse(url, status_code=302)
    response.set_cookie('fde_oauth_state', state, max_age=600, httponly=True, samesite='lax', path='/auth')
    return response


@app.get('/auth/callback')
def callback(request: Request, state: str = '', code: str = ''):
    cookie = request.cookies.get('fde_oauth_state', '')
    if not state or not code or not cookie or not secrets.compare_digest(cookie, state):
        raise HTTPException(400, '登录校验失败，请重新发起登录')
    with app.state.pool.connection() as conn:
        flow = conn.execute('DELETE FROM oauth_states WHERE state_hash=%s AND expires_at>now() RETURNING *', (digest(state),)).fetchone()
    if not flow:
        raise HTTPException(400, '登录请求已过期或已使用')
    cfg = app.state.settings
    tokens = git_request('POST', '/oauth/token', data={
        'client_id': cfg['oauth_id'], 'client_secret': cfg['oauth_secret'], 'code': code,
        'grant_type': 'authorization_code', 'redirect_uri': cfg['public_origin'] + '/auth/callback',
        'code_verifier': decrypt(flow['verifier_cipher']),
    })
    token = tokens.get('access_token')
    if not isinstance(token, str) or not token:
        raise HTTPException(403, 'GitLab 未返回有效登录凭证')
    user = git_request('GET', '/api/v4/user', token)
    if user.get('state', 'active') != 'active' or user.get('bot', False) or user.get('username') in ('fde-ci', 'fde-bot'):
        raise HTTPException(403, '该身份不可用于后台登录')
    ttl = max(1, min(3600, int(tokens.get('expires_in', 3600)) - 60))
    sid, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    with app.state.pool.connection() as conn:
        old_sid = request.cookies.get('fde_session')
        if old_sid:
            conn.execute('DELETE FROM sessions WHERE sid_hash=%s', (digest(old_sid),))
        conn.execute('INSERT INTO sessions VALUES(%s,%s,%s,%s,%s,%s)', (
            digest(sid), user['id'], user['username'], encrypt(token), csrf,
            datetime.now(timezone.utc) + timedelta(seconds=ttl)))
        audit(conn, user, 'login')
    response = RedirectResponse('/', status_code=303)
    response.delete_cookie('fde_oauth_state', path='/auth')
    response.set_cookie('fde_session', sid, max_age=ttl, httponly=True, samesite='lax')
    return response


@app.post('/auth/logout')
def logout(actor=Depends(write_identity)):
    with app.state.pool.connection() as conn:
        conn.execute('DELETE FROM sessions WHERE sid_hash=%s', (actor['sid_hash'],))
        audit(conn, actor, 'logout')
    response = JSONResponse({'ok': True})
    response.delete_cookie('fde_session')
    return response


@app.get('/api/me')
def me(actor=Depends(identity)):
    with app.state.pool.connection() as conn:
        control = conn.execute('SELECT frozen,reason,generation FROM control_settings WHERE id=1').fetchone()
    return {k: actor[k] for k in ('id', 'username', 'level', 'csrf')} | {
        'control': control, 'stage': 'P3-A-preview', 'read_only': preview_readonly(),
    }


@app.get('/api/projects')
def projects(actor=Depends(identity)):
    with app.state.pool.connection() as conn:
        rows = conn.execute('SELECT id,path,label FROM projects WHERE id=ANY(%s) ORDER BY id',
                            (list(actor['project_levels']),)).fetchall()
    return [{**row, 'level': actor['project_levels'][row['id']]} for row in rows]


def current_config(conn, project_id=1, lock='SHARE'):
    # Lock the head before reading the immutable revision, serializing configuration changes.
    head = conn.execute('SELECT version FROM project_config_heads WHERE project_id=%s FOR ' + lock, (project_id,)).fetchone()
    if not head:
        raise HTTPException(404, '项目配置不存在')
    return conn.execute('SELECT * FROM project_config_revisions WHERE project_id=%s AND version=%s', (project_id, head['version'])).fetchone()


def member_summary(member):
    return {key: member.get(key) for key in ('id', 'username', 'name', 'access_level')}


def human_member(member, minimum=30):
    return (member.get('state') == 'active' and not member.get('bot', False)
            and member.get('username') not in ('fde-ci', 'fde-bot')
            and int(member.get('access_level') or 0) >= minimum)


@app.get('/api/projects/{project_id}/members')
def project_members(project_id: int, actor=Depends(identity)):
    require_project(actor, project_id, 40)
    result = []
    # Bound directory traversal. Fail rather than returning a misleading partial directory.
    for page in range(1, 11):
        with app.state.pool.connection() as conn:
            project = conn.execute('SELECT gitlab_project_id FROM projects WHERE id=%s', (project_id,)).fetchone()
        if not project:
            raise HTTPException(404, '项目不存在或不可见')
        members = git_request('GET', f"/api/v4/projects/{project['gitlab_project_id']}/members/all?per_page=100&page={page}", actor['_token'])
        if not isinstance(members, list):
            raise HTTPException(503, 'GitLab 成员目录暂不可用')
        result.extend(member_summary(m) for m in members if human_member(m))
        if len(members) < 100:
            return result
    raise HTTPException(503, '成员目录超过预览上限，请联系管理员')


@app.get('/api/projects/{project_id}/config')
def project_config(project_id: int, actor=Depends(identity)):
    require_project(actor, project_id)
    with app.state.pool.connection() as conn:
        return current_config(conn, project_id)


@app.get('/api/projects/{project_id}/config/history')
def project_config_history(project_id: int, actor=Depends(identity)):
    require_project(actor, project_id, 40)
    with app.state.pool.connection() as conn:
        return conn.execute('SELECT * FROM project_config_revisions WHERE project_id=%s ORDER BY version DESC LIMIT 100', (project_id,)).fetchall()


class ModuleConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: str = Field(min_length=1, max_length=40, pattern=r'^[a-z][a-z0-9_-]*$')
    name: str = Field(min_length=1, max_length=80)
    path_prefix: str = Field(default='.', min_length=1, max_length=200)
    owner_id: int | None = Field(default=None, ge=1, strict=True)
    reviewer_id: int | None = Field(default=None, ge=1, strict=True)


class AnalysisRepositoryConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    gitlab_project_id: int = Field(ge=1, strict=True)
    repository: str = Field(min_length=3, max_length=200,
                            pattern=r'^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$')
    default_branch: str = Field(min_length=1, max_length=120,
                                pattern=r'^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$')
    work_dir: str = Field(min_length=1, max_length=240,
                          pattern=r'^/var/lib/fde-agent/projects/[A-Za-z0-9_.-]+$')
    owner_id: int = Field(ge=1, strict=True)
    reviewer_id: int = Field(ge=1, strict=True)
    mode: Literal['read-only-analysis'] = 'read-only-analysis'


class ProjectConfigUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=1, max_length=240)
    enabled: bool = Field(strict=True)
    modules: list[ModuleConfig] = Field(min_length=1, max_length=20)
    analysis_repositories: list[AnalysisRepositoryConfig] | None = Field(default=None, max_length=20)


@app.post('/api/projects/{project_id}/config')
def project_config_update(project_id: int, body: ProjectConfigUpdate, actor=Depends(write_identity)):
    require_project(actor, project_id, 40)
    with app.state.pool.connection() as conn:
        project_row = conn.execute('SELECT gitlab_project_id FROM projects WHERE id=%s', (project_id,)).fetchone()
    if not project_row:
        raise HTTPException(404, '项目不存在或不可见')
    gitlab_project_id = project_row['gitlab_project_id']
    if not body.reason.strip() or len({m.key for m in body.modules}) != len(body.modules):
        raise HTTPException(422, '请填写修改原因，模块标识不能重复')
    members, modules = {}, []
    for module in body.modules:
        path = module.path_prefix
        if (not module.name.strip() or path != path.strip() or (path != '.' and
                (not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', path) or
                 any(part in ('.', '..') for part in path.split('/'))))):
            raise HTTPException(422, '模块名称或相对目录无效')
        resolved = {}
        for role, uid, minimum in (('owner', module.owner_id, 30), ('reviewer', module.reviewer_id, 40)):
            if uid is None:
                resolved[role] = None
                continue
            if uid not in members:
                members[uid] = git_request('GET', f'/api/v4/projects/{gitlab_project_id}/members/all/{uid}', actor['_token'])
            member = members[uid]
            if member.get('id') != uid or not human_member(member, minimum):
                raise HTTPException(422, '负责人需为活动开发者，审核人需为活动维护者；自动化账号不可指派')
            resolved[role] = member_summary(member)
        modules.append({'key': module.key, 'name': module.name.strip(), 'path_prefix': path, **resolved})
    analysis_repositories = None
    if body.analysis_repositories is not None:
        analysis_repositories = []
        seen_ids, seen_paths, seen_dirs = set(), set(), set()
        for repo in body.analysis_repositories:
            if repo.gitlab_project_id in seen_ids or repo.repository in seen_paths or repo.work_dir in seen_dirs:
                raise HTTPException(422, '分析仓库的项目、路径和工作目录不能重复')
            seen_ids.add(repo.gitlab_project_id); seen_paths.add(repo.repository); seen_dirs.add(repo.work_dir)
            project = git_request('GET', f'/api/v4/projects/{repo.gitlab_project_id}', actor['_token'])
            if (project.get('id') != repo.gitlab_project_id
                    or project.get('path_with_namespace') != repo.repository
                    or project.get('archived') is True
                    or project.get('default_branch') != repo.default_branch):
                raise HTTPException(422, '分析仓库身份或默认分支不匹配')
            branch = git_request('GET', f"/api/v4/projects/{repo.gitlab_project_id}/repository/branches/{quote(repo.default_branch, safe='')}", actor['_token'])
            if branch.get('name') != repo.default_branch:
                raise HTTPException(422, '分析仓库默认分支不存在')
            members = {}
            for role, uid, minimum in (('owner', repo.owner_id, 30), ('reviewer', repo.reviewer_id, 40)):
                if uid not in members:
                    members[uid] = git_request('GET', f'/api/v4/projects/{repo.gitlab_project_id}/members/all/{uid}', actor['_token'])
                if members[uid].get('id') != uid or not human_member(members[uid], minimum):
                    raise HTTPException(422, '分析仓库负责人需为开发者，审核人需为维护者；自动化账号不可指派')
            analysis_repositories.append({**repo.model_dump(), 'owner': member_summary(members[repo.owner_id]),
                                          'reviewer': member_summary(members[repo.reviewer_id])})
    with app.state.pool.connection() as conn:
        writable(conn)
        old = current_config(conn, project_id, 'UPDATE')
        if old['version'] != body.expected_version:
            raise HTTPException(409, '项目配置已变化，请重新打开配置后保存')
        version = old['version'] + 1
        config = {**old['config'], 'enabled': body.enabled, 'modules': modules}
        if analysis_repositories is not None:
            config['analysis_repositories'] = analysis_repositories
        row = conn.execute('INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) VALUES(%s,%s,%s,%s,%s,%s) RETURNING *',
                           (project_id, version, Jsonb(config), actor['id'], actor['username'], body.reason.strip())).fetchone()
        conn.execute('UPDATE project_config_heads SET version=%s WHERE project_id=%s', (version, project_id))
        audit(conn, actor, 'project.config.update', project_id=project_id, data={'version': version, 'previous_version': old['version'], 'reason': body.reason.strip()})
        return row


@app.get('/api/projects/{project_id}/tasks')
def task_list(project_id: int, actor=Depends(identity)):
    require_project(actor, project_id)
    with app.state.pool.connection() as conn:
        return conn.execute('SELECT * FROM tasks WHERE project_id=%s ORDER BY created_at DESC,id DESC LIMIT 100', (project_id,)).fetchall()


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default='', max_length=8000)
    request_key: str = Field(min_length=8, max_length=120, pattern=r'^[A-Za-z0-9_-]+$')
    module_key: str = Field(default='default', max_length=40, pattern=r'^[a-z][a-z0-9_-]*$')


@app.post('/api/projects/{project_id}/tasks')
def task_create(project_id: int, body: TaskCreate, actor=Depends(write_identity)):
    require_project(actor, project_id, 30)
    if not body.title.strip():
        raise HTTPException(422, '标题不能为空')
    hashed = payload_digest(body.model_dump(exclude={'request_key'}))
    lock = int.from_bytes(hashlib.sha256(f"{actor['id']}:{project_id}:{body.request_key}".encode()).digest()[:8], 'big', signed=True)
    with app.state.pool.connection() as conn:
        writable(conn)
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (lock,))
        existing = conn.execute('SELECT * FROM idempotency_keys WHERE user_id=%s AND project_id=%s AND request_key=%s', (actor['id'], project_id, body.request_key)).fetchone()
        if existing:
            task = conn.execute('SELECT * FROM tasks WHERE id=%s', (existing['task_id'],)).fetchone()
            if existing['payload_hash'] != hashed:
                # Schema 1 callers had no module field. Preserve retries of their exact
                # original payload, without allowing a legacy key to select a new module.
                legacy_hash = payload_digest(body.model_dump(exclude={'request_key', 'module_key'}))
                if not (body.module_key == 'default' and 'module_key' not in task['policy']
                        and existing['payload_hash'] == legacy_hash):
                    raise HTTPException(409, '幂等标识已被不同内容使用')
            return task
        task_id = uuid4()
        revision = current_config(conn, project_id)
        if not revision['config']['enabled']:
            raise HTTPException(423, '项目模拟已停用，仍可查看和取消已有任务')
        if not any(m['key'] == body.module_key for m in revision['config']['modules']):
            raise HTTPException(422, '模块不存在，请刷新配置')
        policy = {**revision['config'], 'version': revision['version'], 'module_key': body.module_key}
        base_sha = revision['config'].get('baseline_sha') or app.state.settings['baseline_sha']
        row = conn.execute("INSERT INTO tasks(id,project_id,creator_id,creator_name,title,description,state,base_sha,policy) VALUES(%s,%s,%s,%s,%s,%s,'new',%s,%s) RETURNING *", (
            task_id, project_id, actor['id'], actor['username'], body.title.strip(), body.description,
            base_sha, Jsonb(policy))).fetchone()
        conn.execute('INSERT INTO idempotency_keys VALUES(%s,%s,%s,%s,%s)', (actor['id'], project_id, body.request_key, hashed, task_id))
        conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,new_state,version,data) VALUES(%s,%s,%s,%s,%s,'create','new',1,%s)", (
            task_id, body.request_key, hashed, actor['id'], actor['username'], Jsonb({'source': 'manual-preview'})))
        audit(conn, actor, 'task.create', task_id, {'policy_version': revision['version'], 'module_key': body.module_key, 'base_sha': row['base_sha']}, project_id)
        return row


@app.get('/api/tasks/{task_id}')
def task_detail(task_id: UUID, actor=Depends(identity)):
    with app.state.pool.connection() as conn:
        task = load_task(conn, actor, task_id)
        events = conn.execute('SELECT id,actor_name,action,old_state,new_state,version,execution_id,data,created_at FROM task_events WHERE task_id=%s ORDER BY id', (task_id,)).fetchall()
        executions = conn.execute('SELECT * FROM executions WHERE task_id=%s ORDER BY started_at,id', (task_id,)).fetchall()
        artifacts = conn.execute('SELECT id,execution_id,kind,digest,created_at FROM artifacts WHERE task_id=%s ORDER BY created_at,id', (task_id,)).fetchall()
        approvals = conn.execute('SELECT * FROM approvals WHERE task_id=%s ORDER BY created_at,id', (task_id,)).fetchall()
        return {'task': task, 'events': events, 'executions': executions, 'artifacts': artifacts, 'approvals': approvals}


class TaskAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str = Field(pattern=r'^(prepare|simulate|finish_simulation|cancel|freeze|resume)$')
    expected_version: int = Field(ge=1)
    event_key: str = Field(min_length=8, max_length=120, pattern=r'^[A-Za-z0-9_-]+$')
    execution_id: UUID | None = None


@app.post('/api/tasks/{task_id}/events')
def task_action(task_id: UUID, body: TaskAction, actor=Depends(write_identity)):
    hashed = payload_digest(body.model_dump(mode='json', exclude={'event_key'}))
    with app.state.pool.connection() as conn:
        project_id = load_task(conn, actor, task_id, 30)['project_id']
        writable(conn)
        task = conn.execute('SELECT * FROM tasks WHERE id=%s AND project_id=%s FOR UPDATE', (task_id, project_id)).fetchone()
        if not task:
            raise HTTPException(404, '任务不存在或不可见')
        if task['source'] == 'feishu-intake' and body.action not in ('cancel','freeze'):
            raise HTTPException(423, '飞书收件任务尚未开放执行，可查看、取消或冻结')
        if task['source'] == 'feishu-linked-execution' and body.action not in ('cancel','freeze'):
            raise HTTPException(423, '关联执行仅允许受控执行器推进')
        if body.action == 'cancel':
            if task['creator_id'] != actor['id']:
                require_project(actor, project_id, 40)
        else:
            require_project(actor, project_id, 40)
        prior = conn.execute('SELECT * FROM task_events WHERE task_id=%s AND event_key=%s', (task_id, body.event_key)).fetchone()
        if prior:
            if prior['payload_hash'] != hashed or prior['actor_id'] != actor['id']:
                raise HTTPException(409, '事件标识冲突')
            return {'task': task, 'replayed': True, 'event_version': prior['version']}
        if task['version'] != body.expected_version:
            raise HTTPException(409, '任务已变化，请刷新后重新操作')
        if body.action not in ('cancel', 'freeze') and not current_config(conn, task['project_id'])['config']['enabled']:
            raise HTTPException(423, '项目模拟已停用，仍可取消或冻结任务')
        old = task['state']
        transitions = {
            'prepare': ({'new'}, 'ready'), 'simulate': ({'ready'}, 'simulating'),
            'finish_simulation': ({'simulating'}, 'review'),
            'cancel': ({'new', 'ready', 'simulating', 'review', 'frozen'}, 'cancelled'),
            'freeze': ({'new', 'ready', 'simulating', 'review'}, 'frozen'),
            'resume': ({'frozen'}, 'ready'),
        }
        allowed, target = transitions[body.action]
        if old not in allowed:
            raise HTTPException(409, '当前状态不允许此操作')
        if body.action == 'finish_simulation' and body.execution_id != task['execution_id']:
            raise HTTPException(409, '模拟执行批次已失效')
        execution = uuid4() if body.action == 'simulate' else task['execution_id'] if body.action == 'finish_simulation' else None
        if body.action == 'simulate':
            conn.execute("INSERT INTO executions(id,task_id,status,actor_id,actor_name,config_version,policy_digest,base_sha) VALUES(%s,%s,'running',%s,%s,%s,%s,%s)",
                         (execution, task_id, actor['id'], actor['username'], task['policy']['version'], payload_digest(task['policy']), task['base_sha']))
        elif body.action == 'finish_simulation':
            batch = conn.execute("SELECT * FROM executions WHERE id=%s AND task_id=%s AND status='running' AND kind='manual-simulation' FOR UPDATE", (execution, task_id)).fetchone()
            if not batch:
                raise HTTPException(409, '该任务没有当前版本的模拟执行记录，请新建模拟批次')
            evidence = {'schema': 1, 'simulation': True, 'external_execution': False, 'task_id': str(task_id),
                        'execution_id': str(execution), 'base_sha': task['base_sha'], 'config_version': batch['config_version'],
                        'policy_digest': batch['policy_digest'], 'result': 'manual-state-transition-only',
                        'note': '仅验证后台流程，未执行代码、模型、测试命令或外部平台写入。'}
            artifact_id = uuid4()
            artifact_digest = payload_digest(evidence)
            conn.execute("UPDATE executions SET status='completed',finished_at=now(),result=%s WHERE id=%s", (Jsonb({'simulation': True, 'artifact_id': str(artifact_id), 'artifact_digest': artifact_digest}), execution))
            conn.execute("INSERT INTO artifacts(id,task_id,execution_id,kind,content,digest) VALUES(%s,%s,%s,'simulation-evidence',%s,%s)", (artifact_id, task_id, execution, Jsonb(evidence), artifact_digest))
        elif task['execution_id']:
            conn.execute("UPDATE executions SET status='invalidated',finished_at=now() WHERE id=%s AND task_id=%s AND status='running'", (task['execution_id'], task_id))
            conn.execute("UPDATE worker_leases SET status='cancelled',finished_at=now(),result=%s WHERE task_id=%s AND execution_id=%s AND status='active'", (Jsonb({'cancelled': True, 'source': 'task.' + body.action}), task_id, task['execution_id']))
        row = conn.execute('UPDATE tasks SET state=%s,version=version+1,execution_id=%s,updated_at=now() WHERE id=%s RETURNING *', (target, execution, task_id)).fetchone()
        data = {'simulation': True, 'external_execution': False}
        conn.execute('INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)', (
            task_id, body.event_key, hashed, actor['id'], actor['username'], body.action, old, target, row['version'], execution, Jsonb(data)))
        audit(conn, actor, 'task.' + body.action, task_id, {'from': old, 'to': target, 'version': row['version'], 'execution_id': str(execution) if execution else None, **data}, project_id)
        return {'task': row, 'replayed': False}


@app.get('/api/tasks/{task_id}/artifacts/{artifact_id}/download')
def artifact_download(task_id: UUID, artifact_id: UUID, actor=Depends(identity)):
    with app.state.pool.connection() as conn:
        row = conn.execute('SELECT a.*,t.project_id FROM artifacts a JOIN tasks t ON t.id=a.task_id WHERE a.id=%s AND a.task_id=%s', (artifact_id, task_id)).fetchone()
        if not row:
            raise HTTPException(404, '证据不存在或不可见')
        require_project(actor, row['project_id'])
        content = json.dumps(row['content'], sort_keys=True, separators=(',', ':')).encode()
        if hashlib.sha256(content).hexdigest() != row['digest']:
            raise HTTPException(409, '证据摘要不一致，请联系维护者对账')
    return Response(content, media_type='application/json', headers={
        'Content-Disposition': f'attachment; filename="simulation-{artifact_id}.json"',
        'X-Content-SHA256': row['digest'],
    })


class ReviewAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str = Field(pattern=r'^(request|approve|reject)$')
    expected_version: int = Field(ge=1, strict=True)
    event_key: str = Field(min_length=8, max_length=120, pattern=r'^[A-Za-z0-9_-]+$')
    execution_id: UUID
    artifact_id: UUID
    artifact_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    request_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=1000)


@app.post('/api/tasks/{task_id}/reviews')
def task_review(task_id: UUID, body: ReviewAction, actor=Depends(write_identity)):
    if not body.reason.strip() or ((body.action == 'request') != (body.request_id is None)):
        raise HTTPException(422, '请填写确认说明并指定正确的确认请求')
    hashed = payload_digest(body.model_dump(mode='json', exclude={'event_key'}))
    with app.state.pool.connection() as conn:
        project_id = load_task(conn, actor, task_id, 40)['project_id']
        control = writable(conn)
        task = conn.execute('SELECT * FROM tasks WHERE id=%s AND project_id=%s FOR UPDATE', (task_id, project_id)).fetchone()
        if not task:
            raise HTTPException(404, '任务不存在或不可见')
        prior = conn.execute('SELECT * FROM approvals WHERE task_id=%s AND event_key=%s', (task_id, body.event_key)).fetchone()
        if prior:
            if prior['actor_id'] != actor['id'] or prior['payload_hash'] != hashed:
                raise HTTPException(409, '确认事件标识冲突')
            return {'record': prior, 'task': task, 'replayed': True}
        if task['version'] != body.expected_version or task['state'] != 'review' or task['execution_id'] != body.execution_id:
            raise HTTPException(409, '任务版本、状态或执行批次已变化')
        revision = current_config(conn, task['project_id'])
        if not revision['config']['enabled']:
            raise HTTPException(423, '项目模拟已停用')
        if revision['version'] != task['policy']['version']:
            raise HTTPException(409, '项目配置已变化，请基于当前配置新建任务')
        module = next((m for m in task['policy'].get('modules', []) if m['key'] == task['policy'].get('module_key')), None)
        current_module = next((m for m in revision['config']['modules'] if module and m['key'] == module['key']), None)
        reviewer = (module or {}).get('reviewer')
        if not reviewer or not current_module or (current_module.get('reviewer') or {}).get('id') != reviewer['id']:
            raise HTTPException(409, '尚未配置有效审核人')
        live_reviewer = git_request('GET', f"/api/v4/projects/{task['policy']['gitlab_project_id']}/members/all/{reviewer['id']}", actor['_token'])
        if live_reviewer.get('id') != reviewer['id'] or not human_member(live_reviewer, 40):
            raise HTTPException(403, '指定审核人的项目资格已失效')
        if body.action != 'request' and actor['id'] != reviewer['id']:
            raise HTTPException(403, '仅当前指定审核人可记录模拟确认，管理员权限不替代角色指派')
        artifact = conn.execute('SELECT a.* FROM artifacts a JOIN executions e ON e.id=a.execution_id WHERE a.id=%s AND a.task_id=%s AND a.execution_id=%s AND e.status=%s', (body.artifact_id, task_id, body.execution_id, 'completed')).fetchone()
        if not artifact or artifact['digest'] != body.artifact_digest or payload_digest(artifact['content']) != artifact['digest']:
            raise HTTPException(409, '模拟证据或摘要不匹配')
        if body.action == 'request':
            if conn.execute("SELECT 1 FROM approvals WHERE execution_id=%s AND kind='request'", (body.execution_id,)).fetchone():
                raise HTTPException(409, '该批次已有模拟确认请求')
        else:
            request = conn.execute("SELECT * FROM approvals WHERE id=%s AND task_id=%s AND kind='request'", (body.request_id, task_id)).fetchone()
            if not request or any(request[k] != value for k, value in (
                    ('execution_id', body.execution_id), ('artifact_id', body.artifact_id), ('artifact_digest', body.artifact_digest),
                    ('config_version', revision['version']), ('control_generation', control['generation']), ('reviewer_id', reviewer['id']), ('policy_digest', payload_digest(task['policy'])), ('base_sha', task['base_sha']))):
                raise HTTPException(409, '确认请求与当前任务、配置或证据不匹配')
            if request['task_version'] + 1 != task['version'] or conn.execute('SELECT 1 FROM approvals WHERE request_id=%s', (body.request_id,)).fetchone():
                raise HTTPException(409, '确认请求已失效或已有决定')
        row = conn.execute('INSERT INTO approvals(id,task_id,execution_id,artifact_id,artifact_digest,config_version,control_generation,policy_digest,base_sha,task_version,reviewer_id,kind,request_id,actor_id,actor_name,event_key,payload_hash,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *',
                           (uuid4(), task_id, body.execution_id, body.artifact_id, body.artifact_digest, revision['version'], control['generation'], payload_digest(task['policy']), task['base_sha'], task['version'], reviewer['id'], body.action, body.request_id, actor['id'], actor['username'], body.event_key, hashed, body.reason.strip())).fetchone()
        task = conn.execute('UPDATE tasks SET version=version+1,updated_at=now() WHERE id=%s RETURNING *', (task_id,)).fetchone()
        data = {'simulation': True, 'external_execution': False, 'review_id': str(row['id']), 'artifact_digest': body.artifact_digest}
        conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,%s,%s,%s,'review','review',%s,%s,%s)",
                     (task_id, 'review-' + str(row['id']), hashed, actor['id'], actor['username'], 'simulation_review.' + body.action, task['version'], body.execution_id, Jsonb(data)))
        audit(conn, actor, 'simulation_review.' + body.action, task_id, {**data, 'version': task['version'], 'reviewer_id': reviewer['id'], 'config_version': revision['version'], 'base_sha': task['base_sha']}, project_id)
        return {'record': row, 'task': task, 'replayed': False}


class WorkerClaim(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_key: str = Field(min_length=8, max_length=120, pattern=r'^[A-Za-z0-9_-]+$')
    task_id: UUID | None = None
    lease_seconds: int = Field(default=120, ge=15, le=600, strict=True)


class WorkerResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_sha: str = Field(pattern=r'^[0-9a-f]{40}$')
    patch_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    success: bool = Field(strict=True)
    result_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    result: dict = Field(default_factory=dict)


class WorkerCancel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reason: str = Field(min_length=1, max_length=240)


def worker_control(conn):
    # Serialize lease mutations for this single-project pilot. Config/task mutations take
    # a shared control lock, so freeze, cancellation, policy changes and claims cannot interleave.
    return conn.execute('SELECT * FROM control_settings WHERE id=1 FOR UPDATE').fetchone()


def invalidate_worker_lease(conn, worker, lease, *, frozen=False):
    status, target = ('cancelled', 'frozen') if frozen else ('expired', 'ready')
    result = {'cancelled': True, 'source': 'control.generation'} if frozen else {'expired': True}
    conn.execute("UPDATE worker_leases SET status=%s,finished_at=now(),result=%s WHERE id=%s AND status='active'", (status, Jsonb(result), lease['id']))
    conn.execute("UPDATE executions SET status='invalidated',finished_at=now(),result=%s WHERE id=%s AND status='running'", (Jsonb(result), lease['execution_id']))
    row = conn.execute("UPDATE tasks SET state=%s,execution_id=NULL,version=version+1,updated_at=now() WHERE id=%s AND execution_id=%s AND state='simulating' RETURNING version", (target, lease['task_id'], lease['execution_id'])).fetchone()
    if row:
        data = {'lease_id': str(lease['id']), 'execution_id': str(lease['execution_id']), **result}
        conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,0,%s,%s,'simulating',%s,%s,%s,%s)", (lease['task_id'], 'worker-invalidated-' + str(lease['id']), payload_digest(data), worker['username'], 'worker.' + status, target, row['version'], lease['execution_id'], Jsonb(data)))
    audit(conn, worker, 'worker.lease_' + status, lease['task_id'], {'lease_id': str(lease['id']), 'execution_id': str(lease['execution_id'])})


def stale_worker_response(conn, worker, control, lease):
    if lease['status'] != 'active':
        raise HTTPException(409, '租约已失效')
    frozen = control['frozen'] or lease['lease_generation'] != control['generation']
    if frozen or lease['expires_at'] <= datetime.now(timezone.utc):
        invalidate_worker_lease(conn, worker, lease, frozen=frozen)
        # Return normally so the lease, execution and task transition commit together.
        return JSONResponse({'detail': '租约已失效'}, status_code=409)
    return None


def current_worker_task(conn, lease):
    task = conn.execute('SELECT * FROM tasks WHERE id=%s FOR UPDATE', (lease['task_id'],)).fetchone()
    revision = current_config(conn, task['project_id']) if task else None
    linked_worker_check(conn, task, lease['worker_id'])
    if (not task or task['execution_id'] != lease['execution_id'] or task['state'] != 'simulating'
            or task['base_sha'] != lease['base_sha'] or payload_digest(task['policy']) != lease['policy_digest']):
        raise HTTPException(409, '任务执行批次已变化')
    if not revision['config']['enabled'] or revision['version'] != task['policy']['version']:
        raise HTTPException(409, '任务配置已停用或发生变化')
    claim = conn.execute('SELECT version FROM task_events WHERE task_id=%s AND event_key=%s', (task['id'], 'worker-claim-' + str(lease['id']))).fetchone()
    execution = conn.execute('SELECT kind,status FROM executions WHERE id=%s', (lease['execution_id'],)).fetchone()
    if not claim or claim['version'] != task['version'] or not execution or execution['kind'] != 'worker' or execution['status'] != 'running':
        raise HTTPException(409, '任务执行版本已变化')
    return task


def linked_worker_check(conn, task, worker_id):
    if not task or task['source'] != 'feishu-linked-execution':
        return
    from .intake_execution import check_link
    from .gitlab_mr import TaskRevoked
    try:
        check_link(conn, task)
        link = conn.execute('SELECT grant_data FROM intake_execution_links WHERE task_id=%s', (task['id'],)).fetchone()
        if link['grant_data']['resource']['worker_id'] != worker_id:
            raise TaskRevoked('worker differs from operator resource grant')
    except TaskRevoked:
        raise HTTPException(409, '原始收件或执行授权已变化') from None


@app.post('/internal/worker/claim')
def worker_claim(body: WorkerClaim, request: Request, worker=Depends(worker_gate)):
    with app.state.pool.connection() as conn:
        control = worker_control(conn)
        if control['frozen']:
            raise HTTPException(423, '恢复或维护冻结中；对账后由项目维护者解除')
        expired = conn.execute("SELECT * FROM worker_leases WHERE status='active' AND expires_at<=now() ORDER BY id FOR UPDATE").fetchall()
        for old in expired:
            invalidate_worker_lease(conn, worker, old, frozen=old['lease_generation'] != control['generation'])
        prior = conn.execute('SELECT * FROM worker_leases WHERE worker_id=%s AND request_key=%s',
                             (worker['worker_id'], body.request_key)).fetchone()
        if prior:
            event = conn.execute('SELECT data FROM task_events WHERE task_id=%s AND event_key=%s', (prior['task_id'], 'worker-claim-' + str(prior['id']))).fetchone()
            if not event or event['data'].get('claim_digest') != payload_digest(body.model_dump(mode='json')):
                raise HTTPException(409, '领取请求标识冲突')
            return {'replayed': True, 'lease': {k: prior[k] for k in ('id','task_id','execution_id','worker_id','status','lease_generation','base_sha','expires_at')},
                    'lease_token': derive_lease_token(worker['worker_id'], prior['id'])}
        if body.task_id:
            task = conn.execute("SELECT * FROM tasks WHERE id=%s AND state='ready' AND COALESCE((policy->>'external_execution')::boolean,false) FOR UPDATE", (body.task_id,)).fetchone()
        else:
            task = conn.execute("SELECT * FROM tasks WHERE state='ready' AND COALESCE((policy->>'external_execution')::boolean,false) ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not task:
            return {'replayed': False, 'lease': None}
        linked_worker_check(conn, task, worker['worker_id'])
        revision = current_config(conn, task['project_id'])
        if not revision['config']['enabled'] or revision['version'] != task['policy']['version']:
            # Retain any expiry reconciliation completed earlier in this transaction.
            return JSONResponse({'detail': '任务配置已停用或发生变化'}, status_code=409)
        execution_id, lease_id = uuid4(), uuid4()
        lease_token = derive_lease_token(worker['worker_id'], lease_id)
        policy_digest = payload_digest(task['policy'])
        expires = datetime.now(timezone.utc) + timedelta(seconds=body.lease_seconds)
        conn.execute("INSERT INTO executions(id,task_id,kind,status,actor_id,actor_name,config_version,policy_digest,base_sha) VALUES(%s,%s,'worker','running',0,%s,%s,%s,%s)",
                     (execution_id, task['id'], worker['worker_id'], task['policy']['version'], policy_digest, task['base_sha']))
        conn.execute("INSERT INTO worker_leases(id,task_id,execution_id,worker_id,request_key,lease_generation,status,token_hash,policy_digest,base_sha,expires_at) VALUES(%s,%s,%s,%s,%s,%s,'active',%s,%s,%s,%s)",
                     (lease_id, task['id'], execution_id, worker['worker_id'], body.request_key, control['generation'], digest(lease_token), policy_digest, task['base_sha'], expires))
        row = conn.execute("UPDATE tasks SET state='simulating',version=version+1,execution_id=%s,updated_at=now() WHERE id=%s RETURNING *", (execution_id, task['id'])).fetchone()
        event_key = 'worker-claim-' + str(lease_id)
        event_hash = payload_digest({'lease_id': str(lease_id), 'execution_id': str(execution_id), 'worker_id': worker['worker_id']})
        conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,0,%s,'worker.claim','ready','simulating',%s,%s,%s)",
                     (task['id'], event_key, event_hash, worker['worker_id'], row['version'], execution_id, Jsonb({'external_execution': True, 'lease_id': str(lease_id), 'claim_digest': payload_digest(body.model_dump(mode='json'))})))
        audit(conn, worker, 'worker.claim', task['id'], {'lease_id': str(lease_id), 'execution_id': str(execution_id), 'worker_id': worker['worker_id'], 'generation': control['generation']})
        return {'replayed': False, 'lease': {'id': lease_id, 'task_id': task['id'], 'execution_id': execution_id, 'worker_id': worker['worker_id'], 'status': 'active', 'lease_generation': control['generation'], 'base_sha': task['base_sha'], 'expires_at': expires}, 'lease_token': lease_token}


@app.post('/internal/worker/leases/{lease_id}/heartbeat')
def worker_heartbeat(lease_id: UUID, request: Request, worker=Depends(worker_gate)):
    token = worker_lease_token(request)
    try:
        extension = int(request.headers.get('x-fde-lease-seconds', '120'))
    except ValueError:
        raise HTTPException(400, '租约延长时间无效') from None
    if extension < 15 or extension > 600:
        raise HTTPException(400, '租约延长时间无效')
    with app.state.pool.connection() as conn:
        control = worker_control(conn)
        lease = conn.execute('SELECT * FROM worker_leases WHERE id=%s AND worker_id=%s FOR UPDATE', (lease_id, worker['worker_id'])).fetchone()
        if not lease or not secrets.compare_digest(lease['token_hash'], digest(token)):
            raise HTTPException(401, '租约凭据无效')
        stale = stale_worker_response(conn, worker, control, lease)
        if stale is not None:
            return stale
        current_worker_task(conn, lease)
        row = conn.execute("UPDATE worker_leases SET heartbeat_at=now(),expires_at=now()+(%s * interval '1 second') WHERE id=%s RETURNING id,expires_at,heartbeat_at", (extension, lease_id)).fetchone()
        audit(conn, worker, 'worker.heartbeat', lease['task_id'], {'lease_id': str(lease_id)})
        return {'ok': True, 'lease': row}


@app.post('/internal/worker/leases/{lease_id}/result')
def worker_result(lease_id: UUID, body: WorkerResult, request: Request, worker=Depends(worker_gate)):
    token = worker_lease_token(request)
    if payload_digest(body.result) != body.result_digest:
        raise HTTPException(422, '结果摘要不匹配')
    if len(json.dumps(body.model_dump(mode='json'), separators=(',', ':')).encode()) > 65536:
        raise HTTPException(413, '执行结果超过大小上限')
    receipt_digest = payload_digest(body.model_dump(mode='json'))
    with app.state.pool.connection() as conn:
        control = worker_control(conn)
        lease = conn.execute('SELECT * FROM worker_leases WHERE id=%s AND worker_id=%s FOR UPDATE', (lease_id, worker['worker_id'])).fetchone()
        if not lease or not secrets.compare_digest(lease['token_hash'], digest(token)):
            raise HTTPException(401, '租约凭据无效')
        if lease['status'] == 'completed' and (control['frozen'] or lease['lease_generation'] != control['generation']):
            raise HTTPException(409, '租约已失效')
        if lease['status'] == 'completed':
            if lease['result'].get('receipt_digest') == receipt_digest:
                return {'ok': True, 'replayed': True}
            raise HTTPException(409, '重复回调内容不一致')
        stale = stale_worker_response(conn, worker, control, lease)
        if stale is not None:
            return stale
        if body.base_sha != lease['base_sha']:
            raise HTTPException(409, '回调基线与任务不匹配')
        task = current_worker_task(conn, lease)
        result = {'success': body.success, 'base_sha': body.base_sha, 'patch_digest': body.patch_digest, 'result_digest': body.result_digest, 'receipt_digest': receipt_digest, 'payload': body.result}
        conn.execute("UPDATE worker_leases SET status='completed',finished_at=now(),result=%s WHERE id=%s", (Jsonb(result), lease_id))
        conn.execute("UPDATE executions SET status='completed',finished_at=now(),result=%s WHERE id=%s AND status='running'", (Jsonb(result), lease['execution_id']))
        row = conn.execute("UPDATE tasks SET state='review',version=version+1,updated_at=now() WHERE id=%s RETURNING *", (task['id'],)).fetchone()
        event_hash = payload_digest(result)
        conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,0,%s,'worker.result','simulating','review',%s,%s,%s)",
                     (task['id'], 'worker-result-' + str(lease_id), event_hash, worker['worker_id'], row['version'], lease['execution_id'], Jsonb({'external_execution': True, 'success': body.success, 'patch_digest': body.patch_digest})))
        audit(conn, worker, 'worker.result', task['id'], {'lease_id': str(lease_id), 'execution_id': str(lease['execution_id']), 'success': body.success, 'patch_digest': body.patch_digest})
        return {'ok': True, 'replayed': False, 'task': row}


@app.post('/internal/worker/leases/{lease_id}/cancel')
def worker_cancel(lease_id: UUID, body: WorkerCancel, request: Request, worker=Depends(worker_gate)):
    token = worker_lease_token(request)
    if not body.reason.strip():
        raise HTTPException(422, '请填写取消原因')
    with app.state.pool.connection() as conn:
        control = worker_control(conn)
        lease = conn.execute('SELECT * FROM worker_leases WHERE id=%s AND worker_id=%s FOR UPDATE', (lease_id, worker['worker_id'])).fetchone()
        if not lease:
            raise HTTPException(404, '租约不存在')
        if not secrets.compare_digest(lease['token_hash'], digest(token)):
            raise HTTPException(401, '租约凭据无效')
        if lease['status'] == 'cancelled' and lease['result'].get('source') == 'worker.cancel':
            if lease['result'].get('reason') != body.reason:
                raise HTTPException(409, '重复取消内容不一致')
            return {'ok': True, 'replayed': True, 'status': 'cancelled', 'reconciliation_required': True}
        stale = stale_worker_response(conn, worker, control, lease)
        if stale is not None:
            return stale
        task = conn.execute('SELECT * FROM tasks WHERE id=%s FOR UPDATE', (lease['task_id'],)).fetchone()
        if not task or task['execution_id'] != lease['execution_id'] or task['state'] != 'simulating':
            raise HTTPException(409, '任务执行批次已变化')
        conn.execute("UPDATE worker_leases SET status='cancelled',finished_at=now(),result=%s WHERE id=%s", (Jsonb({'cancelled': True, 'reason': body.reason, 'source': 'worker.cancel'}), lease_id))
        conn.execute("UPDATE executions SET status='invalidated',finished_at=now(),result=%s WHERE id=%s AND status='running'", (Jsonb({'cancelled': True}), lease['execution_id']))
        row = conn.execute("UPDATE tasks SET state='cancelled',version=version+1,execution_id=NULL,updated_at=now() WHERE id=%s AND state='simulating' RETURNING *", (task['id'],)).fetchone()
        if row:
            data = {'lease_id': str(lease_id), 'reconciliation_required': True}
            conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,0,%s,'worker.cancel','simulating','cancelled',%s,%s,%s)", (task['id'], 'worker-cancel-' + str(lease_id), payload_digest(data), worker['username'], row['version'], lease['execution_id'], Jsonb(data)))
            audit(conn, worker, 'worker.cancel', task['id'], {'lease_id': str(lease_id), 'reason': body.reason})
        return {'ok': True, 'replayed': False, 'status': 'cancelled', 'task': row, 'reconciliation_required': True}


@app.get('/api/audit')
def audit_list(project_id: int = Query(default=1, ge=1), actor=Depends(identity)):
    require_project(actor, project_id, 40)
    with app.state.pool.connection() as conn:
        return conn.execute(
            'SELECT a.* FROM audit_logs a LEFT JOIN tasks t ON t.id=a.task_id '
            'WHERE COALESCE(t.project_id,a.project_id)=%s ORDER BY a.id DESC LIMIT 100',
            (project_id,),
        ).fetchall()


@app.get('/api/audit/query')
def audit_query(
    project_id: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    before_id: int | None = Query(default=None, ge=1),
    result: str | None = Query(default=None, min_length=1, max_length=40, pattern=r'^[a-z][a-z0-9_.-]*$'),
    action_prefix: str | None = Query(default=None, min_length=1, max_length=80, pattern=r'^[a-z][a-z0-9_.-]*$'),
    actor=Depends(identity),
):
    """Read-only, stable-keyset audit search for operator reconciliation."""
    require_project(actor, project_id, 40)
    # Earlier task actions sometimes recorded the preview project's default ID.
    clauses = ['COALESCE(t.project_id,a.project_id)=%s']
    params: list[object] = [project_id]
    if before_id is not None:
        clauses.append('a.id < %s')
        params.append(before_id)
    if result is not None:
        clauses.append('a.result = %s')
        params.append(result)
    if action_prefix is not None:
        clauses.append('starts_with(a.action, %s)')
        params.append(action_prefix)
    params.append(limit + 1)
    sql = ('SELECT a.* FROM audit_logs a LEFT JOIN tasks t ON t.id=a.task_id WHERE ' + ' AND '.join(clauses)
           + ' ORDER BY a.id DESC LIMIT %s')
    with app.state.pool.connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        'items': rows,
        'next_before_id': rows[-1]['id'] if has_more and rows else None,
        'limit': limit,
        'has_more': has_more,
    }


class FreezeAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    frozen: bool
    reason: str = Field(min_length=1, max_length=240)


@app.post('/api/control/freeze')
def control_freeze(body: FreezeAction, actor=Depends(write_identity)):
    require_project(actor, 1, 40)
    if preview_readonly():
        raise HTTPException(423, '当前为只读预览')
    if not body.reason.strip():
        raise HTTPException(422, '请填写冻结或恢复原因')
    with app.state.pool.connection() as conn:
        conn.execute('UPDATE control_settings SET frozen=%s,reason=%s,generation=generation+1 WHERE id=1', (body.frozen, body.reason.strip()))
        invalidated = []
        if body.frozen:
            invalidated = conn.execute("UPDATE worker_leases SET status='cancelled',finished_at=now(),result=%s WHERE status='active' RETURNING id,task_id,execution_id", (Jsonb({'cancelled': True, 'reason': body.reason.strip(), 'source': 'control.freeze'}),)).fetchall()
            for lease in invalidated:
                conn.execute("UPDATE executions SET status='invalidated',finished_at=now(),result=%s WHERE id=%s AND status='running'", (Jsonb({'cancelled': True, 'reason': 'control.freeze'}), lease['execution_id']))
                row = conn.execute("UPDATE tasks SET state='frozen',execution_id=NULL,version=version+1,updated_at=now() WHERE id=%s AND execution_id=%s AND state='simulating' RETURNING version", (lease['task_id'], lease['execution_id'])).fetchone()
                if row:
                    event_key = 'worker-freeze-' + str(lease['id'])
                    event_hash = payload_digest({'lease_id': str(lease['id']), 'reason': body.reason.strip()})
                    conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,old_state,new_state,version,execution_id,data) VALUES(%s,%s,%s,%s,%s,'worker.freeze','simulating','frozen',%s,%s,%s)", (lease['task_id'], event_key, event_hash, actor['id'], actor['username'], row['version'], lease['execution_id'], Jsonb({'external_execution': True, 'lease_id': str(lease['id'])})))
        audit(conn, actor, 'control.freeze' if body.frozen else 'control.unfreeze', data={'reason': body.reason, 'invalidated_worker_leases': len(invalidated)})
    return {'ok': True}


class SupervisorOffer(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: UUID = Field(strict=False)
    head_sha: str = Field(pattern=r'^[0-9a-f]{40}$')
    patch_digest: str = Field(pattern=r'^[0-9a-f]{64}$')


class SupervisorResolve(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    capability: str = Field(min_length=10, max_length=4095)


def supervisor_coordinator():
    from .p3_supervisor import P3Supervisor
    cfg = app.state.settings
    if not cfg.get('supervisor_bridge_enabled', False) or not cfg.get('worker_enabled', False):
        raise HTTPException(404, '监督连接尚未启用')
    try:
        key = base64.b64decode(cfg.get('supervisor_bridge_key', ''), validate=True)
        assert len(key) == 32
    except (ValueError, AssertionError):
        raise HTTPException(503, '监督连接配置无效') from None
    resources = (cfg.get('resident', {}).get('resources')
                 or cfg.get('supervisor_resources', {}))
    return P3Supervisor(app.state.pool, key=key, resources=resources,
                        default_test_image=cfg.get('default_test_image', ''))


@app.post('/internal/worker/leases/{lease_id}/supervisor')
def worker_supervisor_offer(lease_id: UUID, body: SupervisorOffer, request: Request, worker=Depends(worker_gate)):
    from .gitlab_mr import MRConflict, TaskRevoked
    broker = supervisor_coordinator()
    tokens = app.state.settings.get('worker_tokens', {})
    if (worker['worker_id'] not in tokens or len(tokens[worker['worker_id']]) < 32
            or len(set(tokens.values())) != len(tokens)):
        raise HTTPException(403, '监督任务要求Worker独立身份凭据')
    try:
        return broker.issue(lease_id=lease_id, worker_id=worker['worker_id'],
            lease_token_hash=digest(worker_lease_token(request)), request_id=body.request_id,
            head_sha=body.head_sha, patch_digest=body.patch_digest)
    except TaskRevoked:
        raise HTTPException(403, '监督任务授权已失效') from None
    except MRConflict:
        raise HTTPException(409, '监督任务执行绑定冲突') from None
    except ValueError:
        raise HTTPException(422, '监督任务资源配置无效') from None


@app.post('/internal/supervisor/authorize')
def supervisor_authorize(body: SupervisorResolve, request: Request):
    from .gitlab_mr import MRConflict, TaskRevoked
    from .supervisor_capability import rpc_credential
    broker = supervisor_coordinator()
    if not secrets.compare_digest(request.headers.get('x-fde-bridge-auth', ''), rpc_credential(broker.key)):
        raise HTTPException(401, '监督连接身份校验失败')
    try:
        return broker.resolve(body.capability)
    except (TaskRevoked, MRConflict, ValueError):
        raise HTTPException(403, '监督任务授权已失效') from None


@app.get('/')
def home():
    return FileResponse(BASE / 'static/index.html')


from .feishu_route import register as register_feishu_intake
from .product_console import mount_product_console
# Resolve the current provider at request time so tests and deployments share
# the same authenticated GitLab path; registration alone never enables intake.
register_feishu_intake(app, lambda *args, **kwargs: git_request(*args, **kwargs))
if not product_runtime.enabled():
    mount_product_console(app)

app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')
