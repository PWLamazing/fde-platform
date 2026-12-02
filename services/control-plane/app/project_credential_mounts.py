"""Render a Compose override that mounts each project SSH key only in its service."""

import argparse
from base64 import b64decode
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

from .container_transport import read_config
from .execution_supervisor import SupervisorError, bounded_process


def private_key_fingerprint(source):
    try:
        status, public, _ = bounded_process(
            ['ssh-keygen', '-y', '-P', '', '-f', str(source)], timeout=5, limit=16384)
        parts = public.split(maxsplit=2)
        if status == 0 and len(parts) >= 2:
            return hashlib.sha256(b64decode(parts[1], validate=True)).digest()
    except (OSError, ValueError, SupervisorError):
        pass
    raise ValueError('usable private SSH identity required') from None


def compose_override(projects, secret_dir):
    root = secret_dir.resolve(strict=True)
    if not root.is_dir() or not projects:
        raise ValueError('secret directory and project credential mappings required')

    override = {'services': {}, 'secrets': {}}
    identities = set()
    for project_id, roles in sorted(projects.items()):
        if not re.fullmatch(r'[1-9][0-9]{0,18}', project_id) or int(project_id) >= 2**63:
            raise ValueError('invalid GitLab project ID')
        if (not isinstance(roles, dict) or not {'worker', 'supervisor'} <= roles.keys()
                or not roles.keys() <= {'worker', 'supervisor', 'broker'}):
            raise ValueError('worker and supervisor SSH files are required; broker is optional')
        for role, name in sorted(roles.items()):
            if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', name)
                    or any(part in ('.', '..') for part in name.split('/'))):
                raise ValueError('SSH file must be relative to the protected secret directory')
            source = root.joinpath(*PurePosixPath(name).parts).resolve(strict=True)
            if not source.is_relative_to(root) or not source.is_file():
                raise ValueError('bounded SSH file inside the protected directory required')
            if not 1 <= source.stat().st_size <= 16384:
                raise ValueError('bounded SSH file inside the protected directory required')
            fingerprint = private_key_fingerprint(source)
            if fingerprint in identities:
                raise ValueError('SSH identities must be distinct for each project and service')
            identities.add(fingerprint)
            target = f'project_{project_id}_{role}_ssh'
            override['secrets'][target] = {'file': source.as_posix().replace('$', '$$')}
            service = override['services'].setdefault(role, {'secrets': []})
            service['secrets'].append({'source': target, 'target': target})
    return override


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mapping', type=Path)
    parser.add_argument('--secret-dir', required=True, type=Path)
    args = parser.parse_args()
    try:
        override = compose_override(read_config(args.mapping), args.secret_dir)
    except (OSError, ValueError):
        print('project SSH files or mapping rejected', file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(override, indent=2))


if __name__ == '__main__':
    main()
