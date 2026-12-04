"""Portable serial coordinator: candidate generation, scoped tests, Draft MR."""
import base64
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
import urllib.error
from uuid import UUID, uuid4

from .container_transport import fetch_baseline, git, origin, project_git_source, read_config, rpc, ssh_command
from .execution_guard import canonical_digest
from .execution_supervisor import bounded_process
from .gitlab_mr import RepairRequest
from .object_ingestion import unique_keys
from .patch_plan import verify_change_plan
from .resident_policy import validate_candidate
from .project_catalog import model_path_allowed, spec
from .supervisor_service import process_lock, write_atomic


class Worker:
    def __init__(self, cfg):
        self.validate_config(cfg)
        self.cfg = cfg
        self.root = Path(cfg['state']); self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def validate_config(cfg):
        forbidden = {'database', 'db_password', 'supervisor_bridge_key', 'signing_key',
            'gitlab_token', 'broker_auth', 'powershell_path', 'supervisor_root'}
        if forbidden.intersection(cfg):
            raise ValueError('Worker configuration contains privileged service fields')
        for key in ('gateway_origin', 'supervisor_origin', 'broker_origin'):
            origin(cfg[key])
        seconds = cfg.get('model_deadline_seconds', 900)
        if type(seconds) is not int or not 30 <= seconds <= 900:
            raise ValueError('model deadline must be 30 to 900 seconds')

    def reload(self, cfg):
        self.validate_config(cfg)
        if Path(cfg['state']).resolve() != self.root.resolve():
            raise ValueError('state directory change requires service restart')
        self.cfg = cfg

    @contextmanager
    def busy_status(self, interval=15):
        # Model generation and independent tests can take minutes. Keep the
        # liveness probe fresh while once() runs; stop on uncertain outcomes.
        stop = threading.Event()
        def update():
            while not stop.is_set():
                write_atomic(self.root/'status.json', {'status': 'working', 'at': int(time.time())})
                stop.wait(interval)
        thread = threading.Thread(target=update, daemon=True); thread.start()
        try: yield
        finally: stop.set(); thread.join(timeout=5)

    def api(self, path, payload=None, *, worker=False, lease=None):
        headers = {'Host': self.cfg.get('gateway_host', '127.0.0.1:18094')}
        if worker:
            headers.update({'X-FDE-Worker-Id': self.cfg['worker_id'],
                'X-FDE-Worker-Auth': self.cfg['worker_token'], 'X-FDE-Lease-Seconds': '600'})
        else:
            headers['X-FDE-Resident-Auth'] = self.cfg['resident_token']
        if lease:
            headers['X-FDE-Lease-Token'] = lease['lease_token']
        value = rpc(self.cfg['gateway_origin'], path, payload, headers=headers)
        # worker.cancel deliberately returns status=cancelled after committing
        # the terminal cancellation.  Treat that one response as successful;
        # all other terminal statuses still revoke the current operation.
        successful_cancel = path.endswith('/cancel') and value.get('ok') is True \
            and value.get('status') == 'cancelled'
        if value.get('ok') is False or (value.get('status') in ('cancelled', 'expired', 'frozen')
                                        and not successful_cancel):
            raise RuntimeError('lease or task is no longer current')
        return value

    def lease_api(self, claim, action, payload):
        return self.api('/internal/worker/leases/'+str(claim['lease']['id'])+'/'+action,
            payload, worker=True, lease=claim)

    @contextmanager
    def heartbeat(self, claim):
        stop, failed = threading.Event(), threading.Event()
        def renew():
            while not stop.wait(45):
                try: self.lease_api(claim, 'heartbeat', {})
                except Exception: failed.set(); return
        thread = threading.Thread(target=renew, daemon=True); thread.start()
        try: yield failed
        finally: stop.set(); thread.join(timeout=25)

    def model(self, parent, source):
        files = {}
        project = spec(parent.get('policy', {}))
        for entry in source.tree(parent['base_sha']):
            if model_path_allowed(entry.path, project['model_paths']):
                data = source.read('cat-file', 'blob', entry.blob_id)
                if len(data) > 128*1024: raise ValueError('source bound exceeded')
                try:
                    files[entry.path] = data.decode('utf-8')
                except UnicodeDecodeError:
                    # Binary assets are not model-readable source. They remain
                    # in the trusted Git baseline and are excluded from the
                    # bounded text prompt instead of aborting the task.
                    continue
        payload = json.dumps({'task': {k: parent[k] for k in ('title', 'description')},
            'base_sha': parent['base_sha'], 'scope': list(project['allowed_paths']),
            'files': files}, ensure_ascii=False).encode()
        if len(payload) > 1536*1024: raise ValueError('model input bound exceeded')
        deadline = self.cfg.get('model_deadline_seconds', 900)
        if self.cfg.get('model_http'):
            from resident_codegen_vm import generate
            conn = self.cfg['model_http']
            value = generate(json.loads(payload), deadline_seconds=deadline, connection=conn)
            return self.validate_generation(value, expected_model=conn.get('model')), files
        cfg = self.cfg['model_ssh']
        code, raw, _ = bounded_process([*ssh_command(cfg), cfg['target'],
            'sudo -n -u fde-agent python3 /opt/fde-resident-codegen.py --deadline-seconds '+str(deadline)],
            data=payload, timeout=deadline+30, limit=1024*1024)
        if code: raise RuntimeError('model generation unavailable')
        return self.validate_generation(json.loads(raw, object_pairs_hook=unique_keys)), files

    @staticmethod
    def validate_generation(value, *, expected_model=None):
        model = value.get('model')
        if (not isinstance(model, str) or not model.strip()
                or (expected_model and model != expected_model)
                or not isinstance(value.get('response_id'), str) or not value['response_id']):
            raise ValueError('valid model metadata required')
        return value

    @staticmethod
    def project(parent):
        return spec(parent.get('policy', {}))

    def candidate(self, child, parent, source, job, value, baseline):
        patch = validate_candidate(value['candidate'], base_sha=parent['base_sha'],
            baseline={k: v.encode() for k, v in baseline.items()},
            allowed_paths=spec(parent.get('policy', {}))['allowed_paths'])
        cfg = {'git': source.git}
        store = source.store
        env = {'GIT_INDEX_FILE': str(job/'candidate.index')}
        def run(*args, data=None):
            return git(cfg, '--git-dir='+str(store), *args, data=data, extra_env=env)
        run('read-tree', parent['base_sha'])
        for item in patch.files:
            blob = run('hash-object', '-w', '--stdin', data=item.content).decode().strip()
            run('update-index', '--add', '--cacheinfo', '100644,'+blob+','+item.path)
        tree = run('write-tree').decode().strip(); rid = uuid4()
        head = run('-c', 'user.name=FDE Resident Worker', '-c', 'user.email=worker@fde-pilot.invalid',
            'commit-tree', tree, '-p', parent['base_sha'], '-m',
            'FDE resident repair\n\nfde-action:'+str(rid)).decode().strip()
        plan = verify_change_plan(base_sha=parent['base_sha'], head_sha=head,
            base_tree=source.tree(parent['base_sha']), head_tree=source.tree(head),
            read_blob=lambda sha: source.read('cat-file', 'blob', sha))
        objects = []
        for row in run('rev-list', '--objects', head, '^'+parent['base_sha']).decode().splitlines():
            oid = row.split(' ', 1)[0]; kind = run('cat-file', '-t', oid).decode().strip()
            objects.append({'id': oid, 'type': kind, 'data': base64.b64encode(run('cat-file', kind, oid)).decode()})
        return RepairRequest(rid, UUID(child), spec(parent.get('policy', {}))['gitlab_project_id'], parent['base_sha'], head, plan.digest), plan, objects

    def once(self):
        jobs = self.root/'jobs'; jobs.mkdir(exist_ok=True)
        for path in jobs.glob('*/intent.json'):
            if read_config(path).get('stage') not in ('published', 'cancelled_verified'):
                raise RuntimeError('previous task requires reconciliation')
        try: queue = self.api('/internal/resident/poll')['tasks']
        except urllib.error.HTTPError as exc:
            # Polling happens before admission/claim, so any server-side
            # startup response is safe to retry. Once a task is admitted,
            # errors are handled by run_parent and remain fail-closed.
            if 500 <= exc.code < 600: return False
            raise
        except urllib.error.URLError:
            # The resident gateway may still be starting during a service
            # restart. No task has been admitted or claimed at this point, so
            # a transient poll failure is safe to retry on the next interval.
            return False
        if not queue: return False
        parent = queue[0]
        project = self.project(parent)
        project_git_source(self.cfg, project['gitlab_project_id'],
            repository=project['repository'], branch=project['default_branch'])
        job = jobs/UUID(parent['id']).hex; job.mkdir()
        return self.run_parent(parent, job)

    def reconcile_admission(self, parent_id):
        parent_id = str(UUID(parent_id))
        job = self.root/'jobs'/UUID(parent_id).hex
        intent = read_config(job/'intent.json')
        if intent.get('stage') != 'admission_inflight' or intent.get('parent_id') != parent_id:
            raise RuntimeError('only an uncertain admission can use this recovery')
        reply = self.api('/internal/resident/reconcile-admission', {'parent_id': parent_id})
        if (reply.get('replayed') is not True or str(reply['parent']['id']) != parent_id):
            raise RuntimeError('existing admission reconciliation required')
        UUID(reply['task_id'])
        # Preserve the uncertain intent before the durable claim transition.
        archive = job/'admission-reconciliation.json'
        if archive.exists(): raise RuntimeError('admission reconciliation already attempted')
        write_atomic(archive, {'previous_intent': intent, 'task_id': reply['task_id'],
            'verified_no_execution_effects': True, 'at': int(time.time())})
        return self.run_parent(reply['parent'], job, admitted_child=reply['task_id'])

    def reconcile_cancelled(self, parent_id):
        """Verify a cancelled task had no external effect, without replaying it."""
        parent_id = str(UUID(parent_id))
        job = self.root/'jobs'/UUID(parent_id).hex
        intent_path = job/'intent.json'
        intent = read_config(intent_path)
        archive = job/'cancelled-reconciliation.json'
        if archive.exists():
            raise RuntimeError('cancelled reconciliation already attempted')
        if intent.get('parent_id') != parent_id or not intent.get('cancel_reconciliation_required'):
            raise RuntimeError('only an uncertain cancelled task can use this recovery')
        task_id = str(UUID(intent['task_id']))
        lease_id = str(UUID(intent['lease_id']))
        if intent.get('stage') not in ('model_inflight', 'cancelled_reconciliation'):
            raise RuntimeError('cancelled task is not at a recoverable stage')
        reply = self.api('/internal/resident/reconcile-cancelled', {
            'parent_id': parent_id, 'task_id': task_id, 'lease_id': lease_id})
        if reply.get('verified') is not True:
            raise RuntimeError('cancelled task requires manual reconciliation')
        write_atomic(archive, {'previous_intent': intent, 'verification': reply,
            'terminal': True, 'at': int(time.time())})
        write_atomic(intent_path, {**intent, 'stage': 'cancelled_verified',
            'cancel_reconciliation_required': False, 'updated_at': int(time.time()),
            'cancelled_verification': reply})
        return reply

    def run_parent(self, parent, job, *, admitted_child=None):
        intent = job/'intent.json'; claim = None; completed = False
        project = self.project(parent)
        git_source = project_git_source(self.cfg, project['gitlab_project_id'],
            repository=project['repository'], branch=project['default_branch'])
        def advance(stage, **fields):
            current = read_config(intent) if intent.exists() else {}
            write_atomic(intent, {**current, **fields, 'stage': stage, 'updated_at': int(time.time())})
        if admitted_child is None:
            advance('admission_inflight', parent_id=parent['id'])
        try:
            child = admitted_child or self.api('/internal/resident/admit', {'parent_id': parent['id']})['task_id']
            advance('claim_inflight', task_id=child)
            claim = self.api('/internal/worker/claim', {'request_key': 'resident-'+child,
                'task_id': child, 'lease_seconds': 600}, worker=True)
            if not claim.get('lease') or claim['lease'].get('status') != 'active':
                raise RuntimeError('explicit active lease required')
            with self.heartbeat(claim) as revoked:
                advance('model_inflight', lease_id=str(claim['lease']['id']))
                source = fetch_baseline(git_source, job/'candidate.git', parent['base_sha'], project['default_branch'])
                value, baseline = self.model(parent, source)
                if revoked.is_set(): raise RuntimeError('lease heartbeat unavailable')
                req, plan, objects = self.candidate(child, parent, source, job, value, baseline)
                advance('candidate_prepared', request_id=str(req.request_id), head_sha=req.head_sha,
                    patch_digest=req.patch_digest, model=value['model'], effort=value['effort'],
                    response_id=value['response_id'])
                # This reports candidate preparation only; independent tests gate publication.
                result = {'provenance': 'resident-model-generated-candidate', 'head_sha': req.head_sha,
                    'changed_paths': [c.path for c in plan.changes], 'request_id': str(req.request_id),
                    'model': {k: value[k] for k in ('model', 'effort', 'response_id')},
                    'phase': 'candidate-prepared', 'independent_tests': 'pending'}
                self.lease_api(claim, 'heartbeat', {})
                advance('result_inflight')
                reply = self.lease_api(claim, 'result', {'base_sha': req.base_sha, 'patch_digest': req.patch_digest,
                    'success': True, 'result_digest': canonical_digest(result), 'result': result})
                if reply.get('ok') is not True: raise RuntimeError('candidate registration rejected')
                completed = True
            advance('authorization_inflight')
            capability = self.lease_api(claim, 'supervisor', {'request_id': str(req.request_id),
                'head_sha': req.head_sha, 'patch_digest': req.patch_digest})['capability']
            headers = {'Authorization': 'FDECapability '+capability}; jobid = req.request_id.hex
            advance('test_inflight')
            rpc(self.cfg['supervisor_origin'], '/v1/jobs/'+jobid+'/objects',
                {'schema': 1, 'request_digest': req.digest, 'objects': objects}, headers=headers)
            evidence = rpc(self.cfg['supervisor_origin'], '/v1/jobs/'+jobid+'/execute',
                raw=b'', headers=headers, timeout=150)
            if evidence.get('status') != 'completed': raise RuntimeError('independent tests failed')
            advance('publication_inflight')
            publication = rpc(self.cfg['broker_origin'], '/v1/jobs/'+jobid+'/publish',
                raw=b'', headers=headers, timeout=180)
            if not publication.get('result'): raise RuntimeError('publication requires reconciliation')
            advance('published', publication=publication)
            return publication
        except Exception as exc:
            advance(read_config(intent)['stage'], error_type=type(exc).__name__)
            if claim and claim.get('lease') and not completed:
                try:
                    self.lease_api(claim, 'cancel', {'reason': 'resident stopped; '+type(exc).__name__})
                    advance('cancelled_reconciliation', cancel_reconciliation_required=True,
                        cancellation_confirmed=True)
                except Exception: advance(read_config(intent)['stage'], cancel_reconciliation_required=True)
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--reconcile-admission', metavar='PARENT_ID')
    parser.add_argument('--reconcile-cancelled', metavar='PARENT_ID')
    args = parser.parse_args()
    path = os.environ.get('FDE_RUNTIME_FILE', '/run/secrets/runtime.json')
    cfg = read_config(path); worker = Worker(cfg)
    with process_lock(worker.root/'worker.lock'):
        if args.reconcile_admission:
            if not cfg.get('enabled', False): raise RuntimeError('Worker disabled')
            try:
                with worker.busy_status(): value = worker.reconcile_admission(args.reconcile_admission)
                write_atomic(worker.root/'status.json', {'status': 'published', 'at': int(time.time())})
                print(json.dumps(value))
            except Exception as exc:
                write_atomic(worker.root/'status.json', {'status': 'reconciliation_required',
                    'error_type': type(exc).__name__, 'at': int(time.time())})
                raise
            return
        if args.reconcile_cancelled:
            if not cfg.get('enabled', False): raise RuntimeError('Worker disabled')
            try:
                with worker.busy_status(): value = worker.reconcile_cancelled(args.reconcile_cancelled)
                write_atomic(worker.root/'status.json', {'status': 'idle', 'at': int(time.time())})
                print(json.dumps(value))
            except Exception as exc:
                write_atomic(worker.root/'status.json', {'status': 'reconciliation_required',
                    'error_type': type(exc).__name__, 'at': int(time.time())})
                raise
            return
        while True:
            cfg = read_config(path); worker.reload(cfg)
            if not cfg.get('enabled', False):
                write_atomic(worker.root/'status.json', {'status': 'disabled', 'at': int(time.time())})
            else:
                try:
                    with worker.busy_status():
                        value = worker.once()
                    write_atomic(worker.root/'status.json', {'status': 'published' if value else 'idle', 'at': int(time.time())})
                except Exception as exc:
                    write_atomic(worker.root/'status.json', {'status': 'reconciliation_required',
                        'error_type': type(exc).__name__, 'at': int(time.time())})
                    # Stay alive and blocked; restarting never replays an uncertain task.
                    while True: time.sleep(15)
            time.sleep(15)


if __name__ == '__main__':
    main()
