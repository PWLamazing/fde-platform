"""Authenticated loopback control service for pre-registered local pilot jobs.

No grant-creation or arbitrary-command endpoint. This boundary is separate from
P3; real P3 task/lease identity integration is not enabled by this installation.
"""
import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from uuid import UUID, uuid4

from .execution_guard import ResourcePolicy, verify_receipt, canonical_digest
from .execution_supervisor import DockerSupervisor, SupervisorError, TrustedGitSnapshot
from .gitlab_mr import MRConflict, RepairRequest, TaskRevoked
from .object_ingestion import AcceptedGitSnapshot, MAX_UPLOAD, ObjectIngester, unique_keys
from .protected_keys import load_key


def write_atomic(path, value):
    path = Path(path)
    temporary = path.parent / ('.pending-' + uuid4().hex)
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Grant:
    request: RepairRequest
    policy: ResourcePolicy
    expires_at: int


class JobRegistry:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)

    def load(self, job_id):
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise TaskRevoked('invalid registered job identity')
        path = self.root / (job_id + '.json')
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            raise TaskRevoked('registered job not found')
        try:
            value = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
            if (set(value) != {'schema', 'purpose', 'enabled', 'expires_at', 'request', 'policy'}
                    or type(value['schema']) is not int or value['schema'] != 1
                    or value['purpose'] != 'local-acceptance' or value['enabled'] is not True
                    or type(value['expires_at']) is not int
                    or not int(time.time()) < value['expires_at'] <= int(time.time()) + 86400):
                raise ValueError('invalid grant')
            raw = value['request']
            if set(raw) != {'request_id', 'task_id', 'project_id', 'base_sha', 'head_sha', 'patch_digest'}:
                raise ValueError('invalid request')
            request = RepairRequest(**{**raw, 'request_id': UUID(raw['request_id']), 'task_id': UUID(raw['task_id'])})
            request.validate()
            policy = ResourcePolicy.model_validate_json(json.dumps(value['policy']))
            if request.request_id.hex != job_id:
                raise ValueError('job identity mismatch')
            return Grant(request, policy, value['expires_at'])
        except (ValueError, TypeError, KeyError, AttributeError):
            raise TaskRevoked('registered job is expired or invalid') from None

    def authorize(self, request, policy):
        try:
            grant = self.load(request.request_id.hex)
            return grant.request.digest == request.digest and grant.policy.digest == policy.digest
        except TaskRevoked:
            return False


