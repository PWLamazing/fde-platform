"""Policy and supervisor-receipt checks; no keys/configuration loaded here."""

import hashlib
import hmac
import json
import time

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .gitlab_mr import TaskRevoked
from .project_catalog import SAMPLE, path_allowed, spec


COMMAND = ('python', '-m', 'unittest', 'discover', '-s', 'tests', '-v')


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class ResourcePolicy(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    project_id: int = Field(default=2, ge=1)
    repository: str = 'fde-pilot/sample-api'
    default_branch: str = 'main'
    work_dir: str = '/var/lib/fde-agent/projects/sample-api'
    worker_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    owner_id: int = Field(gt=0)
    reviewer_id: int = Field(gt=0)
    allowed_paths: tuple[str, ...] = Field(min_length=1, max_length=20)
    command: tuple[str, ...] = COMMAND
    timeout_seconds: int = Field(default=120, ge=1, le=900)
    concurrency: int = Field(default=1, ge=1, le=1)
    image_digest: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')
    revision: int = Field(gt=0)

    @model_validator(mode='after')
    def scope(self):
        if ((self.project_id, self.repository) != (SAMPLE['gitlab_project_id'], SAMPLE['repository'])
                and not {'project_id', 'repository', 'default_branch', 'work_dir', 'command'} <= self.model_fields_set):
            raise ValueError('explicit non-Sample execution resource required')
        spec({'gitlab_project_id': self.project_id, 'repository': self.repository,
              'default_branch': self.default_branch, 'work_dir': self.work_dir,
              'command': self.command, 'allowed_paths': self.allowed_paths})
        return self

    @property
    def digest(self):
        return canonical_digest(self.model_dump(mode='json'))

    def check_plan(self, request, plan):
        if (request.project_id != self.project_id or request.base_sha != plan.base_sha
                or request.head_sha != plan.head_sha or request.patch_digest != plan.digest):
            raise TaskRevoked('repair does not match resource grant')
        for change in plan.changes:
            if not any(change.path.startswith(path) if path.endswith('/') else change.path == path
                       for path in self.allowed_paths):
                raise TaskRevoked('changed file is outside explicit resource grant')


class SupervisorReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    nonce: str = Field(pattern=r'^[0-9a-f]{32}$')
    request_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    policy_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    worker_id: str
    image_digest: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')
    command: tuple[str, ...]
    exit_code: int
    timed_out: bool
    elapsed_ms: int = Field(ge=0)
    stdout_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    stderr_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    issued_at: int = Field(gt=0)
    expires_at: int = Field(gt=0)


def sign_receipt(receipt: SupervisorReceipt, key: bytes):
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError('supervisor signing key must have at least 32 bytes')
    payload = receipt.model_dump(mode='json')
    signature = hmac.new(key, canonical_digest(payload).encode(), hashlib.sha256).hexdigest()
    return {'receipt': payload, 'signature': signature}


def verify_receipt(envelope, *, key, request, policy, now=None):
    if (not isinstance(envelope, dict) or set(envelope) != {'receipt', 'signature'}
            or not isinstance(envelope['signature'], str)):
        raise TaskRevoked('invalid supervisor receipt envelope')
    # JSON validation restores tuples while enforcing strict scalar types.
    try:
        receipt = SupervisorReceipt.model_validate_json(json.dumps(envelope['receipt']))
        expected = sign_receipt(receipt, key)['signature']
    except (ValueError, TypeError):
        raise TaskRevoked('invalid supervisor receipt') from None
    if not hmac.compare_digest(envelope['signature'], expected):
        raise TaskRevoked('supervisor receipt signature mismatch')
    current = int(time.time()) if now is None else now
    if (receipt.issued_at > current or receipt.expires_at <= current
            or not 0 < receipt.expires_at - receipt.issued_at <= 300
            or receipt.request_digest != request.digest or receipt.policy_digest != policy.digest
            or receipt.worker_id != policy.worker_id or receipt.image_digest != policy.image_digest
            or receipt.command != policy.command or receipt.exit_code != 0 or receipt.timed_out
            or receipt.elapsed_ms > policy.timeout_seconds * 1000):
        raise TaskRevoked('supervisor receipt is stale, failed or bound to another execution')
    return canonical_digest(receipt.model_dump(mode='json'))


class PublicationGuard:
    """Trusted caller supplies fresh policy/receipt providers, never Worker input."""

    def __init__(self, *, policy_provider, receipt_provider, key, plan_provider, now=None):
        self.policy_provider, self.receipt_provider = policy_provider, receipt_provider
        self.key, self.plan_provider, self.now = key, plan_provider, now

    def __call__(self, request):
        policy = self.policy_provider(request)
        if not isinstance(policy, ResourcePolicy):
            raise TaskRevoked('server-side resource policy is required')
        policy.check_plan(request, self.plan_provider(request))
        receipt_digest = verify_receipt(self.receipt_provider(request), key=self.key,
                                        request=request, policy=policy,
                                        now=self.now() if self.now else None)
        return canonical_digest({'policy_digest': policy.digest,
                                  'request_digest': request.digest,
                                  'receipt_digest': receipt_digest})

    def check_context(self, request, snapshot, worker_id):
        policy = self.policy_provider(request)
        check_resource_context(policy, snapshot, worker_id)


def check_resource_context(policy, snapshot, worker_id):
    """Shared admission/publication context check, independent of test receipts."""
    module = next((m for m in snapshot.get('modules', [])
                   if m.get('key') == snapshot.get('module_key')), None)
    if (not isinstance(policy, ResourcePolicy) or not module
            or snapshot.get('version') != policy.revision
            or snapshot.get('gitlab_project_id') != policy.project_id
            or snapshot.get('repository') != policy.repository
            or (module.get('owner') or {}).get('id') != policy.owner_id
            or (module.get('reviewer') or {}).get('id') != policy.reviewer_id
            or worker_id != policy.worker_id):
        raise TaskRevoked('resource policy differs from captured task authorization')
    try:
        project = spec(snapshot)
    except ValueError:
        raise TaskRevoked('captured project execution settings are invalid') from None
    raw = snapshot.get('project', snapshot)
    if (project['gitlab_project_id'] != policy.project_id or project['repository'] != policy.repository
            or ('default_branch' in raw and project['default_branch'] != policy.default_branch)
            or ('work_dir' in raw and project['work_dir'] != policy.work_dir)
            or (('command' in raw or 'test_command' in raw) and project['command'] != policy.command)
            or ('allowed_paths' in raw and any(not path_allowed(path, project['allowed_paths'])
                                               for path in policy.allowed_paths))):
        raise TaskRevoked('resource settings differ from captured project execution settings')
    prefix = module.get('path_prefix')
    if not isinstance(prefix, str):
        raise TaskRevoked('resource grant exceeds assigned module')
    all_modules = [m for m in snapshot.get('modules', []) if isinstance(m, dict)]
    prefixes = []
    if len(all_modules) > 1:
        for m in all_modules:
            if isinstance(m.get('path_prefixes'), list) and m['path_prefixes']:
                prefixes.extend(p for p in m['path_prefixes'] if isinstance(p, str))
            elif isinstance(m.get('path_prefix'), str):
                prefixes.append(m['path_prefix'])
    else:
        if isinstance(module.get('path_prefixes'), list) and module['path_prefixes']:
            prefixes.extend(p for p in module['path_prefixes'] if isinstance(p, str))
        else:
            prefixes.append(prefix)

    def _within_prefixes(path):
        if '.' in prefixes or path == 'tests/' or path.startswith('tests/'):
            return True
        for p in prefixes:
            clean = p.rstrip('/')
            if path == clean or path == p or path.startswith(clean + '/'):
                return True
        return False

    if any(not _within_prefixes(path) for path in policy.allowed_paths):
        raise TaskRevoked('resource grant exceeds assigned module')
