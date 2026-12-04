"""Independent scoped gateway; does not deploy the preview's newer core schema."""
import base64
import json
import re
import secrets
from urllib.parse import quote
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
import httpx
from starlette.concurrency import run_in_threadpool

from . import main as api
from .execution_service import lifespan
from .execution_guard import ResourcePolicy
from .gitlab_mr import TaskRevoked
from .intake_execution import IntakeExecution, check_link
from .resident_policy import eligible, PROVENANCE
from .supervisor_capability import decode_capability, rpc_credential
from . import product_runtime

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.router.routes.extend(r for r in api.app.routes
                        if r.path.startswith(('/internal/worker/', '/internal/supervisor/')))


def git_get(path, project_id=2):
    cfg = app.state.settings
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False,
            headers={'Authorization': 'Bearer ' + cfg['gitlab_read_token']}) as client:
        response = client.get(cfg['gitlab_internal'] + '/api/v4/projects/'+str(project_id) + path)
        if response.status_code != 200:
            raise TaskRevoked('current GitLab authorization unavailable')
        return response.json()


def resource_config(cfg, project_id, parent_policy=None, default_image=''):
    resources = cfg.get('resources')
    if resources is None:
        base = dict(cfg['resource'])
    else:
        resource = resources.get(str(project_id))
        if resource is None:
            raise TaskRevoked('project has no configured execution resource')
        base = dict(resource)
    pol = parent_policy if isinstance(parent_policy, dict) else {}
    repo = base.get('repository') or pol.get('repository') or ''
    slug = repo.replace('/', '-') or f'project-{project_id}'
    base.setdefault('worker_id', 'resident-worker')
    base.setdefault('work_dir', pol.get('work_dir') or f'/var/lib/fde-agent/workspaces/{slug}')
    if 'allowed_paths' not in base and pol.get('allowed_paths'):
        base['allowed_paths'] = list(pol['allowed_paths'])
    if 'command' not in base:
        cmd = pol.get('command') or pol.get('test_command')
        if cmd:
            base['command'] = list(cmd)
    base.setdefault('timeout_seconds', int(pol.get('timeout_seconds') or 180))
    base.setdefault('concurrency', 1)
    if not base.get('image_digest'):
        base['image_digest'] = pol.get('image_digest') or default_image
    base.setdefault('revision', int(pol.get('version') or 1))
    mod_key = pol.get('module_key')
    mods = pol.get('modules') if isinstance(pol.get('modules'), list) else []
    if mod_key and mods:
        matched_mod = next((m for m in mods if isinstance(m, dict) and m.get('key') == mod_key), None)
        if matched_mod:
            owner_id = (matched_mod.get('owner') or {}).get('id')
            reviewer_id = (matched_mod.get('reviewer') or {}).get('id')
            if isinstance(owner_id, int) and owner_id > 0:
                base['owner_id'] = owner_id
            if isinstance(reviewer_id, int) and reviewer_id > 0:
                base['reviewer_id'] = reviewer_id
    return base


def _auth_ref(resident_cfg):
    return str(resident_cfg.get('authorization_ref') or 'fde-resident-policy-v1')


def baseline(project_id, branch_name):
    branch = git_get('/repository/branches/'+quote(branch_name,safe=''), project_id)
    if branch.get('protected') is not True or branch.get('name') != branch_name:
        raise TaskRevoked('default branch protection changed')
    return branch.get('commit', {}).get('id')