class Service:
    def __init__(self, *, root, source, docker, image, signing_key, control_key, bridge=None):
        self.root = Path(root).resolve(strict=True)
        for name in ('grants', 'jobs', 'execution', 'ingestion', 'revalidations'):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        self.registry = JobRegistry(self.root / 'grants')
        self.bridge = bridge
        if bridge:
            from .supervisor_bridge import BridgeRegistry
            self.registry = BridgeRegistry(local=self.registry, key=bridge['key'], origin=bridge['origin'])
        self.key, self.control = signing_key, control_key.hex()
        self.key_id = hashlib.sha256(signing_key).hexdigest()[:16]
        self.instance_id = uuid4().hex
        self.lock = threading.Lock()
        self.ingester = ObjectIngester(source=source, root=self.root / 'ingestion', enabled=True,
            baseline_provider=lambda _: source.read('rev-parse', 'refs/heads/main').decode().strip(),
            authorize=self.registry.authorize)
        self.supervisor = DockerSupervisor(docker=docker, source=AcceptedGitSnapshot(self.ingester),
            root=self.root / 'execution', key=signing_key, image_digest=image)
        self.image = image

    def health(self):
        return {'status': 'ok', 'mode': 'P3-validation-bridge' if self.bridge else 'local-acceptance', 'live_worker_enabled': False,
                'key_id': self.key_id, 'instance_id': self.instance_id, 'process_id': os.getpid()}

    def state(self, job_id):
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise TaskRevoked('invalid job identity')
        path = self.root / 'jobs' / (job_id + '.json')
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8'))
        self.registry.load(job_id)
        return {'status': 'registered'}

    def authorized_state(self, job_id):
        grant = self.registry.load(job_id)
        value = self.state(job_id)
        if value.get('request_digest', grant.request.digest) != grant.request.digest:
            raise TaskRevoked('stored job belongs to another repair')
        return value

    def admission_receipts(self, job_id):
        """Choose current tests without replacing the original immutable job."""
        grant = self.registry.load(job_id)
        original = self.authorized_state(job_id)
        if (original.get('status') != 'completed'
                or original.get('policy_digest') != grant.policy.digest):
            raise TaskRevoked('successful original independent tests required')
        folder = self.root/'revalidations'/job_id
        pointer = folder/'current.json'
        if not pointer.exists():
            return original['envelope'], None
        operation = json.loads(pointer.read_text())['operation_id']
        if not isinstance(operation, str) or not re.fullmatch('[0-9a-f]{32}', operation):
            raise TaskRevoked('revalidation identity is invalid')
        renewed = json.loads((folder/(operation+'.json')).read_text())
        if (renewed.get('status') != 'completed' or renewed.get('operation_id') != operation
                or renewed.get('request_digest') != grant.request.digest
                or renewed.get('policy_digest') != grant.policy.digest
                or renewed.get('original_envelope_digest') != canonical_digest(original['envelope'])):
            raise TaskRevoked('current test revalidation is not publishable')
        return renewed['envelope'], original['envelope']

    def revalidate(self, job_id, operation_id):
        """Explicit operator-only retest of the same accepted candidate.

        Caller enforces the broker boundary. An operation is persisted before
        execution, returned on duplicate delivery, and never automatically
        restarted after an unknown outcome. No model or publication is called.
        """
        if not isinstance(operation_id,str) or not re.fullmatch('[0-9a-f]{32}',operation_id):
            raise MRConflict('explicit revalidation identity required')
        if not self.lock.acquire(blocking=False):
            raise MRConflict('supervisor is processing another request')
        try:
            grant = self.registry.load(job_id)
            request, policy = grant.request, grant.policy
            original = self.authorized_state(job_id)
            if (original.get('status') != 'completed' or original.get('policy_digest') != policy.digest):
                raise TaskRevoked('successful original independent tests required')
            original_envelope = original['envelope']
            issued = original_envelope.get('receipt',{}).get('issued_at')
            if type(issued) is not int or issued > int(time.time()):
                raise TaskRevoked('original test receipt time is invalid')
            verify_receipt(original_envelope,key=self.key,request=request,policy=policy,now=issued)
            if original_envelope['receipt']['expires_at'] > int(time.time()):
                raise TaskRevoked('current original tests do not require revalidation')
            folder = self.root/'revalidations'/job_id
            folder.mkdir(mode=0o700,exist_ok=True)
            path = folder/(operation_id+'.json')
            binding = {'operation_id':operation_id,'request_digest':request.digest,
                       'policy_digest':policy.digest,'original_envelope_digest':canonical_digest(original_envelope)}
            if path.exists():
                previous = json.loads(path.read_text())
                if any(previous.get(k) != v for k,v in binding.items()):
                    raise TaskRevoked('stored revalidation binding changed')
                if previous.get('status') in ('completed','failed'):
                    return previous
                raise MRConflict('uncertain revalidation requires operator reconciliation')
            for prior in folder.glob('*.json'):
                if prior.name != 'current.json' and json.loads(prior.read_text()).get('status') in (
                        'revalidation_inflight','interrupted'):
                    raise MRConflict('previous revalidation requires operator reconciliation')
            self.ingester.verify_accepted(request,policy)
            if not self.registry.authorize(request,policy):
                raise TaskRevoked('current authorization rejected before retest')
            intent = {**binding,'status':'revalidation_inflight','key_id':self.key_id}
            write_atomic(path,intent)
            write_atomic(folder/'current.json',{'operation_id':operation_id})
            try:
                evidence = self.supervisor.execute(request,policy)
                if not self.registry.authorize(request,policy):
                    raise TaskRevoked('authorization expired or changed during retest')
                success = True
                try:
                    verify_receipt(evidence['envelope'],key=self.key,request=request,policy=policy)
                except TaskRevoked:
                    success = False
                result = {**intent,'status':'completed' if success else 'failed','envelope':evidence['envelope']}
                write_atomic(path,result)
                return result
            except Exception:
                write_atomic(path,{**intent,'status':'interrupted',
                                   'reason':'revalidation did not commit a trusted terminal result'})
                raise
        finally:
            self.lock.release()

    def recover(self):
        """One OS-locked service owner reconciles only its recorded test container."""
        active = self.root / 'execution/.active'
        intent_path = active / 'intent.json'
        if active.exists():
            if intent_path.is_file():
                intent = json.loads(intent_path.read_text(encoding='utf-8'))
                name = intent['container_name']
                if not re.fullmatch('fde-supervised-[0-9a-f]{32}', name):
                    raise SupervisorError('interrupted container identity is invalid')
                names = self.supervisor.cli('ps', '-a', '--format', '{{.Names}}').splitlines()
                if name.encode() in names:
                    self.supervisor.cli('rm', '--force', name)
                if name.encode() in self.supervisor.cli('ps', '-a', '--format', '{{.Names}}').splitlines():
                    raise SupervisorError('interrupted container cleanup is unknown')
                intent_path.unlink()
            active.rmdir()
        execution_root = (self.root / 'execution').resolve(strict=True)
        # Only after the old generated container is confirmed absent. All these
        # snapshots were exported by this service; they were mounted read-only.
        for snapshot in execution_root.glob('snapshot-*'):
            if (snapshot.is_symlink() or snapshot.is_junction()
                    or snapshot.resolve(strict=True).parent != execution_root or not snapshot.is_dir()):
                raise SupervisorError('interrupted snapshot path requires review')
            for parent, directories, files in os.walk(snapshot, followlinks=False):
                for name in directories + files:
                    path = Path(parent) / name
                    if path.is_symlink() or path.is_junction():
                        raise SupervisorError('interrupted snapshot contains a link')
                    if path.is_file():
                        path.chmod(stat.S_IREAD | stat.S_IWRITE)
            shutil.rmtree(snapshot)
        for path in (self.root / 'jobs').glob('*.json'):
            value = json.loads(path.read_text(encoding='utf-8'))
            if value.get('status') == 'execution_inflight':
                write_atomic(path, {**value, 'status': 'interrupted', 'reason': 'service restarted; no automatic re-execution'})

    def act(self, job_id, action, payload):
        if not self.lock.acquire(blocking=False):
            raise MRConflict('supervisor is processing another request')
        try:
            grant = self.registry.load(job_id)
            request, policy = grant.request, grant.policy
            current = self.state(job_id)
            state_path = self.root / 'jobs' / (job_id + '.json')
            if action == 'objects':
                if current['status'] != 'registered':
                    raise MRConflict('job already has an execution intent or terminal result')
                accepted = self.ingester.ingest(payload, request, policy)
                return {'status': 'admitted', 'request_digest': accepted['request_digest']}
            if payload:
                raise MRConflict('execution endpoint accepts an empty body only')
            if current['status'] in ('completed', 'failed'):
                if current['request_digest'] != request.digest or current['policy_digest'] != policy.digest:
                    raise TaskRevoked('terminal job binding changed')
                return current
            if current['status'] != 'registered':
                raise MRConflict('interrupted or uncertain job requires operator reconciliation')
            self.ingester.verify_accepted(request, policy)
            intent = {'status': 'execution_inflight', 'request_digest': request.digest,
                      'policy_digest': policy.digest, 'key_id': self.key_id}
            write_atomic(state_path, intent)
            try:
                evidence = self.supervisor.execute(request, policy)
                # Recheck grant after execution before declaring a publishable result.
                if not self.registry.authorize(request, policy):
                    raise TaskRevoked('job authorization expired or changed during execution')
                success = True
                try:
                    verify_receipt(evidence['envelope'], key=self.key, request=request, policy=policy)
                except TaskRevoked:
                    success = False
                result = {**intent, 'status': 'completed' if success else 'failed',
                          'envelope': evidence['envelope']}
                write_atomic(state_path, result)
                return result
            except Exception:
                write_atomic(state_path, {**intent, 'status': 'interrupted',
                                          'reason': 'execution did not commit a trusted terminal result'})
                raise
        finally:
            self.lock.release()


class BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service):
        if address[0] != '127.0.0.1':
            raise ValueError('supervisor must bind to loopback')
        self.service = service
        self.slots = threading.BoundedSemaphore(4)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    server_version = 'FDE-Supervisor/1'

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass  # Never log Authorization headers, source bytes or request lines.

    def respond(self, status, value):
        data = json.dumps(value, separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, post=False):
        try:
            expected_host = '127.0.0.1:' + str(self.server.server_port)
            if (self.headers.get_all('Host') != [expected_host] or self.headers.get('Origin')
                    or self.headers.get('Transfer-Encoding')):
                self.respond(403, {'error': 'origin or transport rejected'})
                return
            service = self.server.service
            if not post and self.path == '/health':
                self.respond(200, service.health())
                return
            match = re.fullmatch(r'/v1/jobs/([0-9a-f]{32})/(objects|execute|result)', self.path)
            if not match or (post and match[2] == 'result') or (not post and match[2] != 'result'):
                self.respond(404, {'error': 'endpoint not found'})
                return
            authorization = self.headers.get_all('Authorization')
            if not authorization or len(authorization) != 1 or len(authorization[0]) > 4200:
                self.respond(401, {'error': 'supervisor authorization required'})
                return
            registry = service.registry if getattr(service, 'bridge', None) else None
            if hmac.compare_digest(authorization[0], 'Bearer ' + service.control):
                identity = registry.control() if registry else nullcontext()
            elif registry and authorization[0].startswith('FDECapability '):
                identity = registry.scoped(authorization[0][14:], match[1])
            else:
                self.respond(401, {'error': 'supervisor authorization required'})
                return
            with identity:
                self.dispatch_job(post, service, match)
        except TaskRevoked:
            self.respond(403, {'error': 'registered job authorization rejected'})
        except (MRConflict, SupervisorError):
            self.respond(409, {'error': 'job state or execution requires review'})
        except (TimeoutError, OSError):
            self.respond(503, {'error': 'supervisor dependency unavailable'})
        except Exception as exc:
            logging.error('request failed: %s', type(exc).__name__)
            self.respond(500, {'error': 'supervisor rejected request'})

    def dispatch_job(self, post, service, match):
            if not post:
                reader = getattr(service, 'authorized_state', service.state)
                self.respond(200, reader(match[1]))
                return
            lengths = self.headers.get_all('Content-Length')
            if not lengths or len(lengths) != 1 or not re.fullmatch('[0-9]{1,8}', lengths[0]):
                self.respond(400, {'error': 'single bounded content length required'})
                return
            length = int(lengths[0])
            if length > (MAX_UPLOAD if match[2] == 'objects' else 0):
                self.respond(413, {'error': 'body limit exceeded'})
                return
            payload = self.rfile.read(length)
            if len(payload) != length:
                self.respond(400, {'error': 'incomplete body'})
                return
            self.respond(200, service.act(match[1], match[2], payload))

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(True)


