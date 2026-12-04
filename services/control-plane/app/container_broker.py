"""Draft-only publication service. Admission comes from the trusted supervisor."""
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import hmac
import os
from pathlib import Path
import threading
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .container_transport import origin, private_identity, read_config, rpc, secret, validate_project_remote
from .git_publish import BareGitPublisher
from .gitlab_client import RestrictedGitLab
from .gitlab_mr import TaskRevoked
from .mr_journal import PostgresMRJournal
from .publication_entry import HostAdmissionGuard
from .resident_policy import check_resident_plan
from .supervisor_service import process_lock
from .verified_mr import GuardedPublicationWorkflow


def current_authorization(journal, http, pool, request, *, creator_id=34, creator_name='pwl', allow_any_bound_member=False):
    from .resident_policy import PROVENANCE, PREFIX
    if not journal.is_current(request):
        return False
    with pool.connection() as conn:
        row = conn.execute('SELECT p.project_id,p.source,p.title,p.description,p.creator_id,p.creator_name,p.policy,l.grant_data '
            'FROM intake_execution_links l JOIN tasks p ON p.id=l.parent_id WHERE l.task_id=%s',
            (request.task_id,)).fetchone()
    creator_ok = (
        (allow_any_bound_member and isinstance(row['creator_id'], int) and row['creator_id'] > 0 and bool(row['creator_name']))
        or (row['creator_id'] == creator_id and row['creator_name'] == creator_name)
    ) if row else False
    if (not row or row['source'] != 'feishu-intake' or not creator_ok
            or not row['title'].startswith(PREFIX)
            or row['grant_data'].get('provenance') != PROVENANCE):
        return False
    resource = row['grant_data']['resource']
    for uid, name, level in ((row['creator_id'], row['creator_name'], 30),
            (resource['owner_id'], None, 30), (resource['reviewer_id'], None, 40)):
        member, _ = http._request('GET', '/members/all/'+str(uid))
        if (member.get('id') != uid or member.get('state') != 'active' or member.get('bot', False)
                or member.get('access_level', 0) < level or name and member.get('username') != name):
            return False
    branch_name = row['policy'].get('default_branch','main')
    branch, _ = http._request('GET', '/repository/branches/'+quote(branch_name,safe=''))
    return branch.get('protected') is True and branch.get('commit', {}).get('id') == request.base_sha


def publication_project(cfg, writable, policy):
    project_id = policy['project_id']
    if type(project_id) is not int or project_id <= 0:
        raise TaskRevoked('explicit GitLab publication project required')
    project = writable.get(str(project_id), {})
    if (project.get('repository') != policy['repository']
            or project.get('default_branch') != policy['default_branch']):
        raise TaskRevoked('dedicated Draft MR credential or project policy is not configured')
    identities, tokens, users = set(), set(), set()
    shared_role_identity = os.path.normpath(cfg['identity']) if (
        cfg.get('allow_shared_role_identity') is True and isinstance(cfg.get('identity'), str) and cfg.get('identity')
    ) else None
    for settings in writable.values():
        fallback_identity = cfg.get('identity') if (len(writable) == 1 or shared_role_identity) else None
        identity = settings.get('identity', fallback_identity)
        token = settings['publication_token']
        user = settings.get('publication_user_id')
        if (not isinstance(identity, str) or not identity or not isinstance(token, str)
                or token == cfg['gitlab_token'] or type(user) is not int or user <= 0):
            raise TaskRevoked('dedicated Draft MR API and SSH credentials required for each writable project')
        identity = os.path.normpath(identity)
        identity_reused = identity in identities and identity != shared_role_identity
        if identity_reused or token in tokens or user in users:
            raise TaskRevoked('Draft MR publication credentials must not be shared between projects')
        identities.add(identity)
        tokens.add(token)
        users.add(user)

    remote = project.get('git_remote')
    try:
        validate_project_remote(remote, policy['repository'])
    except ValueError:
        raise TaskRevoked('configured publication remote differs from project repository') from None
    identity = project.get('identity', cfg.get('identity'))
    known_hosts = project.get('known_hosts', cfg.get('known_hosts'))
    if not isinstance(known_hosts, str) or not known_hosts:
        raise TaskRevoked('configured publication SSH host verification required')
    return project, identity, known_hosts