def current_task(task_id):
    cfg = app.state.settings
    with app.state.pool.connection() as conn:
        row = conn.execute('SELECT t.*,l.grant_data FROM tasks t JOIN intake_execution_links l ON l.task_id=t.id WHERE t.id=%s', (task_id,)).fetchone()
        if not row or row['grant_data'].get('provenance') != PROVENANCE:
            raise TaskRevoked('resident grant required')
        if row['grant_data'].get('authorization_ref') != _auth_ref(cfg['resident']):
            raise TaskRevoked('resident policy instance differs')
        parent = conn.execute('SELECT * FROM tasks WHERE id=%s', (row['policy']['parent_intake_id'],)).fetchone()
        if not parent or not eligible(parent, cfg['resident']):
            raise TaskRevoked('resident admission no longer current')
        check_link(conn, row)
    internal_project_id = int(row['project_id'])
    gitlab_project_id = int(row['policy'].get('gitlab_project_id', internal_project_id))
    resource = row['grant_data']['resource']
    configured = ResourcePolicy.model_validate_json(
        json.dumps(resource_config(cfg['resident'], internal_project_id, parent['policy'], cfg.get('default_test_image', '')))
    ).model_dump(mode='json')
    if resource != configured:
        raise TaskRevoked('resource configuration changed')
    project_branch = row['policy'].get('default_branch','main')
    for uid, name, level in ((row['creator_id'], row['creator_name'], 30),
                            (resource['owner_id'], None, 30), (resource['reviewer_id'], None, 40)):
        member = git_get('/members/all/' + str(uid), gitlab_project_id)
        if (member.get('id') != uid or member.get('state') != 'active' or member.get('bot', False)
                or member.get('access_level', 0) < level
                or (name is not None and member.get('username') != name)):
            raise TaskRevoked('current human membership denied')
    if baseline(gitlab_project_id, project_branch) != row['base_sha']:
        raise TaskRevoked('project baseline changed')
    return row


@app.middleware('http')
async def boundary(request: Request, call_next):
    if request.headers.get('host') != '127.0.0.1:18094' or request.headers.get('origin'):
        return JSONResponse({'detail': 'Local execution boundary denied'}, status_code=400)
    if product_runtime.enabled():
        app.state.settings = api.app.state.settings = product_runtime.read_role("gateway")
    cfg = app.state.settings
    path = request.url.path
    if path == '/health' and request.method == 'GET':
        return await call_next(request)
    resident = cfg.get('resident', {})
    if not resident.get('enabled'):
        return JSONResponse({'detail': 'Resident execution disabled'}, status_code=503)
    if request.headers.get('content-encoding'):
        return JSONResponse({'detail': 'Encoding denied'}, status_code=415)
    if path.startswith('/internal/resident/'):
        expected = cfg['resident_token']
        supplied = request.headers.get('x-fde-resident-auth', '')
    elif path.startswith('/internal/worker/'):
        worker = request.headers.get('x-fde-worker-id', '')
        expected = cfg['worker_tokens'].get(worker, '')
        supplied = request.headers.get('x-fde-worker-auth', '')
        resources = resident.get('resources')
        resource_values = resources.values() if resources is not None else (resident['resource'],)
        allowed_workers = {resource.get('worker_id') or 'resident-worker' for resource in resource_values}
        if worker not in allowed_workers:
            expected = ''
    elif path == '/internal/supervisor/authorize':
        expected = rpc_credential(base64.b64decode(cfg['supervisor_bridge_key']))
        supplied = request.headers.get('x-fde-bridge-auth', '')
    else:
        return JSONResponse({'detail': 'Route denied'}, status_code=404)
    if not expected or not secrets.compare_digest(expected, supplied):
        return JSONResponse({'detail': 'Execution identity denied'}, status_code=401)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 65536:
            return JSONResponse({'detail': 'Body limit exceeded'}, status_code=413)
    request._body = bytes(raw)
    try:
        if path.startswith('/internal/worker/'):
            if path == '/internal/worker/claim' and request.method == 'POST':
                task_id = UUID(json.loads(raw)['task_id'])
            else:
                match = re.fullmatch(r'/internal/worker/leases/([a-fA-F0-9-]{36})/(heartbeat|result|cancel|supervisor)', path)
                if not match:
                    raise TaskRevoked('explicit lease scope required')
                with app.state.pool.connection() as conn:
                    lease = conn.execute('SELECT task_id,worker_id FROM worker_leases WHERE id=%s', (UUID(match[1]),)).fetchone()
                if not lease or lease['worker_id'] != worker:
                    raise TaskRevoked('lease identity differs')
                task_id = lease['task_id']
            await run_in_threadpool(current_task, task_id)
        elif path == '/internal/supervisor/authorize':
            claims = decode_capability(json.loads(raw)['capability'], base64.b64decode(cfg['supervisor_bridge_key']))
            await run_in_threadpool(current_task, claims.task_id)
        response = await call_next(request)
    except (TaskRevoked, ValueError, TypeError, KeyError, httpx.HTTPError):
        return JSONResponse({'detail': 'Current scoped authorization denied'}, status_code=409)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/health')