@contextmanager
def process_lock(path):
    """OS lock releases on process death; no stale PID-based ownership guessing."""
    with Path(path).open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    if config['listen'] != '127.0.0.1' or config['port'] != 18091:
        raise ValueError('only fixed local supervisor endpoint is permitted')
    root = Path(config['state']).resolve(strict=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(
        root / 'service.log', maxBytes=256 * 1024, backupCount=2, encoding='utf-8')])
    with process_lock(root / 'service.lock'):
        bridge = None
        if config.get('p3_bridge_enabled'):
            bridge = {'origin': config['p3_bridge_origin'],
                      'key': load_key(Path(config['keys']) / 'bridge.dpapi', 'bridge')}
        service = Service(root=root, source=TrustedGitSnapshot(store=config['store'], git=config['git']),
            docker=config['docker'], image=config['image_digest'],
            signing_key=load_key(Path(config['keys']) / 'signing.dpapi', 'signing'),
            control_key=load_key(Path(config['keys']) / 'control.dpapi', 'control'), bridge=bridge)
        service.supervisor.cli('image', 'inspect', config['image_digest'])
        service.recover()
        server = BoundedServer(('127.0.0.1', 18091), service)
        logging.info('started instance=%s key_id=%s local-acceptance-only', service.instance_id, service.key_id)
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            server.server_close()


if __name__ == '__main__':
    main()
