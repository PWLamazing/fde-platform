"""Validate worker patch metadata before accepting it into the control plane."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import PurePosixPath
import re


class PatchValidationError(ValueError):
    pass


@dataclass(frozen=True)
class PatchFile:
    path: str
    content: bytes
    mode: int = 0o100644


@dataclass(frozen=True)
class ValidatedPatch:
    base_sha: str
    files: tuple[PatchFile, ...]
    digest: str
    total_bytes: int


PROTECTED_NAMES = {
    '.git', '.gitmodules', 'Dockerfile', 'Dockerfile.prod',
    'Jenkinsfile', 'compose.yaml', 'docker-compose.yml',
}
PROTECTED_PREFIXES = ('.github/', '.gitlab/', 'deploy/', 'secrets/', 'credentials/')
MAX_FILES = 32
MAX_FILE_BYTES = 128 * 1024
MAX_TOTAL_BYTES = 512 * 1024
HEX40 = set('0123456789abcdef')


def _path_error(path: str) -> PatchValidationError:
    return PatchValidationError(f'path is outside the allowed patch scope: {path!r}')


def canonical_path(path: str) -> str:
    if (not isinstance(path, str) or not path or len(path.encode('utf-8')) > 512
            or '\\' in path or ':' in path or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise PatchValidationError('invalid repository path')
    pure = PurePosixPath(path)
    if not pure.parts or pure.is_absolute() or pure.as_posix() != path or any(part in ('.', '..') for part in pure.parts):
        raise _path_error(path)
    return path


def validate_scope(path: str, prefix: str):
    canonical_path(path)
    if prefix != '.':
        canonical_path(prefix)
        if not path.startswith(prefix + '/'):
            raise _path_error(path)
    parts = PurePosixPath(path).parts
    lowered = tuple(part.casefold() for part in parts)
    protected = {name.casefold() for name in PROTECTED_NAMES}
    if (any(part in protected or part.startswith('dockerfile.') or part.startswith('jenkinsfile.')
            or part.startswith('.env.') or part in ('secrets', 'credentials', 'deploy')
            or part in ('.ssh', '.env', '.gitlab-ci.yml', '.gitlab-ci.yaml', 'compose.yml',
                        'docker-compose.yaml', '.gitattributes', '.gitignore')
            or part.endswith(('.secret', '.pem', '.key')) for part in lowered)
            or any(path.casefold().startswith(p) for p in PROTECTED_PREFIXES)):
        raise PatchValidationError('protected path cannot be changed')


def validate_patch(*, base_sha: str, expected_base_sha: str, files: list[PatchFile],
                   module_prefix: str = '.') -> ValidatedPatch:
    if not re.fullmatch('[0-9a-f]{40}', base_sha):
        raise PatchValidationError('base_sha must be a 40-character lowercase Git SHA')
    if base_sha != expected_base_sha:
        raise PatchValidationError('base_sha does not match the pinned task revision')
    if not files:
        raise PatchValidationError('patch must contain at least one file')
    if len(files) > MAX_FILES:
        raise PatchValidationError('patch contains too many files')

    prefix = module_prefix
    if prefix != '.':
        canonical_path(prefix)
    seen: set[str] = set()
    normalized: list[PatchFile] = []
    total = 0
    for item in sorted(files, key=lambda value: value.path):
        path = canonical_path(item.path)
        validate_scope(path, prefix)
        pure = PurePosixPath(path)
        if path != pure.as_posix() or pure.is_absolute() or '..' in pure.parts or not path:
            raise _path_error(path)
        if path in seen:
            raise PatchValidationError(f'duplicate patch path: {path!r}')
        seen.add(path)
        if any(part in PROTECTED_NAMES for part in pure.parts):
            raise PatchValidationError(f'protected file cannot be changed: {path!r}')
        if any(path == p or path.startswith(p) for p in PROTECTED_PREFIXES):
            raise PatchValidationError(f'protected path cannot be changed: {path!r}')
        if os.path.isabs(path) or len(item.content) > MAX_FILE_BYTES:
            raise PatchValidationError(f'file is too large or absolute: {path!r}')
        if item.mode not in (0o100644, 0o100755):
            raise PatchValidationError(f'unsupported file mode: {path!r}')
        try:
            item.content.decode('utf-8')
        except UnicodeDecodeError:
            raise PatchValidationError('binary content is not supported') from None
        if b'\0' in item.content:
            raise PatchValidationError('binary content is not supported')
        total += len(item.content)
        if total > MAX_TOTAL_BYTES:
            raise PatchValidationError('patch is too large')
        normalized.append(PatchFile(path=path, content=bytes(item.content), mode=item.mode))

    canonical = bytearray()
    for item in normalized:
        canonical.extend(item.path.encode('utf-8'))
        canonical.extend(b'\0')
        canonical.extend(str(item.mode).encode('ascii'))
        canonical.extend(b'\0')
        canonical.extend(item.content)
        canonical.extend(b'\0')
    return ValidatedPatch(base_sha=base_sha, files=tuple(normalized),
                          digest=hashlib.sha256(canonical).hexdigest(), total_bytes=total)
