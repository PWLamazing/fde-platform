"""Operator-only host admission for a trusted broker; never a Worker API.

Only the host can construct the input channel of the short-lived broker. This
admission is not a bearer capability and must never be accepted from a Worker.
Receipt signing keys stay outside both Worker and publication containers.
"""
import json
import time

from pydantic import BaseModel, ConfigDict, Field

from .execution_guard import (ResourcePolicy, SupervisorReceipt, canonical_digest,
                              check_resource_context, verify_receipt)
from .gitlab_mr import TaskRevoked
from .p3_request import parse_repair


class HostAdmission(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    request: dict
    policy: ResourcePolicy
    receipt: SupervisorReceipt
    receipt_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    binding_receipt: SupervisorReceipt | None = None
    binding_receipt_digest: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    admitted_at: int = Field(gt=0)
    expires_at: int = Field(gt=0)


def host_admission(*, request, policy, envelope, key, plan, capability_expires_at, now=None,
                   binding_envelope=None):
    """Host verifies signature, accepted content and a still-current P3 grant."""
    current = int(time.time()) if now is None else now
    digest = verify_receipt(envelope, key=key, request=request, policy=policy, now=current)
    policy.check_plan(request, plan)
    from dataclasses import asdict
    expires = min(capability_expires_at, envelope['receipt']['expires_at'], current + 300)
    if expires <= current:
        raise TaskRevoked('host publication admission is expired')
    binding = {}
    if binding_envelope is not None:
        try:
            original = SupervisorReceipt.model_validate_json(json.dumps(binding_envelope['receipt']))
        except (KeyError,ValueError,TypeError):
            raise TaskRevoked('original test binding is invalid') from None
        # This verifies historical authenticity only. The current envelope
        # above must still pass the ordinary strict freshness check.
        old_digest = verify_receipt(binding_envelope,key=key,request=request,policy=policy,now=original.issued_at)
        if original.issued_at > current:
            raise TaskRevoked('original test binding is from the future')
        binding = {'binding_receipt':original.model_dump(mode='json'),
                   'binding_receipt_digest':old_digest}
    value = HostAdmission.model_validate_json(json.dumps({
        'request': json.loads(json.dumps(asdict(request), default=str)),
        'policy': policy.model_dump(mode='json'), 'receipt': envelope['receipt'],
        'receipt_digest': digest, 'admitted_at': current, 'expires_at': expires, **binding}))
    # Apply the same linkage rules before returning trusted input to broker.
    HostAdmissionGuard(value.model_dump(mode='json'),plan_provider=lambda _:plan,now=lambda:current)
    return value


class HostAdmissionGuard:
    """Trusted process input plus local verification; PG owns live authorization.

    No network re-entry under a journal transaction. The PG journal rechecks
    task/config/generation/result/Worker identity and locks before each write.
    """
    def __init__(self, admission, *, plan_provider, now=None):
        self.admission = HostAdmission.model_validate_json(json.dumps(admission))
        self.request = parse_repair(self.admission.request)
        self.plan_provider = plan_provider
        self.now = now or (lambda: int(time.time()))
        self(self.request)

    def check_context(self, request, snapshot, worker_id):
        if request.digest != self.request.digest:
            raise TaskRevoked('publication request differs from host admission')
        check_resource_context(self.admission.policy, snapshot, worker_id)

    def __call__(self, request):
        a, current = self.admission, self.now()
        p, r = a.policy, a.receipt
        if (request.digest != self.request.digest or a.admitted_at > current
                or not current < a.expires_at <= min(a.admitted_at + 300, r.expires_at)
                or r.issued_at > a.admitted_at or not 0 < r.expires_at - r.issued_at <= 300
                or canonical_digest(r.model_dump(mode='json')) != a.receipt_digest
                or r.request_digest != request.digest or r.policy_digest != p.digest
                or r.worker_id != p.worker_id or r.image_digest != p.image_digest
                or r.command != p.command or r.exit_code != 0 or r.timed_out
                or r.elapsed_ms > p.timeout_seconds * 1000):
            raise TaskRevoked('trusted host admission is stale or mismatched')
        p.check_plan(request, self.plan_provider(request))
        identity_digest = a.receipt_digest
        old = a.binding_receipt
        if (old is None) != (a.binding_receipt_digest is None):
            raise TaskRevoked('incomplete original receipt binding')
        if old is not None:
            if (canonical_digest(old.model_dump(mode='json')) != a.binding_receipt_digest
                    or old.request_digest != r.request_digest or old.policy_digest != r.policy_digest
                    or old.worker_id != r.worker_id or old.image_digest != r.image_digest
                    or old.command != r.command or old.exit_code != 0 or old.timed_out
                    or old.elapsed_ms > p.timeout_seconds*1000
                    or not 0 < old.expires_at-old.issued_at <= 300
                    or r.issued_at < old.expires_at or r.nonce == old.nonce):
                raise TaskRevoked('test revalidation does not preserve original binding')
            identity_digest = a.binding_receipt_digest
        return canonical_digest({'request_digest': request.digest,
            'policy_digest': p.digest, 'receipt_digest': identity_digest})


def reconcile_pretransport_failure(journal, publisher, http, request):
    """Operator-only recovery after proving SSH failed before connection.

    Absence of a ref alone never proves a failed write. Caller must have the
    local pretransport failure evidence. Default broker mode never calls this.
    Durable inflight state is retained, and successful push is reconciled by the
    normal workflow. Unknown network/write outcomes are ineligible.
    """
    if (not journal.is_current(request) or journal.reserve(request).phase != 'branch_inflight'
            or http.find_branch(request) is not None or http.find_merge_requests(request)):
        raise TaskRevoked('operator pretransport recovery is not eligible')
    http._write_gate(request)
    with journal.pool.connection() as conn:
        journal._audit(conn, 'mr.operator.pretransport-recovery', request.request_id, request.task_id, 1,
            reason='confirmed SSH uid lookup failure before network connection; remote ref and MR absent')
    publisher.publish(request)