def publish(cfg, pool, job, capability, *, recovery_operation_id=None, mr_recovery_operation_id=None):
    writable = {key: project for key, project in (cfg.get('projects') or {}).items()
                if project.get('publication_token')}
    if not writable:
        raise TaskRevoked('dedicated Draft MR API credential is not configured')
    # No Worker-supplied admission, store, URL, token, path or command is used.
    trusted = rpc(cfg['supervisor_origin'], '/v1/jobs/'+job+'/admission', raw=b'',
        headers={'Authorization': 'FDECapability '+capability,
            'X-FDE-Broker-Auth': secret(cfg['broker_auth']).hex()}, timeout=30, limit=65536)
    admission = trusted['admission']
    policy = admission['policy']
    project, identity, known_hosts = publication_project(cfg, writable, policy)
    project_id, remote = policy['project_id'], project['git_remote']
    publisher = BareGitPublisher(store=Path(cfg['supervisor_state'])/'baseline.git',
        remote=remote, configured_remote=remote, key_path=private_identity(identity),
        known_hosts=known_hosts, writes_enabled=True, authorize=None, project_id=project_id)
    guard = HostAdmissionGuard(trusted['admission'], plan_provider=publisher.verify)
    request = guard.request
    if request.request_id.hex != job:
        raise TaskRevoked('supervisor admission belongs to another job')
    plan = publisher.verify(request)
    check_resident_plan(plan, publisher._tree(request.base_sha), policy.get('allowed_paths'))
    journal = PostgresMRJournal(pool, publication_guard=guard)
    http = RestrictedGitLab(origin=cfg['gitlab_origin'], token=cfg['gitlab_token'],
        public_origin=cfg.get('gitlab_public_origin'),
        write_token=project['publication_token'],
        project_id=project_id, project_path=policy['repository'],
        default_branch=policy['default_branch'], writes_enabled=True)
    def current(r):
        return current_authorization(journal, http, pool, r, creator_id=cfg.get('creator_id', 34),
                                     creator_name=cfg.get('creator_name', 'pwl'),
                                     allow_any_bound_member=bool(cfg.get('allow_any_bound_member', False)))
    publisher.authorize = http.authorize = current
    try:
        http.preflight_publication(expected_user_id=project['publication_user_id'], project_bot=True)
        if not current(request):
            raise TaskRevoked('current human membership or baseline rejected')
        if recovery_operation_id is not None:
            from .branch_recovery import recover_branch_once
            recover_branch_once(journal=journal,publisher=publisher,http=http,request=request,
                                operation_id=recovery_operation_id)
        if mr_recovery_operation_id is not None:
            from .mr_recovery import recover_mr_once
            recover_mr_once(journal=journal, http=http, request=request, operation_id=mr_recovery_operation_id,
                            rejection=(cfg.get('mr_recovery_rejections') or {}).get(job))
        changed_paths = [c.path for c in plan.changes]
        result = GuardedPublicationWorkflow(journal=journal, publisher=publisher, http=http,
            claimed_paths=changed_paths).execute(request)
        remote, _ = http._request('GET', '/merge_requests/'+str(result.iid))
        if (result.state != 'opened' or not result.url or remote.get('draft') is not True
                or not str(remote.get('title', '')).startswith('Draft:')):
            raise TaskRevoked('Draft MR confirmation unavailable')

        # Auto-assign matched module owners & reviewers based on actual changed file paths
        routing_info = None
        try:
            from .module_router import resolve_mr_assignment
            with pool.connection() as conn:
                parent_row = conn.execute(
                    'SELECT p.title, p.description, p.policy, p.creator_id, p.creator_name FROM intake_execution_links l '
                    'JOIN tasks p ON p.id=l.parent_id WHERE l.task_id=%s',
                    (request.task_id,),
                ).fetchone()
            if parent_row:
                p_policy = parent_row.get('policy') or {}
                is_reporter = p_policy.get('reporter_role') in ('reporter', 'group_reporter')
                reporter_label = str(p_policy.get('reporter_label') or '').strip()
                actor_info = (
                    {'id': parent_row.get('creator_id'), 'username': parent_row.get('creator_name')}
                    if parent_row.get('creator_id') else None
                )
                assignment = resolve_mr_assignment(
                    p_policy.get('modules', []),
                    changed_paths=changed_paths,
                    title=parent_row.get('title') or '',
                    description=parent_row.get('description') or '',
                    actor=actor_info,
                    actor_is_reporter=is_reporter,
                    reporter_label=reporter_label,
                    fallback_owner=actor_info or ({'id': cfg.get('creator_id'), 'username': cfg.get('creator_name')} if cfg.get('creator_id') else None),
                )
                mr_assign = http.assign_merge_request(
                    result.iid,
                    assignee_ids=assignment['assignee_ids'],
                    reviewer_ids=assignment['reviewer_ids'],
                    routing_note=assignment['summary_markdown'],
                )
                routing_info = {**assignment, 'gitlab_assignment': mr_assign}
        except Exception:
            routing_info = None
        return {'result': asdict(result), 'routing': routing_info}
    finally:
        http.close()


