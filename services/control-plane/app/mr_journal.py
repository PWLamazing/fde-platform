"""PostgreSQL MR journal; offline integration only, no remote platform access."""

from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import re
import time
from uuid import UUID

from psycopg.types.json import Jsonb

from .execution_guard import check_resource_context

from .gitlab_mr import (ActionRecord, MRAdapter, MRConflict, MREvidence,
                        RepairRequest, TaskRevoked)


TRANSITIONS = {('prepared', 'branch_inflight'), ('prepared', 'branch_ready'),
               ('branch_inflight', 'branch_ready'), ('branch_ready', 'mr_inflight'),
               ('branch_ready', 'completed'), ('mr_inflight', 'completed')}

def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


class PostgresMRJournal:
    """Each public method borrows its own connection and commits before return.

    The pool must not wrap calls in a longer transaction. No connection or
    control lock is held across GitLab calls. Inflight intent survives crashes
    and policy changes; it is never reset to reattempt an uncertain write.
    """

    def __init__(self, pool, *, publication_guard=None):
        self.pool = pool
        self.publication_guard = publication_guard

    def authorize_objects(self, request, policy):
        """Fresh completed-task grant, without requiring a future test receipt.

        Admission precedes supervisor execution, so this must not call the
        publication guard (which itself requires an accepted object manifest).
        """
        try:
            with self.pool.connection() as conn:
                binding = self._binding(conn, request)
                task = conn.execute('SELECT policy FROM tasks WHERE id=%s', (request.task_id,)).fetchone()
                lease = conn.execute('SELECT worker_id FROM worker_leases WHERE id=%s',
                                     (binding['lease_id'],)).fetchone()
                check_resource_context(policy, task['policy'], lease['worker_id'])
            return True
        except (TaskRevoked, MRConflict) as exc:
            self._denied('objects.authorize', request.request_id, str(exc))
            return False

    def _checked_binding(self, conn, request):
        if self.publication_guard:
            # Serialize slot admission with configuration/freeze changes. Do
            # not hold this transaction across remote operations.
            conn.execute('SELECT id FROM control_settings WHERE id=1 FOR UPDATE').fetchone()
        binding = self._binding(conn, request)
        if self.publication_guard:
            pending = conn.execute("SELECT 1 FROM external_actions WHERE project_id=%s AND "
                                   "guard_digest IS NOT NULL AND phase<>'completed' AND id<>%s LIMIT 1",
                                   (binding['project_id'], request.request_id)).fetchone()
            if pending:
                raise TaskRevoked('another guarded publication is active or awaiting reconciliation')
        if self.publication_guard:
            task = conn.execute('SELECT policy FROM tasks WHERE id=%s', (request.task_id,)).fetchone()
            lease = conn.execute('SELECT worker_id FROM worker_leases WHERE id=%s', (binding['lease_id'],)).fetchone()
            check = getattr(self.publication_guard, 'check_context', None)
            if check is None:
                raise TaskRevoked('publication guard must check task resource context')
            check(request, task['policy'], lease['worker_id'])
        guard = self.publication_guard(request) if self.publication_guard else None
        if self.publication_guard and (not isinstance(guard, str) or not re.fullmatch('[0-9a-f]{64}', guard)):
            raise TaskRevoked('publication guard must return bound evidence digest')
        return {**binding, 'guard_digest': guard}

    @staticmethod
    def _audit(conn, action, request_id, task_id, project_id, **data):
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) "
            "VALUES(0,'mr-journal',%s,%s,%s,'ok',%s)",
            (project_id, task_id, action, Jsonb({'request_id': str(request_id), **data})))

    def _denied(self, action, request_id, reason):
        # Separate transaction after rollback; claimed IDs are data, not FK trust.
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,action,result,data) "
                "VALUES(0,'mr-journal',%s,'denied',%s)",
                (action, Jsonb({'request_id': str(request_id), 'reason': reason})))

    @staticmethod
    def _binding(conn, request):
        request.validate()
        # Same lock order as Worker/config code: control, config head, task.
        control = conn.execute('SELECT * FROM control_settings WHERE id=1 FOR SHARE').fetchone()
        task = conn.execute('SELECT * FROM tasks WHERE id=%s FOR SHARE', (request.task_id,)).fetchone()
        head = conn.execute('SELECT version FROM project_config_heads WHERE project_id=%s FOR SHARE',
                            (task['project_id'],)).fetchone() if task else None
        if task:
            from .intake_execution import check_link
            check_link(conn, task)
        if not control or control['frozen'] or not head or not task:
            raise TaskRevoked('task missing or control frozen')
        project = conn.execute('SELECT * FROM projects WHERE id=%s', (task['project_id'],)).fetchone()
        config = conn.execute('SELECT config FROM project_config_revisions WHERE project_id=%s AND version=%s',
                              (task['project_id'], head['version'])).fetchone()
        if (not project or request.project_id != project['gitlab_project_id']
                or not config or not config['config'].get('enabled')
                or head['version'] != task['policy'].get('version')
                or task['state'] != 'review' or not task['execution_id']
                or task['base_sha'] != request.base_sha):
            raise TaskRevoked('project, task or configuration is no longer current')
        execution = conn.execute('SELECT * FROM executions WHERE id=%s AND task_id=%s FOR SHARE',
                                 (task['execution_id'], task['id'])).fetchone()
        lease = conn.execute('SELECT * FROM worker_leases WHERE task_id=%s AND execution_id=%s FOR SHARE',
                             (task['id'], task['execution_id'])).fetchone()
        policy_digest = _digest(task['policy'])
        if (not execution or execution['kind'] != 'worker' or execution['status'] != 'completed'
                or not lease or lease['status'] != 'completed'
                or lease['lease_generation'] != control['generation']
                or execution['config_version'] != head['version']
                or execution['policy_digest'] != policy_digest
                or lease['policy_digest'] != policy_digest
                or execution['base_sha'] != request.base_sha or lease['base_sha'] != request.base_sha
                or execution['result'] != lease['result']):
            raise TaskRevoked('completed Worker execution binding is no longer current')
        result = execution['result']
        if (result.get('success') is not True or result.get('base_sha') != request.base_sha
                or result.get('patch_digest') != request.patch_digest
                or result.get('result_digest') != _digest(result.get('payload'))):
            raise MRConflict('Worker result or patch digest mismatch')
        return {'task_id': task['id'], 'project_id': task['project_id'],
                'gitlab_project_id': project['gitlab_project_id'],
                'execution_id': execution['id'], 'lease_id': lease['id'],
                'task_version': task['version'], 'config_version': head['version'],
                'control_generation': control['generation'], 'policy_digest': policy_digest,
                'base_sha': request.base_sha, 'head_sha': request.head_sha,
                'patch_digest': request.patch_digest, 'worker_result_digest': result['result_digest']}

    @staticmethod
    def _check_binding(row, binding):
        if any(row[key] != value for key, value in binding.items()):
            raise TaskRevoked('stored MR intent no longer matches current execution')

    @staticmethod
    def _record(row):
        return ActionRecord(row['request_digest'], row['phase'],
                            MREvidence(**row['result']) if row['result'] is not None else None)

    def reserve(self, request: RepairRequest):
        try:
            with self.pool.connection() as conn:
                binding = self._checked_binding(conn, request)
                columns = tuple(binding)
                row = conn.execute(
                    'INSERT INTO external_actions(id,request_digest,' + ','.join(columns) + ') VALUES(' +
                    ','.join(['%s'] * (len(columns) + 2)) + ') ON CONFLICT DO NOTHING RETURNING *',
                    (request.request_id, request.digest, *(binding[key] for key in columns))).fetchone()
                if row:
                    conn.execute("INSERT INTO external_action_events(action_id,new_phase) VALUES(%s,'prepared')",
                                 (request.request_id,))
                    self._audit(conn, 'mr.reserve', request.request_id, binding['task_id'], binding['project_id'])
                else:
                    row = conn.execute('SELECT * FROM external_actions WHERE id=%s FOR SHARE',
                                       (request.request_id,)).fetchone()
                    if not row or row['request_digest'] != request.digest:
                        raise MRConflict('request conflict or another action exists for this execution')
                    self._check_binding(row, binding)
                return self._record(row)
        except (MRConflict, TaskRevoked) as error:
            self._denied('mr.reserve', request.request_id, type(error).__name__)
            raise

    def is_current(self, request):
        try:
            with self.pool.connection() as conn:
                binding = self._checked_binding(conn, request)
                row = conn.execute('SELECT * FROM external_actions WHERE id=%s FOR SHARE',
                                   (request.request_id,)).fetchone()
                if row:
                    if row['request_digest'] != request.digest:
                        raise MRConflict('request digest mismatch')
                    self._check_binding(row, binding)
            return True
        except (MRConflict, TaskRevoked) as error:
            self._denied('mr.authorize', request.request_id, type(error).__name__)
            return False

    def transition(self, request_id, expected, phase, result=None):
        try:
            if (expected, phase) not in TRANSITIONS or (phase == 'completed') != (result is not None):
                raise MRConflict('invalid MR journal transition')
            with self.pool.connection() as conn:
                # Read immutable intent first, acquire current-state locks in the
                # same order as reserve, then lock intent for CAS.
                row = conn.execute('SELECT * FROM external_actions WHERE id=%s', (request_id,)).fetchone()
                if not row:
                    raise MRConflict('MR intent does not exist')
                request = RepairRequest(request_id, row['task_id'], row['gitlab_project_id'],
                                        row['base_sha'], row['head_sha'], row['patch_digest'])
                self._check_binding(row, self._checked_binding(conn, request))
                if result is not None:
                    task_policy = conn.execute('SELECT policy FROM tasks WHERE id=%s',
                                               (row['task_id'],)).fetchone()['policy']
                    MRAdapter._mr(request, result, task_policy.get('default_branch', 'main'))
                    if len(json.dumps(asdict(result)).encode()) > 8192:
                        raise MRConflict('MR result is too large')
                changed = conn.execute(
                    'UPDATE external_actions SET phase=%s,result=%s,updated_at=now() WHERE id=%s AND phase=%s RETURNING id',
                    (phase, Jsonb(asdict(result)) if result is not None else None, request_id, expected)).fetchone()
                if not changed:
                    return False
                conn.execute('INSERT INTO external_action_events(action_id,old_phase,new_phase) VALUES(%s,%s,%s)',
                             (request_id, expected, phase))
                self._audit(conn, 'mr.transition', request_id, row['task_id'], row['project_id'],
                            old_phase=expected, new_phase=phase)
                return True
        except (MRConflict, TaskRevoked) as error:
            self._denied('mr.transition', request_id, type(error).__name__)
            raise

    def consume_operator_branch_creation(self, request, operation_id, proof):
        """One durable operator attempt; never used by ordinary MR delivery."""
        if not isinstance(operation_id,UUID) or not isinstance(proof,dict):
            raise MRConflict('explicit operator identity and proof required')
        if (proof.get('strategy')!='git-create-only-empty-lease-v1'
                or proof.get('branch')!=request.branch or proof.get('head_sha')!=request.head_sha
                or proof.get('project_id')!=request.project_id or proof.get('branch_absent') is not True
                or type(proof.get('mr_count')) is not int or proof['mr_count']!=0
                or type(proof.get('observed_at')) is not int
                or not 0<=int(time.time())-proof['observed_at']<=60):
            raise MRConflict('fresh create-only branch proof required')
        return self._consume_operator_recovery(
            request, operation_id, proof, phase='branch_inflight',
            event='operator_branch_creation_consumed', audit_action='mr.operator.create-only-branch',
        )

    def consume_operator_mr_creation(self, request, operation_id, proof):
        """Permit one request after a trusted GitLab log proves a scope rejection."""
        if not isinstance(operation_id, UUID) or not isinstance(proof, dict) or self.publication_guard is None:
            raise MRConflict('guarded operator MR recovery required')
        if (proof.get('project_id') != request.project_id or proof.get('source_branch') != request.branch
                or proof.get('head_sha') != request.head_sha or proof.get('request_id') != str(request.request_id)
                or proof.get('status') != 403 or proof.get('auth_fail_reason') != 'insufficient_scope'
                or not re.fullmatch(r'[A-Z0-9]{26}', str(proof.get('correlation_id')))
                or not re.fullmatch(r'PersonalAccessToken/[1-9][0-9]*', str(proof.get('denied_token_id')))):
            raise MRConflict('exact server-side MR rejection evidence required')
        try:
            rejected_at = datetime.fromisoformat(proof['time'].replace('Z', '+00:00'))
            if rejected_at.tzinfo is None:
                raise ValueError('timezone missing')
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise MRConflict('invalid MR rejection timestamp') from exc
        return self._consume_operator_recovery(
            request, operation_id, proof, phase='mr_inflight',
            event='operator_mr_creation_consumed', audit_action='mr.operator.create-after-scope-denial',
            rejected_at=rejected_at,
        )

    def _consume_operator_recovery(self, request, operation_id, proof, *, phase, event,
                                   audit_action, rejected_at=None):
        try:
            with self.pool.connection() as conn:
                binding=self._checked_binding(conn,request)
                row=conn.execute('SELECT * FROM external_actions WHERE id=%s FOR UPDATE',
                                 (request.request_id,)).fetchone()
                if not row or row['request_digest'] != request.digest or row['phase'] != phase:
                    raise MRConflict('operator recovery requires the original inflight action')
                self._check_binding(row,binding)
                if rejected_at is not None and not 0 <= (rejected_at - row['updated_at']).total_seconds() <= 120:
                    raise MRConflict('server rejection does not match the inflight attempt time')
                used=conn.execute('SELECT 1 FROM external_action_events WHERE action_id=%s AND new_phase=%s LIMIT 1',
                                  (request.request_id,event)).fetchone()
                if used:
                    raise MRConflict('operator recovery was already consumed')
                conn.execute('INSERT INTO external_action_events(action_id,old_phase,new_phase) VALUES(%s,%s,%s)',
                             (request.request_id,row['phase'],event))
                self._audit(conn,audit_action,request.request_id,row['task_id'],row['project_id'],
                            operation_id=str(operation_id),proof_digest=_digest(proof))
                return True
        except (MRConflict,TaskRevoked) as exc:
            self._denied(audit_action,request.request_id,type(exc).__name__)
            raise

