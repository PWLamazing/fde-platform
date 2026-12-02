"""Trusted bare-store verification and exact-ref publication. No live wiring."""

import os
from pathlib import Path
import selectors
import shlex
import signal
import subprocess
import time

from .gitlab_mr import BranchEvidence, MRConflict, ReconciliationRequired, TaskRevoked
from .patch_plan import TreeEntry, verify_change_plan


SSH_REMOTE = 'ssh://git@gitlab.example.com:2222/fde-pilot/sample-api.git'


class BareGitPublisher:
    """The store and its config are server-owned, never a Worker checkout.

    Git reads only objects. No checkout, hooks, submodules, named remotes or
    shell command from the repository is executed. A trusted object-ingestion
    path is required before this publisher can be used in production.
    """

    def __init__(self, *, store, remote, authorize, writes_enabled=False,
                 key_path=None, known_hosts=None, disposable_test_root=None, configured_remote=None, project_id=2):
        if type(project_id) is not int or project_id <= 0:
            raise ValueError('explicit publication project required')
        self.project_id = project_id
        self.store = Path(store).resolve(strict=True)
        if not self.store.is_dir() or not (self.store / 'HEAD').is_file():
            raise ValueError('server-managed bare Git store is required')
        self.remote, self.authorize, self.writes_enabled = str(remote), authorize, writes_enabled
        self.test_root = None
        if disposable_test_root is not None:
            self.test_root = Path(disposable_test_root).resolve(strict=True)
            destination = Path(remote).resolve(strict=True)
            if (self.test_root == destination or not destination.is_relative_to(self.test_root)
                    or not self.store.is_relative_to(self.test_root) or destination == self.store
                    or not (destination / 'HEAD').is_file()):
                raise ValueError('file transport must stay inside disposable test root')
            self.remote = str(destination)
        elif self.remote != (configured_remote or SSH_REMOTE):
            raise ValueError('only the server-configured pilot SSH repository is allowed')
        elif configured_remote:
            from urllib.parse import urlsplit
            configured = urlsplit(configured_remote)
            if (configured.scheme != 'ssh' or configured.username != 'git' or not configured.hostname
                    or configured.password or configured.query or configured.fragment
                    or not configured.path.startswith('/') or not configured.path.endswith('.git')):
                raise ValueError('configured SSH repository required')
        self.ssh = None
        if self.test_root is None:
            if not key_path or not known_hosts:
                raise ValueError('explicit broker SSH identity and known-hosts are required')
            identity = Path(key_path).resolve(strict=True)
            hosts = Path(known_hosts).resolve(strict=True)
            self.ssh = shlex.join(['/usr/bin/ssh', '-F', '/dev/null',
                '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', 'ForwardAgent=no',
                '-o', 'ConnectTimeout=8', '-o', 'UserKnownHostsFile=' + str(hosts),
                '-i', str(identity)])
        if self._git('rev-parse', '--is-bare-repository').strip() != b'true':
            raise ValueError('publisher never uses a working checkout')

    def _git(self, *args, timeout=20):
        env = {'PATH': '/usr/bin:/bin', 'HOME': '/tmp', 'LANG': 'C.UTF-8',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
               'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
               'GIT_OPTIONAL_LOCKS': '0', 'GIT_ALLOW_PROTOCOL': 'file' if self.test_root else 'ssh'}
        if self.ssh:
            env['GIT_SSH_COMMAND'] = self.ssh
        command = ['/usr/bin/git', '--no-pager', '-c', 'core.hooksPath=/dev/null',
                   '-c', 'core.attributesFile=/dev/null', '-c', 'credential.helper=',
                   '-c', 'core.fsmonitor=false', '-c', 'protocol.allow=never',
                   '-c', 'protocol.file.allow=' + ('always' if self.test_root else 'never'),
                   '-c', 'protocol.ssh.allow=' + ('never' if self.test_root else 'always'),
                   '--git-dir=' + str(self.store), *args]
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=env, start_new_session=True)
        output, errors = bytearray(), bytearray()
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, output)
                selector.register(process.stderr, selectors.EVENT_READ, errors)
                while selector.get_map():
                    if time.monotonic() >= deadline:
                        raise ReconciliationRequired('Git operation timed out; reconcile before retry')
                    for key, _ in selector.select(0.1):
                        chunk = os.read(key.fileobj.fileno(), 8192)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif len(output) + len(errors) + len(chunk) > 1024 * 1024:
                            raise MRConflict('Git operation exceeds output bound')
                        else:
                            key.data.extend(chunk)
            process.wait(timeout=max(0.001, deadline - time.monotonic()))
            if process.returncode:
                # Do not expose stderr: Git may echo credential/transport data.
                raise ReconciliationRequired('Git operation failed; reconcile current repository state')
            return bytes(output)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.stdout.close()
            process.stderr.close()
            process.wait(timeout=5)

    def _tree(self, sha):
        result = []
        for raw in self._git('ls-tree', '-r', '-z', '--full-tree', sha).split(b'\0'):
            if not raw:
                continue
            metadata, path = raw.split(b'\t', 1)
            mode, kind, blob_id = metadata.decode('ascii').split()
            result.append(TreeEntry(path.decode('utf-8'), blob_id, mode))
        return result

    def verify(self, request, *, claimed_paths=None):
        request.validate()
        if request.project_id != self.project_id:
            raise MRConflict('publisher project mismatch')
        commit = self._git('cat-file', 'commit', request.head_sha)
        headers, message = commit.split(b'\n\n', 1)
        parents = [line[7:].decode('ascii') for line in headers.splitlines() if line.startswith(b'parent ')]
        if parents != [request.base_sha] or message.decode('utf-8').splitlines()[-1:] != [request.marker]:
            raise MRConflict('local commit parent or action marker mismatch')
        plan = verify_change_plan(base_sha=request.base_sha, head_sha=request.head_sha,
                                  base_tree=self._tree(request.base_sha),
                                  head_tree=self._tree(request.head_sha),
                                  read_blob=lambda sha: self._git('cat-file', 'blob', sha),
                                  claimed_paths=claimed_paths)
        if plan.digest != request.patch_digest:
            raise MRConflict('local repair digest differs from requested patch')
        return plan

    def publish(self, request):
        if self.writes_enabled is not True:
            raise PermissionError('Git publication is disabled')
        self.verify(request)
        if self.authorize is None or self.authorize(request) is not True:
            raise TaskRevoked('fresh guarded authorization is required for publication')
        ref = 'refs/heads/' + request.branch
        # Empty expectation permits creation only. Even a concurrent writer
        # cannot cause this command to overwrite an existing branch.
        self._git('push', '--porcelain', '--atomic', '--no-verify', '--no-follow-tags',
                  '--recurse-submodules=no', '--force-with-lease=' + ref + ':',
                  self.remote, request.head_sha + ':' + ref, timeout=60)


class PublishingPlatform:
    """Use Git for exact commit upload, HTTP for independent remote verification."""

    def __init__(self, *, publisher, http):
        self.publisher, self.http = publisher, http

    def find_branch(self, request):
        return self.http.find_branch(request)

    def create_branch(self, request):
        self.http._write_gate(request)
        self.publisher.publish(request)
        branch = self.http.find_branch(request)
        if branch is None:
            raise ReconciliationRequired('uploaded task ref is not visible through GitLab yet')
        return branch

    def find_merge_requests(self, request):
        return self.http.find_merge_requests(request)

    def create_merge_request(self, request):
        return self.http.create_merge_request(request)
