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


_V2_SANDBOX_ALLOWED_BINS = {'python', 'python3', 'pytest', 'node', 'npm', 'go', 'sh'}
_V2_SANDBOX_IMG_CACHE: dict[str, str] = {}


def _resolve_v2_sandbox_image(c: Coordinator, docker_bin: str) -> str:
    """Prefer dedicated `fde-v2-sandbox:local` (Python3 + Node20, zero secrets) when present, preserving v1 pinned digest."""
    preferred = os.environ.get('FDE_V2_SANDBOX_IMAGE', 'fde-v2-sandbox:local').strip()
    fallback = str(c.cfg.get('test_image') or 'fde-runtime:local')
    if not preferred or preferred == fallback:
        return fallback
    cached = _V2_SANDBOX_IMG_CACHE.get(preferred)
    if cached:
        return cached
    import subprocess as _sp
    try:
        r = _sp.run([docker_bin, 'image', 'inspect', preferred], capture_output=True, timeout=5)
        chosen = preferred if r.returncode == 0 else fallback
    except Exception:
        chosen = fallback
    _V2_SANDBOX_IMG_CACHE[preferred] = chosen
    return chosen


def _run_v2_networkless_sandbox(c: Coordinator, payload_obj: dict) -> dict:
    """FR-002: Execute v2 unit tests inside an ephemeral `--network none --read-only` Docker container with HMAC receipt."""
    import hashlib
    import shutil
    import subprocess
    import time
    from uuid import uuid4

    files = payload_obj.get('files')
    command = payload_obj.get('command')
    timeout_s = max(10, min(90, int(payload_obj.get('timeout_seconds') or 45)))
    if not isinstance(files, dict) or not files:
        raise ValueError('files map required')
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
        raise ValueError('command list required')
    bin_name = Path(command[0]).name
    if bin_name not in _V2_SANDBOX_ALLOWED_BINS:
        raise ValueError(f'disallowed test binary: {bin_name}')

    total_bytes = 0
    digest_h = hashlib.sha256()
    run_id = uuid4().hex
    state_root = Path(c.cfg['state']).resolve()
    sandbox_root = state_root / 'v2-sandbox'
    sandbox_root.mkdir(parents=True, exist_ok=True)
    run_dir = (sandbox_root / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sandbox_root, 0o755)
    os.chmod(run_dir, 0o755)

    t0 = time.monotonic()
    try:
        for rel_path in sorted(files.keys()):
            val = files[rel_path]
            if not isinstance(rel_path, str) or not isinstance(val, str):
                raise ValueError('invalid file entry')
            if rel_path.startswith('/') or '..' in Path(rel_path).parts:
                raise ValueError(f'unsafe relative path: {rel_path}')
            raw = val.encode('utf-8')
            total_bytes += len(raw)
            if total_bytes > 4 * 1024 * 1024:
                raise ValueError('sandbox payload exceeds 4MB limit')
            target = (run_dir / rel_path).resolve()
            if not target.is_relative_to(run_dir):
                raise ValueError(f'path escape: {rel_path}')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            os.chmod(target, 0o644)
            digest_h.update(rel_path.encode('utf-8') + b'\0' + raw + b'\0')

        files_digest = digest_h.hexdigest()
        state_vol = str(c.cfg.get('state_volume') or '').strip()
        docker_bin = str(c.cfg.get('docker') or '/usr/local/bin/docker')
        sandbox_image = _resolve_v2_sandbox_image(c, docker_bin)

        # Execute inside a true networkless, read-only, zero-capability ephemeral Docker container!
        if state_vol and Path(docker_bin).is_file():
            mount_workdir = f'/v2state/v2-sandbox/{run_id}'
            docker_cmd = [
                docker_bin, 'run', '--rm',
                '--network', 'none',
                '--read-only',
                '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m',
                '--cpus', '1.0',
                '--memory', '384m',
                '--pids-limit', '64',
                '-v', f'{state_vol}:/v2state:ro',
                '-w', mount_workdir,
                '-e', 'HOME=/tmp',
                '-e', 'PYTHONDONTWRITEBYTECODE=1',
                '-e', 'LANG=C.UTF-8',
                sandbox_image,
                *command,
            ]
            sandbox_mode = 'supervisor_networkless_container'
            try:
                proc = subprocess.run(
                    docker_cmd,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=timeout_s,
                )
                combined = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
                passed = proc.returncode == 0
            except subprocess.TimeoutExpired:
                passed = False
                combined = f'无网只读容器单元测试超时 ({timeout_s}s)'
        else:
            # Fallback to isolated subprocess inside supervisor container (zero DB / zero secrets)
            sandbox_mode = 'supervisor_isolated_process'
            safe_env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp', 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
            try:
                proc = subprocess.run(
                    command,
                    cwd=str(run_dir),
                    env=safe_env,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=timeout_s,
                )
                combined = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
                passed = proc.returncode == 0
            except subprocess.TimeoutExpired:
                passed = False
                combined = f'隔离单元测试超时 ({timeout_s}s)'

        if not combined:
            combined = 'OK' if passed else 'test failed with empty output'
        if passed:
            out_text = combined[-2500:]
        else:
            compacted_lines = [
                (ln[:320] + ' ...[truncated]... ' + ln[-80:]) if len(ln) > 450 else ln
                for ln in combined.splitlines()
            ]
            out_text = '\n'.join(compacted_lines)[-6000:]

        out_sha = hashlib.sha256(out_text.encode('utf-8')).hexdigest()
        sig_msg = f"v2-sandbox:{files_digest}:{json.dumps(command, ensure_ascii=False)}:{int(passed)}:{out_sha}".encode('utf-8')
        receipt_sig = hmac.new(c.service.key, sig_msg, hashlib.sha256).hexdigest()
        return {
            'passed': passed,
            'output': out_text,
            'duration_ms': int((time.monotonic() - t0) * 1000),
            'sandbox_mode': sandbox_mode,
            'files_digest': files_digest,
            'receipt_sig': receipt_sig,
        }
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


@app.post('/v2/sandbox-test')
async def v2_sandbox_test(request: Request):
    """FR-002: Authenticated v2 unit test execution endpoint inside networkless read-only Docker sandbox."""
    from starlette.concurrency import run_in_threadpool
    c = app.state.coordinator
    if not hmac.compare_digest(request.headers.get('x-fde-broker-auth', ''), c.broker_secret):
        return JSONResponse({'error': 'supervisor auth required'}, status_code=401)
    try:
        body = await request.body()
        payload_obj = json.loads(body.decode('utf-8'))
        if not isinstance(payload_obj, dict):
            return JSONResponse({'error': 'json object required'}, status_code=400)
        res = await run_in_threadpool(_run_v2_networkless_sandbox, c, payload_obj)
        return JSONResponse(res, headers={'Cache-Control': 'no-store'})
    except ValueError as exc:
        return JSONResponse({'error': str(exc)}, status_code=422)
    except Exception as exc:
        return JSONResponse({'error': f'{type(exc).__name__}: {exc}'}, status_code=500)
