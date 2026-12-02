"""Pack stopped, isolated build output and read bounded runtime archives."""
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import tarfile
from unicodedata import normalize

from .delivery_policy import DeliveryPolicy
from .patch_validation import canonical_path
from .release_artifact import ArtifactRejected


def runtime_path(path, aliases):
    canonical_path(path)
    parts = path.split('/')
    for index, part in enumerate(parts, 1):
        if (part != normalize('NFC', part) or part.endswith((' ', '.'))
                or any(char in part for char in '<>"|?*')
                or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', part)):
            raise ArtifactRejected('non-portable runtime path')
        prefix = '/'.join(parts[:index])
        if aliases.setdefault(prefix.casefold(), prefix) != prefix:
            raise ArtifactRejected('case-aliased runtime paths')


def _bounded_policy(policy):
    if not isinstance(policy, DeliveryPolicy) or not policy.enabled:
        raise ArtifactRejected('enabled delivery policy required')


def _collect(root, prefix, policy):
    aliases = {}
    visited = 0
    directories = [root]
    while directories:
        directory = directories.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                visited += 1
                if visited > policy.maximum_files * 4:
                    raise ArtifactRejected('runtime directory count exceeds bound')
                relative = Path(entry.path).relative_to(root).as_posix()
                name = f'{prefix}/{relative}'
                runtime_path(name, aliases)
                # DirEntry.stat does not supply the real link count on Windows.
                info = os.stat(entry.path, follow_symlinks=False)
                if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ArtifactRejected('runtime links or reparse points are forbidden')
                if stat.S_ISDIR(info.st_mode):
                    directories.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and policy.allows(name):
                    yield name, Path(entry.path), info.st_size
                else:
                    raise ArtifactRejected('runtime link, special file, or path outside policy')


def pack_runtime(root, *, prefix, policy):
    """The caller must remove the writer before providing the output mount."""
    _bounded_policy(policy)
    canonical_path(prefix)
    root = Path(root)
    root_info = root.lstat()
    if (not stat.S_ISDIR(root_info.st_mode)
            or getattr(root_info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ArtifactRejected('runtime root must be a real directory')
    files = sorted(_collect(root, prefix, policy))
    if not 0 < len(files) <= policy.maximum_files:
        raise ArtifactRejected('runtime file count')
    total = 0
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        for name, path, size in files:
            total += size
            if not 0 <= size <= policy.maximum_file_bytes or total > policy.maximum_bundle_bytes:
                raise ArtifactRejected('runtime output exceeds bound')
            with path.open('rb') as stream:
                data = stream.read(size + 1)
            if len(data) != size:
                raise ArtifactRejected('runtime output changed during capture')
            member = tarfile.TarInfo(name)
            member.mode, member.size = 0o444, size
            archive.addfile(member, io.BytesIO(data))
    if output.tell() > policy.maximum_bundle_bytes:
        raise ArtifactRejected('runtime archive exceeds bound')
    return output.getvalue()


def read_runtime(bundle, *, policy):
    _bounded_policy(policy)
    if not isinstance(bundle, bytes) or not 0 < len(bundle) <= policy.maximum_bundle_bytes:
        raise ArtifactRejected('runtime archive size')
    content, aliases = {}, {}
    previous = ''
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle), mode='r:') as archive:
            for member in archive:
                name = member.name
                runtime_path(name, aliases)
                if (name <= previous or len(content) >= policy.maximum_files
                        or not policy.allows(name) or member.type != tarfile.REGTYPE or member.pax_headers
                        or member.mode != 0o444 or not member.uid == member.gid == member.mtime == 0
                        or any('/'.join(name.split('/')[:i]) in content for i in range(1, len(name.split('/'))))):
                    raise ArtifactRejected('runtime order, path, type, or metadata')
                if not 0 <= member.size <= policy.maximum_file_bytes:
                    raise ArtifactRejected('runtime file size')
                with archive.extractfile(member) as stream:
                    data = stream.read(policy.maximum_file_bytes + 1)
                total += len(data)
                if len(data) != member.size or total > policy.maximum_bundle_bytes:
                    raise ArtifactRejected('runtime file bytes')
                content[name] = data
                previous = name
    except (tarfile.TarError, OSError) as exc:
        raise ArtifactRejected('malformed runtime archive') from exc
    if not content:
        raise ArtifactRejected('empty runtime archive')
    return content


def runtime_records(content):
    return [{'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
            for name, data in content.items()]