def health():
    with app.state.pool.connection() as conn:
        conn.execute('SELECT 1')
    return {'status': 'ok', 'resident_codegen': True, 'mode': 'explicit-future-task-only',
            'enabled': app.state.settings['resident']['enabled']}


@app.get('/internal/resident/poll')
def poll():
    cfg = app.state.settings['resident']
    resources = cfg.get('resources')
    project_ids = None
    if resources is not None:
        if not isinstance(resources, dict) or any(
            not isinstance(key, str) or not re.fullmatch(r'[1-9][0-9]{0,9}', key)
            or int(key) > 2147483647 for key in resources
        ):
            raise HTTPException(503, 'Invalid configured project registry')
        project_ids = [int(key) for key in resources]
        if not project_ids:
            return {'tasks': []}
    allow_any = bool(cfg.get('allow_any_bound_member', False))
    with app.state.pool.connection() as conn:
        rows = conn.execute("""
            SELECT t.* FROM tasks t
            WHERE t.source='feishu-intake' AND t.state='new' AND t.execution_id IS NULL
              AND t.created_at>=%s AND (%s OR t.creator_id=%s) AND starts_with(t.title,'FDE-AUTO ')
              AND (%s::integer[] IS NULL OR t.project_id=ANY(%s::integer[]))
              AND NOT EXISTS (SELECT 1 FROM intake_execution_links l WHERE l.parent_id=t.id)
            ORDER BY t.created_at,t.id LIMIT 50
        """, (cfg['not_before'], allow_any, cfg.get('creator_id', 0), project_ids, project_ids)).fetchall()
    return {'tasks': [{k: r[k] for k in ('id', 'title', 'description', 'base_sha', 'policy')}
                      for r in rows if eligible(r, cfg)]}


class Admit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    parent_id: UUID


class CancelledReconcile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    parent_id: UUID
    task_id: UUID
    lease_id: UUID


@app.post('/internal/resident/admit')
def admit(body: Admit):
    cfg = app.state.settings['resident']
    with app.state.pool.connection() as conn:
        row = conn.execute('SELECT * FROM tasks WHERE id=%s', (body.parent_id,)).fetchone()
    if not row or not eligible(row, cfg):
        raise HTTPException(403, 'Explicit future-task admission required')
    internal_project_id = int(row['project_id'])
    gitlab_project_id = int(row['policy'].get('gitlab_project_id', internal_project_id))
    branch_name = row['policy'].get('default_branch','main')
    service = IntakeExecution(app.state.pool,
        member_provider=lambda uid: git_get('/members/all/' + str(uid), gitlab_project_id),
        baseline_provider=lambda _pid: baseline(gitlab_project_id, branch_name))
    result = service.create(
        body.parent_id,
        resource=ResourcePolicy.model_validate_json(
            json.dumps(resource_config(cfg, internal_project_id, row['policy'], app.state.settings.get('default_test_image', '')))
        ),
        authorization_ref=_auth_ref(cfg),
        generation_mode='resident',
    )
    current_task(UUID(result['task_id']))
    return result


