"""Request-local scoped P3 identity resolver. No persistent Worker token cache."""
from contextlib import contextmanager
from contextvars import ContextVar
import http.client
import json
import re
from urllib.parse import urlparse

from .execution_guard import ResourcePolicy
from .gitlab_mr import TaskRevoked
from .p3_request import parse_repair
from .supervisor_capability import decode_capability, rpc_credential


class BridgeRegistry:
    def __init__(self, *, local, key, origin):
        parsed = urlparse(origin)
        if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.port not in (18092,18093) or parsed.path:
            raise ValueError('P3 validation bridge must use fixed loopback endpoint')
        self.local, self.key, self.origin = local, key, parsed
        self.context = ContextVar('fde_scoped_supervisor_request', default=None)

    def fetch(self, capability):
        connection = http.client.HTTPConnection(self.origin.hostname, self.origin.port, timeout=3)
        try:
            data = json.dumps({'capability': capability}).encode()
            connection.request('POST', '/internal/supervisor/authorize', body=data,
                headers={'Host': '127.0.0.1:18090', 'Content-Type': 'application/json',
                         'X-FDE-Bridge-Auth': rpc_credential(self.key)})
            response = connection.getresponse()
            raw = response.read(16385)
            if response.status != 200 or len(raw) > 16384:
                raise TaskRevoked('P3 supervisor authorization rejected')
            return json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError):
            raise TaskRevoked('P3 supervisor authorization unavailable') from None
        finally:
            connection.close()

    @contextmanager
    def scoped(self, capability, job_id):
        claims = decode_capability(capability, self.key)
        if claims.request_id.hex != job_id:
            raise TaskRevoked('capability belongs to another supervisor job')
        token = self.context.set((capability, claims))
        try:
            yield
        finally:
            self.context.reset(token)

    @contextmanager
    def control(self):
        token = self.context.set(('control', None))
        try:
            yield
        finally:
            self.context.reset(token)

    def load(self, job_id):
        from .supervisor_service import Grant
        scoped = self.context.get()
        if not scoped:
            raise TaskRevoked('request identity context is missing')
        if scoped[0] == 'control':
            return self.local.load(job_id)
        capability, claims = scoped
        if claims.request_id.hex != job_id:
            raise TaskRevoked('wrong scoped job')
        decode_capability(capability, self.key)
        value = self.fetch(capability)
        try:
            if set(value) != {'request', 'policy', 'expires_at'}:
                raise ValueError('RPC shape')
            request = parse_repair(value['request'])
            policy = ResourcePolicy.model_validate_json(json.dumps(value['policy']))
            if (request.request_id.hex != job_id or request.digest != claims.request_digest
                    or policy.digest != claims.policy_digest or policy.worker_id != claims.worker_id
                    or value['expires_at'] != claims.expires_at):
                raise ValueError('RPC binding')
            return Grant(request, policy, claims.expires_at)
        except (ValueError, TypeError, KeyError):
            raise TaskRevoked('P3 supervisor binding mismatch') from None

    def authorize(self, request, policy):
        try:
            grant = self.load(request.request_id.hex)
            return grant.request.digest == request.digest and grant.policy.digest == policy.digest
        except TaskRevoked:
            return False
