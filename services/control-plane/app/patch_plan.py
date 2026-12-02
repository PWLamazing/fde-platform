"""Independently verify a complete bounded Git tree change, without checkout."""

from dataclasses import asdict, dataclass
import hashlib
import json
import re

from .patch_validation import (MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES,
                               PatchValidationError, canonical_path, validate_scope)


@dataclass(frozen=True)
class TreeEntry:
    path: str
    blob_id: str
    mode: str


@dataclass(frozen=True)
class Change:
    path: str
    operation: str
    old_blob: str | None
    new_blob: str | None
    mode: str
    content_sha256: str | None


@dataclass(frozen=True)
class VerifiedChangePlan:
    base_sha: str
    head_sha: str
    changes: tuple[Change, ...]
    digest: str
    total_content_bytes: int


def _tree(entries):
    if not isinstance(entries, (list, tuple)) or len(entries) > 4096:
        raise PatchValidationError('tree exceeds the bounded sample repository')
    result = {}
    for entry in entries:
        canonical_path(entry.path)
        if entry.path in result or not re.fullmatch('[0-9a-f]{40}', entry.blob_id):
            raise PatchValidationError('duplicate path or invalid Git object identity')
        result[entry.path] = entry
    for path in result:
        parts = path.split('/')
        if any('/'.join(parts[:i]) in result for i in range(1, len(parts))):
            raise PatchValidationError('tree path has a file or link ancestor')
    return result


def verify_change_plan(*, base_sha, head_sha, base_tree, head_tree, read_blob,
                       claimed_paths=None, module_prefix='.'):
    for sha in (base_sha, head_sha):
        if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha):
            raise PatchValidationError('invalid pinned commit SHA')
    if base_sha == head_sha:
        raise PatchValidationError('repair head equals base')
    base, head = _tree(base_tree), _tree(head_tree)
    changed = sorted(p for p in base.keys() | head.keys() if base.get(p) != head.get(p))
    if not changed or len(changed) > MAX_FILES:
        raise PatchValidationError('empty or oversized changed-file list')
    if claimed_paths is not None:
        if (len(claimed_paths) != len(set(claimed_paths)) or set(claimed_paths) != set(changed)):
            raise PatchValidationError('claimed changed paths differ from actual trees')
    total = 0
    changes = []
    for path in changed:
        validate_scope(path, module_prefix)
        old, new = base.get(path), head.get(path)
        for item in (old, new):
            if item is not None and item.mode not in ('100644', '100755'):
                raise PatchValidationError('symlinks and submodules cannot be changed')
        if old and new and old.mode != new.mode:
            raise PatchValidationError('file mode changes are not supported')
        contents = {}
        for item in (old, new):
            if item is None or item.blob_id in contents:
                continue
            data = read_blob(item.blob_id)
            if not isinstance(data, bytes) or len(data) > MAX_FILE_BYTES:
                raise PatchValidationError('file content exceeds limit')
            expected_blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
            if expected_blob != item.blob_id:
                raise PatchValidationError('Git blob content does not match object ID')
            try:
                data.decode('utf-8')
            except UnicodeDecodeError:
                raise PatchValidationError('binary patch is not supported') from None
            if b'\0' in data:
                raise PatchValidationError('binary patch is not supported')
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise PatchValidationError('total changed content exceeds limit')
            contents[item.blob_id] = data
        changes.append(Change(path, 'update' if old and new else 'create' if new else 'delete',
                              old.blob_id if old else None, new.blob_id if new else None,
                              (new or old).mode,
                              hashlib.sha256(contents[new.blob_id]).hexdigest() if new else None))
    canonical = json.dumps({'schema': 1, 'base_sha': base_sha, 'head_sha': head_sha,
                            'changes': [asdict(change) for change in changes]},
                           sort_keys=True, separators=(',', ':')).encode()
    return VerifiedChangePlan(base_sha, head_sha, tuple(changes),
                               hashlib.sha256(canonical).hexdigest(), total)
