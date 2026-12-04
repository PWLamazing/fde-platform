"""Bounded internal HTTP and explicit SSH/Git configuration for Linux containers."""
import json
from functools import lru_cache
import os
from pathlib import Path
import re
import shlex
import tempfile
from urllib.parse import urlsplit
import urllib.request

from .execution_supervisor import bounded_process, TrustedGitSnapshot
from .object_ingestion import unique_keys
from .project_catalog import SAMPLE, valid_branch, valid_repository


def origin(value):
    p = urlsplit(value)
    if (p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password
            or p.path or p.query or p.fragment):
        raise ValueError('explicit service origin required')
    return value


def rpc(base, path, payload=None, *, headers=None, timeout=20, limit=2*1024*1024, raw=None):
    origin(base)
    if not path.startswith('/') or path.startswith('//'):
        raise ValueError('relative API path required')
    if raw is not None and payload is not None:
        raise ValueError('one request body required')
    body = raw if raw is not None else None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=body,
        headers={'Content-Type': 'application/json', **(headers or {})},
        method='GET' if body is None else 'POST')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs): return None
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
        value = response.read(limit+1)
    if len(value) > limit:
        raise ValueError('response bound exceeded')
    return json.loads(value, object_pairs_hook=unique_keys)


def read_config(path):
    value = json.loads(Path(path).read_bytes(), object_pairs_hook=unique_keys)
    if not isinstance(value, dict):
        raise ValueError('configuration object required')
    return value


def secret(path):
    value = Path(path).read_bytes()
    if len(value) != 32:
        raise ValueError('32-byte service secret required')
    return value


@lru_cache(maxsize=8)
def private_identity(path):
    # Compose file secrets on Windows retain host mount permissions. OpenSSH
    # requires a private copy owned by the service, even on that staging host.
    value = Path(path).read_bytes()
    if not 1 <= len(value) <= 16384:
        raise ValueError('bounded SSH identity required')
    root = Path(tempfile.mkdtemp(prefix='fde-ssh-'))
    target = root/'identity'
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(value)
    return str(target)


def ssh_command(cfg):
    return [cfg.get('ssh', '/usr/bin/ssh'), '-F', '/dev/null', '-o', 'BatchMode=yes',
        '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
        '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', 'ForwardAgent=no',
        '-o', 'UserKnownHostsFile='+cfg['known_hosts'], '-i', private_identity(cfg['identity'])]


def git(cfg, *args, data=None, extra_env=None):
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/tmp', 'LANG': 'C.UTF-8',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
        'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
        'GIT_OPTIONAL_LOCKS': '0', 'GIT_ALLOW_PROTOCOL': 'ssh'}
    env.update(extra_env or {})
    code, out, _ = bounded_process([cfg.get('git', '/usr/bin/git'), '-c', 'core.hooksPath=/dev/null',
        '-c', 'credential.helper=', '-c', 'core.fsmonitor=false', *args], data=data, env=env,
        timeout=60, limit=6*1024*1024)
    if code:
        raise RuntimeError('trusted Git operation failed')
    return out


def validate_project_remote(value, repository=None):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError('configured Git SSH repository required')
    remote = urlsplit(value)
    remote_repository = remote.path[1:-4] if remote.path.startswith('/') and remote.path.endswith('.git') else ''
    if (remote.scheme != 'ssh' or remote.username != 'git' or remote.password is not None or remote.query or remote.fragment
            or not remote.hostname or remote.port == 0 or not valid_repository(remote_repository)
            or repository is not None and remote_repository != repository):
        raise ValueError('configured Git source differs from project repository')


def project_git_source(cfg, project_id, *, repository=None, branch=None):
    if type(project_id) is not int or project_id <= 0:
        raise ValueError('explicit Git project identity required')
    sources = cfg.get('git_sources')
    if sources is None:
        if project_id != SAMPLE['gitlab_project_id'] or repository not in (None, SAMPLE['repository']):
            raise ValueError('explicit project Git source required')
        source = cfg.get('git_source')
        repository = SAMPLE['repository']
        branch = branch or SAMPLE['default_branch']
    else:
        source = sources.get(str(project_id)) if isinstance(sources, dict) else None
    if not isinstance(source, dict):
        raise ValueError('explicit project Git source required')
    validate_project_remote(source.get('remote'), repository)
    configured_branch = source.get('branch', branch)
    if not valid_branch(configured_branch) or (branch is not None and configured_branch != branch):
        raise ValueError('configured Git source differs from project branch')
    if any(not isinstance(source.get(key), str) or not source[key] for key in ('identity', 'known_hosts')):
        raise ValueError('project Git identity and host verification are required')
    shared_role_ok = bool(cfg.get('allow_shared_role_identity')) and source['identity'] == cfg.get('identity')
    if not shared_role_ok and sources is not None and any(
        key != str(project_id) and isinstance(other, dict) and other.get('identity') == source['identity']
        for key, other in sources.items()
    ):
        raise ValueError('project Git identity must not be reused across repositories')
    return {**source, 'branch': configured_branch}


def baseline_ref(branch, project_id=None):
    if not valid_branch(branch):
        raise ValueError('configured Git branch required')
    if project_id is None:
        return 'refs/heads/' + branch
    if type(project_id) is not int or project_id <= 0:
        raise ValueError('explicit Git project identity required')
    return f'refs/fde/projects/{project_id}/heads/{branch}'


def fetch_baseline(cfg, store, expected=None, branch='main', *, project_id=None):
    store = Path(store)
    validate_project_remote(cfg.get('remote'))
    source_ref = baseline_ref(branch)
    ref = baseline_ref(branch, project_id)
    if not store.exists():
        git(cfg, 'init', '--bare', str(store))
    git(cfg, '--git-dir='+str(store), 'fetch', '--no-tags', cfg['remote'],
        source_ref + ':' + ref, extra_env={'GIT_SSH_COMMAND': shlex.join(ssh_command(cfg))})
    actual = git(cfg, '--git-dir='+str(store), 'rev-parse', ref).decode().strip()
    if not re.fullmatch('[0-9a-f]{40}', actual) or expected and actual != expected:
        raise RuntimeError('pinned project baseline changed')
    return TrustedGitSnapshot(store=store, git=cfg.get('git', '/usr/bin/git'))
