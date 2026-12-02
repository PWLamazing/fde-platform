"""Short-lived, task/lease-scoped supervisor capability; not a receipt key."""
import base64
import hashlib
import hmac
import json
import time
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .gitlab_mr import TaskRevoked


class Claims(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    request_id: UUID
    task_id: UUID
    execution_id: UUID
    lease_id: UUID
    worker_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    generation: int = Field(ge=1)
    task_version: int = Field(ge=1)
    result_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    request_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    policy_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    issued_at: int = Field(gt=0)
    expires_at: int = Field(gt=0)


def key_check(key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError('separate 32-byte bridge key required')


def encode_capability(claims, key):
    key_check(key)
    raw = json.dumps(claims.model_dump(mode='json'), sort_keys=True, separators=(',', ':')).encode()
    payload = base64.urlsafe_b64encode(raw).rstrip(b'=').decode()
    signature = hmac.new(key, b'fde-supervisor-capability-v1:' + payload.encode(), hashlib.sha256).hexdigest()
    return payload + '.' + signature


def decode_capability(token, key, *, now=None):
    key_check(key)
    if not isinstance(token, str) or not 10 < len(token) < 4096:
        raise TaskRevoked('invalid supervisor capability')
    try:
        payload, signature = token.split('.')
        expected = hmac.new(key, b'fde-supervisor-capability-v1:' + payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError('signature')
        raw = base64.b64decode(payload + '=' * (-len(payload) % 4), altchars=b'-_', validate=True)
        claims = Claims.model_validate_json(raw)
        if encode_capability(claims, key) != token:
            raise ValueError('noncanonical payload')
    except (ValueError, TypeError, UnicodeError):
        raise TaskRevoked('invalid supervisor capability') from None
    current = int(time.time()) if now is None else now
    if claims.issued_at > current or claims.expires_at <= current or not 0 < claims.expires_at - claims.issued_at <= 300:
        raise TaskRevoked('expired supervisor capability')
    return claims


def rpc_credential(key):
    key_check(key)
    return hmac.new(key, b'fde-supervisor-authorize-rpc-v1', hashlib.sha256).hexdigest()
