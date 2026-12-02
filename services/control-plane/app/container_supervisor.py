"""Container test service. Worker receives neither signing nor publication keys."""
from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .container_transport import baseline_ref, fetch_baseline, git, origin, project_git_source, read_config, rpc, secret
from .execution_supervisor import SupervisorError, TrustedGitSnapshot
from .gitlab_mr import MRConflict, TaskRevoked
from .object_ingestion import MAX_UPLOAD
from .publication_entry import host_admission
from .resident_policy import check_resident_plan
from .supervisor_bridge import BridgeRegistry
from .supervisor_capability import rpc_credential
from .supervisor_service import Service, process_lock


class ContainerRegistry(BridgeRegistry):
    def __init__(self, local, cfg):
        # Explicit operator configuration; never inferred from incoming headers.
        from contextvars import ContextVar
        self.local, self.key = local, secret(cfg['bridge_key'])
        self.gateway = origin(cfg['gateway_origin'])
        self.gateway_host = cfg.get('gateway_host', urlsplit(self.gateway).netloc)
        self.context = ContextVar('container_supervisor_request', default=None)

    def fetch(self, capability):
        try:
            return rpc(self.gateway, '/internal/supervisor/authorize', {'capability': capability},
                headers={'Host': self.gateway_host, 'X-FDE-Bridge-Auth': rpc_credential(self.key)},
                timeout=5, limit=16384)
        except Exception:
            raise TaskRevoked('current task authorization unavailable') from None


class Coordinator:
    def __init__(self, cfg):
        self.cfg = cfg
        root = Path(cfg['state'])
        root.mkdir(parents=True, exist_ok=True)
        store = root / 'baseline.git'
        if not store.exists():
            git(cfg.get('git_source', {}), 'init', '--bare', str(store))
        source = TrustedGitSnapshot(store=store, git='/usr/bin/git')
        def baseline_provider(request):
            source_cfg = project_git_source(cfg, request.project_id)
            ref = baseline_ref(source_cfg['branch'], request.project_id)
            return source.read('rev-parse', ref).decode().strip()
        self.service = Service(root=root,
            source=source,
            docker=cfg['docker'], image=cfg['test_image'],
            signing_key=secret(cfg['signing_key']), control_key=os.urandom(32))
        self.service.ingester.baseline_provider = baseline_provider
        self.registry = ContainerRegistry(self.service.registry, cfg)
        self.service.registry = self.registry
        self.service.ingester.authorize = self.registry.authorize
        # Validate the same mapping before accepting requests.
        from .execution_supervisor import DockerSupervisor
        self.service.supervisor = DockerSupervisor(docker=cfg['docker'],
            source=self.service.supervisor.source, root=root / 'execution',
            key=self.service.key, image_digest=cfg['test_image'],
            snapshot_volume=cfg['state_volume'], volume_root=root)
        self.service.recover()
        self.lock = threading.Lock()
        self.broker_secret = secret(cfg['broker_auth']).hex()

    def git_source(self, policy):
        return project_git_source(self.cfg, policy.project_id, repository=policy.repository,
                                  branch=policy.default_branch)

    def act(self, job, action, capability, payload=b'', operation_id=None):
        if not self.cfg.get('enabled', False):
            raise PermissionError('resident testing disabled')
        if not self.lock.acquire(blocking=False):
            raise MRConflict('test service busy')
        try:
            with self.registry.scoped(capability, job):
                grant = self.registry.load(job)
                self.service.supervisor.image = grant.policy.image_digest
                self.service.supervisor.cli('image', 'inspect', grant.policy.image_digest)
                fetch_baseline(self.git_source(grant.policy), self.service.ingester.source.store,
                               grant.request.base_sha, grant.policy.default_branch,
                               project_id=grant.request.project_id)
                if action == 'result':
                    return self.service.authorized_state(job)
                if action == 'admission':
                    result = self.service.authorized_state(job)
                    if result['status'] != 'completed':
                        raise TaskRevoked('successful independent tests required')
                    plan = self.service.ingester.verify_accepted(grant.request, grant.policy)
                    check_resident_plan(plan, self.service.ingester.source.tree(grant.request.base_sha), grant.policy.allowed_paths)
                    current_envelope, binding_envelope = self.service.admission_receipts(job)
                    admission = host_admission(request=grant.request, policy=grant.policy,
                        envelope=current_envelope, key=self.service.key, plan=plan,
                        capability_expires_at=grant.expires_at,binding_envelope=binding_envelope)
                    return {'admission': admission.model_dump(mode='json')}
                if action in ('execute','revalidate'):
                    plan = self.service.ingester.verify_accepted(grant.request, grant.policy)
                    check_resident_plan(plan, self.service.ingester.source.tree(grant.request.base_sha), grant.policy.allowed_paths)
                if action == 'revalidate':
                    return self.service.revalidate(job,operation_id)
                result = self.service.act(job, action, payload)
                if action == 'objects':
                    plan = self.service.ingester.verify_accepted(grant.request, grant.policy)
                    check_resident_plan(plan, self.service.ingester.source.tree(grant.request.base_sha), grant.policy.allowed_paths)
                return result
        finally:
            self.lock.release()