@asynccontextmanager
async def lifespan(app):
    cfg = read_config(os.environ.get('FDE_RUNTIME_FILE', '/run/secrets/runtime.json'))
    origin(cfg['service_origin']); origin(cfg['supervisor_origin']); origin(cfg['gitlab_origin'])
    state = Path(cfg['state']); state.mkdir(parents=True, exist_ok=True)
    with process_lock(state/'broker.lock'):
        with ConnectionPool('', kwargs={**cfg['database'], 'row_factory': dict_row,
                'connect_timeout': 5}, min_size=0, max_size=3, timeout=8) as pool:
            app.state.cfg, app.state.pool, app.state.lock = cfg, pool, threading.Lock()
            yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware('http')
async def boundary(request, call_next):
    cfg = app.state.cfg
    if (request.headers.getlist('host') != [urlsplit(cfg['service_origin']).netloc]
            or request.headers.get('origin') or request.headers.get('transfer-encoding')
            or request.headers.get('content-encoding')):
        return JSONResponse({'error': 'transport rejected'}, status_code=403)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 8192:
            return JSONResponse({'error': 'body bound exceeded'}, status_code=413)
    request._body = bytes(raw)
    return await call_next(request)


@app.get('/health')
def health():
    return {'status': 'ok', 'mode': 'container-draft-only', 'enabled': app.state.cfg.get('enabled', False)}


@app.post('/v1/jobs/{job}/publish')
@app.post('/v1/jobs/{job}/recover-branch')
@app.post('/v1/jobs/{job}/recover-mr')
async def dispatch(job: str, request: Request):
    import re
    from starlette.concurrency import run_in_threadpool
    if not re.fullmatch('[0-9a-f]{32}', job):
        return JSONResponse({'error': 'job rejected'}, status_code=404)
    if not app.state.cfg.get('enabled', False):
        return JSONResponse({'error': 'disabled'}, status_code=503)
    auth = request.headers.getlist('authorization')
    if (len(auth) != 1 or not auth[0].startswith('FDECapability ') or len(auth[0]) > 4200
            or await request.body()):
        return JSONResponse({'error': 'scoped authorization and empty body required'}, status_code=401)
    recovery = request.url.path.rsplit('/', 1)[-1]
    operation = request.headers.get('x-fde-operator-operation','')
    if recovery != 'publish':
        if not hmac.compare_digest(request.headers.get('x-fde-broker-auth',''),secret(app.state.cfg['broker_auth']).hex()):
            return JSONResponse({'error':'operator authorization required'},status_code=401)
        if not re.fullmatch('[0-9a-f]{32}',operation):
            return JSONResponse({'error':'operator operation identity required'},status_code=400)
    if not app.state.lock.acquire(blocking=False):
        return JSONResponse({'error': 'publication busy'}, status_code=409)
    try:
        if recovery != 'publish':
            from uuid import UUID
            key = 'mr_recovery_operation_id' if recovery == 'recover-mr' else 'recovery_operation_id'
            return await run_in_threadpool(publish,app.state.cfg,app.state.pool,job,auth[0][14:],
                                           **{key: UUID(operation)})
        return await run_in_threadpool(publish, app.state.cfg, app.state.pool, job, auth[0][14:])
    except Exception as exc:
        # A failed/lost write is never retried by this handler. PG records intent.
        return JSONResponse({'error': type(exc).__name__, 'reconciliation_required': True}, status_code=409)
    finally:
        app.state.lock.release()
