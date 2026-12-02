"""Bounded raw Git object admission, never a Worker checkout/bundle/pack import.

Constructor paths and providers are trusted control-plane configuration. The
caller supplies uploaded bytes, not a path. No repository code is executed.
"""

import base64
import binascii
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
import zlib

from .execution_guard import ResourcePolicy
from .execution_supervisor import TrustedGitSnapshot, portable_paths
from .gitlab_mr import MRConflict, TaskRevoked
from .patch_plan import TreeEntry, verify_change_plan


MAX_UPLOAD = 6 * 1024 * 1024
MAX_CONTENT = 4 * 1024 * 1024
MAX_OBJECTS = 1024
LIMITS = {'commit': 16 * 1024, 'tree': 32 * 1024, 'blob': 128 * 1024}
TRUSTED_LIMITS = {**LIMITS, 'blob': 1024 * 1024}


def object_id(kind, data):
    return hashlib.sha1(kind.encode() + b' ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MRConflict('duplicate submission JSON key')
        result[key] = value
    return result


def decode_submission(payload, request):
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_UPLOAD:
        raise MRConflict('submission byte bound exceeded')
    try:
        value = json.loads(payload, object_pairs_hook=unique_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise MRConflict('invalid submission JSON') from None
    if (not isinstance(value, dict) or set(value) != {'schema', 'request_digest', 'objects'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['request_digest'] != request.digest
            or not isinstance(value['objects'], list) or not 0 < len(value['objects']) <= MAX_OBJECTS):
        raise MRConflict('invalid submission envelope')
    objects, total = {}, 0
    for item in value['objects']:
        if (not isinstance(item, dict) or set(item) != {'id', 'type', 'data'}
                or not isinstance(item['id'], str) or not re.fullmatch(r'[0-9a-f]{40}', item['id'])
                or not isinstance(item['type'], str) or item['type'] not in LIMITS
                or not isinstance(item['data'], str) or len(item['data']) > 175000):
            raise MRConflict('invalid raw Git object record')
        try:
            data = base64.b64decode(item['data'], validate=True)
        except (ValueError, binascii.Error):
            raise MRConflict('invalid object base64') from None
        if (len(data) > LIMITS[item['type']] or object_id(item['type'], data) != item['id']
                or item['id'] in objects):
            raise MRConflict('object size, identity or uniqueness mismatch')
        total += len(data)
        if total > MAX_CONTENT:
            raise MRConflict('aggregate object bytes exceeded')
        objects[item['id']] = (item['type'], data)
    return objects


def commit_tree(data, request):
    try:
        headers, message = data.split(b'\n\n', 1)
        lines = headers.splitlines()
        trees = [line[5:].decode('ascii') for line in lines if line.startswith(b'tree ')]
        parents = [line[7:].decode('ascii') for line in lines if line.startswith(b'parent ')]
        if (len(trees) != 1 or not re.fullmatch('[0-9a-f]{40}', trees[0])
                or parents != [request.base_sha]
                or message.decode('utf-8').splitlines()[-1:] != [request.marker]):
            raise MRConflict('commit tree, parent or action marker mismatch')
        return trees[0]
    except (ValueError, UnicodeError):
        raise MRConflict('invalid repair commit') from None


def flatten_tree(root, read):
    entries, total, nodes = [], 0, 0

    def walk(sha, prefix='', depth=0):
        nonlocal total, nodes
        nodes += 1
        if depth > 16 or nodes > MAX_OBJECTS:
            raise MRConflict('tree depth or object traversal bound exceeded')
        data = read(sha, 'tree')
        if not data:
            raise MRConflict('empty trees are outside pilot snapshot format')
        offset, previous, names = 0, None, set()
        while offset < len(data):
            space, nul = data.find(b' ', offset), data.find(b'\0', offset)
            if space < offset or nul <= space or nul + 21 > len(data):
                raise MRConflict('malformed raw tree')
            mode = data[offset:space]
            name = data[space + 1:nul]
            if mode not in (b'40000', b'100644', b'100755') or not name or b'/' in name:
                raise MRConflict('unsupported tree entry')
            order = name + (b'/' if mode == b'40000' else b'')
            if previous is not None and order <= previous or name in names:
                raise MRConflict('noncanonical tree ordering or duplicate name')
            previous = order
            names.add(name)
            child = data[nul + 1:nul + 21].hex()
            offset = nul + 21
            try:
                path = prefix + name.decode('utf-8')
            except UnicodeError:
                raise MRConflict('tree path is not UTF-8') from None
            # Check directory names as well as files, including empty dirs.
            portable_paths([TreeEntry(path, child, '100644')])
            if mode == b'40000':
                walk(child, path + '/', depth + 1)
            else:
                blob = read(child, 'blob')
                total += len(blob)
                entries.append(TreeEntry(path, child, mode.decode('ascii')))
                if len(entries) > 512 or total > MAX_CONTENT:
                    raise MRConflict('head snapshot exceeds pilot bounds')
    walk(root)
    portable_paths(entries)
    return entries


class ObjectIngester:
    def __init__(self, *, source, root, baseline_provider, authorize, enabled=False):
        if not isinstance(source, TrustedGitSnapshot) or not callable(baseline_provider) or not callable(authorize):
            raise ValueError('trusted store and server-side authorization/baseline providers required')
        self.source, self.baseline_provider, self.authorize = source, baseline_provider, authorize
        self.root = Path(root).resolve(strict=True)
        self.manifests = self.root / 'accepted'
        self.manifests.mkdir(mode=0o700, exist_ok=True)
        self.enabled = enabled
        for unsafe in ('objects/info/alternates', 'objects/info/http-alternates', 'shallow'):
            if (self.source.store / unsafe).exists():
                raise ValueError('alternate or shallow trusted store is not supported')

    def gate(self, request, policy):
        request.validate()
        if not isinstance(policy, ResourcePolicy) or self.authorize(request, policy) is not True:
            raise TaskRevoked('fresh server-side object admission authorization required')
        if self.baseline_provider(request) != request.base_sha:
            raise TaskRevoked('server baseline changed before object admission')

    @contextmanager
    def slot(self, request):
        lock = self.root / '.ingest-active'
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError:
            raise MRConflict('ingestion busy or interrupted; reconcile before retry') from None
        try:
            with (lock / 'intent.json').open('x', encoding='utf-8') as stream:
                json.dump({'request_digest': request.digest, 'head_sha': request.head_sha}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            yield
        finally:
            (lock / 'intent.json').unlink(missing_ok=True)
            lock.rmdir()

    def validate(self, objects, request, policy):
        used = set()

        def read(sha, kind):
            if sha in objects:
                actual_kind, data = objects[sha]
                used.add(sha)
                if actual_kind != kind:
                    raise MRConflict('object graph type mismatch')
            else:
                data = self.source.read('cat-file', kind, sha)
            limit = LIMITS[kind] if sha in objects else TRUSTED_LIMITS[kind]
            if len(data) > limit or object_id(kind, data) != sha:
                raise MRConflict('object graph identity or size mismatch')
            return data
        # A baseline is never supplied by the Worker. It must exist independently.
        baseline = self.source.read('cat-file', 'commit', request.base_sha)
        if object_id('commit', baseline) != request.base_sha:
            raise MRConflict('trusted baseline object is corrupt')
        root = commit_tree(read(request.head_sha, 'commit'), request)
        head = flatten_tree(root, read)
        if used != set(objects):
            raise MRConflict('unrelated objects are not admitted')
        plan = verify_change_plan(base_sha=request.base_sha, head_sha=request.head_sha,
            base_tree=self.source.tree(request.base_sha), head_tree=head,
            read_blob=lambda sha: read(sha, 'blob'))
        policy.check_plan(request, plan)
        return plan

    def install_object(self, sha, kind, data):
        objects = self.source.store / 'objects'
        shard = objects / sha[:2]
        shard.mkdir(mode=0o700, exist_ok=True)
        if objects.is_symlink() or shard.is_symlink():
            raise MRConflict('trusted object directory is a link')
        destination = shard / sha[2:]
        if destination.exists():
            if destination.is_symlink() or self.source.read('cat-file', kind, sha) != data:
                raise MRConflict('existing trusted object differs')
            return
        with tempfile.NamedTemporaryFile(prefix='incoming-', dir=shard, delete=False) as stream:
            temporary = Path(stream.name)
            raw = kind.encode() + b' ' + str(len(data)).encode() + b'\0' + data
            stream.write(zlib.compress(raw))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Hard-link creation is atomic and cannot overwrite an existing object.
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if destination.is_symlink() or self.source.read('cat-file', kind, sha) != data:
                    raise MRConflict('concurrent object identity conflict') from None
        finally:
            temporary.unlink(missing_ok=True)

    def accepted_manifest(self, request, policy):
        """Pure local evidence read; caller owns current authorization."""
        path = self.manifests / (request.request_id.hex + '.json')
        if not path.is_file() or path.is_symlink():
            raise TaskRevoked('repair has no accepted ingestion manifest')
        value = json.loads(path.read_text(encoding='utf-8'))
        if (value.get('request_digest') != request.digest or value.get('policy_digest') != policy.digest
                or value.get('head_sha') != request.head_sha):
            raise TaskRevoked('accepted ingestion binding differs from current request/policy')
        return value

    def require_accepted(self, request, policy):
        self.gate(request, policy)
        return self.accepted_manifest(request, policy)

    def verify_accepted_content(self, request, policy):
        """Pure content check for an already-authorized publication transaction.

        Must not call an authorization provider here: the PostgreSQL publisher
        already holds its control lock and has checked task/lease/grant context.
        Re-entering database authorization on another connection would deadlock.
        This method never authorizes execution or publication by itself.
        """
        self.accepted_manifest(request, policy)
        return self.validate({}, request, policy)

    def verify_accepted(self, request, policy):
        self.require_accepted(request, policy)
        plan = self.verify_accepted_content(request, policy)
        self.gate(request, policy)
        return plan

    def ingest(self, payload, request, policy):
        if self.enabled is not True:
            raise PermissionError('object admission is disabled')
        self.gate(request, policy)
        objects = decode_submission(payload, request)
        digest = hashlib.sha256(payload).hexdigest()
        with self.slot(request):
            plan = self.validate(objects, request, policy)
            path = self.manifests / (request.request_id.hex + '.json')
            if path.exists():
                existing = self.require_accepted(request, policy)
                if existing['submission_digest'] != digest:
                    raise MRConflict('accepted submission cannot be rebound')
                return existing
            self.gate(request, policy)
            for sha, (kind, data) in sorted(objects.items()):
                self.install_object(sha, kind, data)
            # Git sees only self-parsed, bounded, hash-verified objects; no packs,
            # Worker config, hooks, refs or alternates are copied into this store.
            self.source.read('fsck', '--strict', '--no-dangling', '--no-reflogs', request.head_sha)
            self.gate(request, policy)
            value = {'schema': 1, 'request_digest': request.digest, 'policy_digest': policy.digest,
                'base_sha': request.base_sha, 'head_sha': request.head_sha, 'patch_digest': plan.digest,
                'submission_digest': digest, 'object_ids': sorted(objects)}
            temporary = self.manifests / ('.new-' + uuid4().hex)
            try:
                with temporary.open('x', encoding='utf-8') as stream:
                    json.dump(value, stream, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return value


class AcceptedGitSnapshot:
    """Require durable admission and current grant before any supervisor export."""
    def __init__(self, ingester):
        self.ingester = ingester

    def export(self, request, policy, destination):
        self.ingester.verify_accepted(request, policy)
        return self.ingester.source.export(request, policy, destination)