@asynccontextmanager
async def lifespan(app):
    cfg = read_config(os.environ.get('FDE_RUNTIME_FILE', '/run/secrets/runtime.json'))
    Path(cfg['state']).mkdir(parents=True, exist_ok=True)
    with process_lock(Path(cfg['state']) / 'container.lock'):
        app.state.coordinator = Coordinator(cfg)
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware('http')
async def boundary(request, call_next):
    cfg = request.app.state.coordinator.cfg
    if (request.headers.getlist('host') != [urlsplit(origin(cfg['service_origin'])).netloc]
            or request.headers.get('origin') or request.headers.get('transfer-encoding')
            or request.headers.get('content-encoding')):
        return JSONResponse({'error': 'transport rejected'}, status_code=403)
    size = 0
    chunks = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_UPLOAD:
            return JSONResponse({'error': 'body bound exceeded'}, status_code=413)
        chunks.append(chunk)
    request._body = b''.join(chunks)
    return await call_next(request)


@app.get('/health')
def health():
    c = app.state.coordinator
    return {'status': 'ok', 'mode': 'container-scoped-supervisor', 'enabled': c.cfg.get('enabled', False)}


@app.api_route('/v1/jobs/{job}/{action}', methods=['POST', 'GET'])
async def dispatch(job: str, action: str, request: Request):
    import re
    from starlette.concurrency import run_in_threadpool
    if (not re.fullmatch('[0-9a-f]{32}', job) or action not in ('objects', 'execute', 'result', 'admission','revalidate')
            or (request.method == 'GET') != (action == 'result')):
        return JSONResponse({'error': 'route rejected'}, status_code=404)
    c = app.state.coordinator
    auth = request.headers.getlist('authorization')
    if len(auth) != 1 or not auth[0].startswith('FDECapability ') or len(auth[0]) > 4200:
        return JSONResponse({'error': 'scoped authorization required'}, status_code=401)
    if action in ('admission','revalidate') and not hmac.compare_digest(
            request.headers.get('x-fde-broker-auth', ''), c.broker_secret):
        return JSONResponse({'error': 'publication service required'}, status_code=401)
    payload = await request.body()
    if action != 'objects' and payload:
        return JSONResponse({'error': 'empty body required'}, status_code=400)
    operation = request.headers.get('x-fde-revalidation-id')
    if action == 'revalidate' and (not operation or not re.fullmatch('[0-9a-f]{32}',operation)):
        return JSONResponse({'error':'explicit revalidation identity required'},status_code=400)
    try:
        if action == 'revalidate':
            value = await run_in_threadpool(c.act,job,action,auth[0][14:],payload,operation)
        else:
            value = await run_in_threadpool(c.act, job, action, auth[0][14:], payload)
        return JSONResponse(value, headers={'Cache-Control': 'no-store'})
    except TaskRevoked:
        return JSONResponse({'error': 'current authorization rejected'}, status_code=403)
    except PermissionError:
        return JSONResponse({'error': 'disabled'}, status_code=503)
    except (ValueError, MRConflict, SupervisorError) as exc:
        print('supervisor job requires review:', type(exc).__name__, str(exc), flush=True)
        return JSONResponse({'error': 'job requires review'}, status_code=409)
    except Exception:
        return JSONResponse({'error': 'dependency unavailable'}, status_code=503)
