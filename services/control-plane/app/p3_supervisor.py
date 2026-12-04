"""PostgreSQL-backed task admission; default-disabled P3 endpoints."""
from dataclasses import asdict
from datetime import datetime, timezone
import hmac
import json
import time
from uuid import UUID

from psycopg.types.json import Jsonb

from .execution_guard import ResourcePolicy, check_resource_context
from .gitlab_mr import MRConflict, RepairRequest, TaskRevoked
from .mr_journal import PostgresMRJournal
from .supervisor_capability import Claims, decode_capability, encode_capability


def repair(value):
    return RepairRequest(**{**value, 'request_id': UUID(value['request_id']), 'task_id': UUID(value['task_id'])})


class P3Supervisor:
    def __init__(self, pool, *, key, resources, default_test_image=''):
        self.pool, self.key, self.resources = pool, key, resources
        self.default_test_image = default_test_image
        self.journal = PostgresMRJournal(pool)

    def policy(self, conn, request, worker_id):
        task = conn.execute('SELECT project_id, policy FROM tasks WHERE id=%s', (request.task_id,)).fetchone()
        snapshot = task['policy']
        module = next((m for m in snapshot.get('modules', []) if m.get('key') == snapshot.get('module_key')), None)
        resource = self.resources.get(str(task.get('project_id'))) or self.resources.get(worker_id)
        if not module or not resource:
            raise TaskRevoked('Worker has no explicit server resource grant')
        # Owner/reviewer/version always come from captured current P3 task state.
        value = {**resource, 'worker_id': worker_id, 'owner_id': (module.get('owner') or {}).get('id'),
                 'reviewer_id': (module.get('reviewer') or {}).get('id'), 'revision': snapshot.get('version')}
        repo = value.get('repository') or snapshot.get('repository') or ''
        slug = repo.replace('/', '-') or f"project-{task.get('project_id')}"
        value.setdefault('work_dir', snapshot.get('work_dir') or f'/var/lib/fde-agent/workspaces/{slug}')
        if 'allowed_paths' not in value and snapshot.get('allowed_paths'):
            value['allowed_paths'] = list(snapshot['allowed_paths'])
        if 'command' not in value:
            cmd = snapshot.get('command') or snapshot.get('test_command')
            if cmd:
                value['command'] = list(cmd)
        value.setdefault('timeout_seconds', int(snapshot.get('timeout_seconds') or 180))
        value.setdefault('concurrency', 1)
        if not value.get('image_digest'):
            value['image_digest'] = snapshot.get('image_digest') or self.default_test_image
        policy = ResourcePolicy.model_validate_json(json.dumps(value))
        check_resource_context(policy, snapshot, worker_id)
        if snapshot.get('mode') == 'controlled-supplied-patch':
            link = conn.execute('SELECT grant_data FROM intake_execution_links WHERE task_id=%s', (request.task_id,)).fetchone()
            if not link or link['grant_data']['resource'] != policy.model_dump(mode='json'):
                raise TaskRevoked('supervisor resources differ from operator grant')
        return policy

    def issue(self, *, lease_id, worker_id, lease_token_hash, request_id, head_sha, patch_digest):
        try:
            with self.pool.connection() as conn:
                # Same ordering as Worker mutation: control → task/config → lease.
                conn.execute('SELECT id FROM control_settings WHERE id=1 FOR UPDATE').fetchone()
                lease = conn.execute('SELECT * FROM worker_leases WHERE id=%s', (lease_id,)).fetchone()
                if (not lease or lease['worker_id'] != worker_id
                        or not hmac.compare_digest(lease['token_hash'], lease_token_hash)):
                    raise TaskRevoked('Worker lease proof is invalid')
                task_row = conn.execute('SELECT project_id, policy FROM tasks WHERE id=%s', (lease['task_id'],)).fetchone()
                if not task_row:
                    raise TaskRevoked('supervisor task is missing')
                project_id = int(task_row['policy'].get('gitlab_project_id', 2))
                request = RepairRequest(request_id, lease['task_id'], project_id, lease['base_sha'], head_sha, patch_digest)
                binding = self.journal._binding(conn, request)
                policy = self.policy(conn, request, worker_id)
                now = int(time.time())
                task_state = conn.execute(
                    'SELECT state FROM tasks WHERE id=%s', (lease['task_id'],)).fetchone()['state']
                if lease['status'] == 'completed' and task_state == 'review':
                    # Candidate/result are already committed and immutable;
                    # reopen only the bounded test/publication authorization.
                    expires = now + 300
                else:
                    expires = min(now + 300, int(lease['expires_at'].timestamp()))
                if expires <= now:
                    raise TaskRevoked('completed Worker lease has expired')
                prior = conn.execute('SELECT * FROM supervisor_bindings WHERE request_id=%s OR execution_id=%s',
                                     (request_id, binding['execution_id'])).fetchone()
                if prior:
                    if prior['request_digest'] != request.digest or prior['policy_digest'] != policy.digest:
                        raise MRConflict('execution already bound to another supervisor request')
                    prior_claims = dict(prior['claims'])
                    if prior['expires_at'] <= datetime.now(timezone.utc):
                        if not (lease['status'] == 'completed' and task_state == 'review'):
                            raise TaskRevoked('supervisor capability has expired')
                        prior_claims['issued_at'] = now
                        prior_claims['expires_at'] = expires
                    token = encode_capability(Claims.model_validate_json(json.dumps(prior_claims)), self.key)
                    decode_capability(token, self.key)
                    return {'capability': token, 'request_id': str(request_id),
                            'expires_at': prior_claims['expires_at'], 'replayed': True}
                claims = Claims(request_id=request_id, task_id=request.task_id, execution_id=binding['execution_id'],
                    lease_id=lease_id, worker_id=worker_id, generation=binding['control_generation'],
                    task_version=binding['task_version'], result_digest=binding['worker_result_digest'],
                    request_digest=request.digest, policy_digest=policy.digest, issued_at=now, expires_at=expires)
                request_json = json.loads(json.dumps(asdict(request), default=str))
                conn.execute('INSERT INTO supervisor_bindings(request_id,task_id,execution_id,lease_id,request_digest,'
                    'policy_digest,request,policy,claims,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    (request_id, request.task_id, binding['execution_id'], lease_id, request.digest, policy.digest,
                     Jsonb(request_json), Jsonb(policy.model_dump(mode='json')), Jsonb(claims.model_dump(mode='json')),
                     datetime.fromtimestamp(expires, timezone.utc)))
                self.journal._audit(conn, 'supervisor.capability.issue', request_id, request.task_id, 1,
                                     worker_id=worker_id, execution_id=str(binding['execution_id']))
                return {'capability': encode_capability(claims, self.key), 'request_id': str(request_id),
                        'expires_at': expires, 'replayed': False}
        except (TaskRevoked, MRConflict, ValueError) as exc:
            self.journal._denied('supervisor.capability.issue', request_id, type(exc).__name__)
            raise

    def resolve(self, token):
        claims = decode_capability(token, self.key)
        try:
            with self.pool.connection() as conn:
                conn.execute('SELECT id FROM control_settings WHERE id=1 FOR SHARE').fetchone()
                row = conn.execute('SELECT * FROM supervisor_bindings WHERE request_id=%s',
                                   (claims.request_id,)).fetchone()
                task_row = conn.execute('SELECT state FROM tasks WHERE id=%s', (claims.task_id,)).fetchone()
                lease = conn.execute('SELECT * FROM worker_leases WHERE id=%s', (claims.lease_id,)).fetchone()
                stored_claims = dict(row['claims']) if row else None
                current_claims = claims.model_dump(mode='json')
                same_binding = stored_claims == current_claims
                recovered_binding = bool(
                    row and row['expires_at'] <= datetime.now(timezone.utc)
                    and lease and lease['status'] == 'completed'
                    and task_row and task_row['state'] == 'review'
                    and all(stored_claims.get(key) == current_claims.get(key)
                            for key in stored_claims.keys() if key not in ('issued_at', 'expires_at')))
                if not row or not (same_binding or recovered_binding):
                    raise TaskRevoked('supervisor capability has no current binding')
                request = repair(row['request'])
                binding = self.journal._binding(conn, request)
                policy = self.policy(conn, request, claims.worker_id)
                if (binding['execution_id'] != claims.execution_id or binding['lease_id'] != claims.lease_id
                        or binding['control_generation'] != claims.generation or request.digest != claims.request_digest
                        or binding['task_version'] != claims.task_version
                        or binding['worker_result_digest'] != claims.result_digest
                        or policy.digest != claims.policy_digest or row['policy'] != policy.model_dump(mode='json')
                        or lease['worker_id'] != claims.worker_id
                        or (lease['expires_at'] <= datetime.now(timezone.utc)
                            and not (lease['status'] == 'completed' and task_row and task_row['state'] == 'review'))):
                    raise TaskRevoked('supervisor task/lease/resource binding changed')
                return {'request': row['request'], 'policy': row['policy'], 'expires_at': claims.expires_at}
        except (TaskRevoked, MRConflict, ValueError) as exc:
            self.journal._denied('supervisor.capability.resolve', claims.request_id, type(exc).__name__)
            raise