@app.post('/internal/resident/reconcile-admission')
def reconcile_admission(body: Admit):
    # Operator recovery is deliberately limited to a committed admission with
    # no execution effects. Claim/result/publication uncertainty is not replayed.
    with app.state.pool.connection() as conn:
        link = conn.execute('SELECT task_id FROM intake_execution_links WHERE parent_id=%s', (body.parent_id,)).fetchone()
    if not link:
        raise HTTPException(409, 'Existing admission required')
    task = current_task(link['task_id'])
    with app.state.pool.connection() as conn:
        task = conn.execute('SELECT * FROM tasks WHERE id=%s FOR SHARE', (task['id'],)).fetchone()
        if (task['state'] != 'ready' or task['version'] != 1 or task['execution_id'] is not None
                or any(conn.execute('SELECT count(*) AS n FROM '+table+' WHERE task_id=%s',
                       (task['id'],)).fetchone()['n'] for table in ('worker_leases', 'executions', 'external_actions'))):
            raise HTTPException(409, 'Execution effects require separate reconciliation')
        parent = conn.execute('SELECT * FROM tasks WHERE id=%s', (body.parent_id,)).fetchone()
    result = admit(body)
    if result.get('replayed') is not True or UUID(result['task_id']) != task['id']:
        raise HTTPException(409, 'Existing admission replay required')
    return {'task_id': result['task_id'], 'replayed': True,
            'parent': {k: parent[k] for k in ('id', 'title', 'description', 'base_sha')}}


@app.post('/internal/resident/reconcile-cancelled')
def reconcile_cancelled(body: CancelledReconcile):
    """Read-only proof that worker cancellation reached a terminal safe state."""
    with app.state.pool.connection() as conn:
        parent = conn.execute(
            "SELECT id,state,version,execution_id,source FROM tasks WHERE id=%s",
            (body.parent_id,)).fetchone()
        link = conn.execute(
            "SELECT parent_id,task_id FROM intake_execution_links WHERE parent_id=%s AND task_id=%s",
            (body.parent_id, body.task_id)).fetchone()
        task = conn.execute(
            "SELECT id,source,state,version,execution_id FROM tasks WHERE id=%s",
            (body.task_id,)).fetchone()
        lease = conn.execute(
            "SELECT id,task_id,execution_id,status,result FROM worker_leases WHERE id=%s AND task_id=%s",
            (body.lease_id, body.task_id)).fetchone()
        if not parent or not link or not task or not lease:
            raise HTTPException(409, 'Cancelled task identity does not match')
        execution = conn.execute(
            "SELECT id,task_id,status,result FROM executions WHERE id=%s AND task_id=%s",
            (lease['execution_id'], body.task_id)).fetchone()
        action_count = conn.execute(
            "SELECT count(*) AS n FROM external_actions WHERE task_id=%s",
            (body.task_id,)).fetchone()['n']
        event_count = conn.execute(
            "SELECT count(*) AS n FROM external_action_events e JOIN external_actions a ON a.id=e.action_id WHERE a.task_id=%s",
            (body.task_id,)).fetchone()['n']
    lease_result = lease['result'] or {}
    execution_result = (execution or {}).get('result') or {}
    safe = (
        parent['source'] == 'feishu-intake' and parent['state'] == 'new'
        and parent['execution_id'] is None and task['source'] == 'feishu-linked-execution'
        and task['state'] == 'cancelled' and task['execution_id'] is None
        and lease['status'] == 'cancelled' and lease_result.get('source') == 'worker.cancel'
        and execution is not None and execution['status'] == 'invalidated'
        and execution_result.get('cancelled') is True and action_count == 0 and event_count == 0
    )
    if not safe:
        raise HTTPException(409, 'Cancelled task requires manual reconciliation')
    return {'verified': True, 'terminal': 'cancelled', 'parent_id': str(body.parent_id),
            'task_id': str(body.task_id), 'lease_id': str(body.lease_id),
            'external_actions': 0, 'external_action_events': 0,
            'model_replay': False}
