"""Host-side disposable Docker execution; never imported into the test image.

All constructor paths, policy and key are trusted operator configuration. This
is an internal launcher, not an endpoint accepting a Worker checkout or command.
The bare store must already be server-owned; object ingestion is a separate gate.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from uuid import uuid4

from .execution_guard import ResourcePolicy, SupervisorReceipt, sign_receipt
from .gitlab_mr import MRConflict
from .patch_plan import TreeEntry, verify_change_plan
from .patch_validation import canonical_path


class SupervisorError(RuntimeError):
    pass


class OutputLimit(SupervisorError):
    pass


def bounded_process(command, *, timeout=15, limit=256 * 1024, env=None, data=None):
    """Cross-platform pipes; repository output never enters an unbounded buffer."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    buffers = [bytearray(), bytearray()]
    exceeded = threading.Event()
    errors = []

    def drain(pipe, buffer):
        try:
            while chunk := pipe.read(8192):
                if len(buffer) + len(chunk) > limit:
                    exceeded.set()
                    return
                buffer.extend(chunk)
        except OSError as exc:
            errors.append(type(exc).__name__)

    readers = [threading.Thread(target=drain, args=(pipe, buffer), daemon=True)
               for pipe, buffer in zip((process.stdout, process.stderr), buffers)]
    for thread in readers:
        thread.start()

    def observation_error(kind, message):
        error = kind(message)
        error.stdout, error.stderr = bytes(buffers[0]), bytes(buffers[1])
        return error

    try:
        if data is not None:
            # Only small trusted fixture/input payloads use stdin.
            process.stdin.write(data)
            process.stdin.close()
        deadline = time.monotonic() + timeout
        while process.poll() is None or any(thread.is_alive() for thread in readers):
            if exceeded.is_set():
                raise observation_error(OutputLimit, 'external process output exceeded bound')
            if time.monotonic() >= deadline:
                raise observation_error(TimeoutError, 'external process deadline exceeded')
            exceeded.wait(0.01)
        if exceeded.is_set():
            raise observation_error(OutputLimit, 'external process output exceeded bound')
        if errors:
            raise SupervisorError('external process output could not be observed')
        return process.returncode, bytes(buffers[0]), bytes(buffers[1])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        for thread in readers:
            thread.join(timeout=5)
        process.stdout.close()
        process.stderr.close()


def portable_paths(entries):
    """Reject aliases/links on both Linux and Windows before creating any file."""
    seen = {}
    files = set()
    if not entries or len(entries) > 512:
        raise MRConflict('snapshot file count outside pilot bounds')
    for entry in entries:
        canonical_path(entry.path)
        if entry.mode not in ('100644', '100755'):
            raise MRConflict('snapshot cannot contain links or submodules')
        parts = entry.path.split('/')
        for index, part in enumerate(parts):
            if (part.endswith((' ', '.')) or any(c in part for c in '<>"|?*')
                    or part.casefold() == '.git'
                    or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', part)):
                raise MRConflict('ambiguous or metadata snapshot path')
            prefix = '/'.join(parts[:index + 1])
            previous = seen.setdefault(prefix.casefold(), prefix)
            if previous != prefix:
                raise MRConflict('case-aliased snapshot paths')
        if entry.path.casefold() in files:
            raise MRConflict('duplicate snapshot path')
        files.add(entry.path.casefold())
    for path in files:
        parts = path.split('/')
        if any('/'.join(parts[:i]) in files for i in range(1, len(parts))):
            raise MRConflict('snapshot file ancestor collision')


class TrustedGitSnapshot:
    def __init__(self, *, store, git):
        self.store = Path(store).resolve(strict=True)
        self.git = str(Path(git).resolve(strict=True))
        if self.read('rev-parse', '--is-bare-repository').strip() != b'true':
            raise SupervisorError('server-owned bare store required')

    def read(self, *args):
        # Preserve only OS process essentials, never Python/Git/credential vars.
        env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'PATH') if k in os.environ}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0',
                   GIT_ALLOW_PROTOCOL='')
        code, output, _ = bounded_process([self.git, '--no-pager', '-c', 'core.hooksPath=' + os.devnull,
            '-c', 'core.fsmonitor=false', '-c', 'credential.helper=', '-c', 'protocol.allow=never',
            '--git-dir=' + str(self.store), *args], env=env, limit=1024 * 1024)
        if code:
            raise SupervisorError('trusted Git object read failed')
        return output

    def tree(self, sha):
        entries = []
        for row in self.read('ls-tree', '-r', '-z', '--full-tree', sha).split(b'\0'):
            if row:
                metadata, path = row.split(b'\t', 1)
                mode, kind, blob = metadata.decode('ascii').split()
                entries.append(TreeEntry(path.decode('utf-8'), blob, mode))
        return entries

    def export(self, request, policy, destination):
        request.validate()
        headers, message = self.read('cat-file', 'commit', request.head_sha).split(b'\n\n', 1)
        parents = [row[7:].decode('ascii') for row in headers.splitlines() if row.startswith(b'parent ')]
        if parents != [request.base_sha] or message.decode('utf-8').splitlines()[-1:] != [request.marker]:
            raise MRConflict('snapshot parent or action marker mismatch')
        head = self.tree(request.head_sha)
        portable_paths(head)
        plan = verify_change_plan(base_sha=request.base_sha, head_sha=request.head_sha,
            base_tree=self.tree(request.base_sha), head_tree=head,
            read_blob=lambda sha: self.read('cat-file', 'blob', sha))
        policy.check_plan(request, plan)
        total = 0
        for entry in head:
            data = self.read('cat-file', 'blob', entry.blob_id)
            total += len(data)
            if len(data) > 1024 * 1024 or total > 4 * 1024 * 1024:
                raise MRConflict('snapshot content exceeds pilot bounds')
            actual = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
            if actual != entry.blob_id:
                raise MRConflict('snapshot blob identity mismatch')
            path = destination.joinpath(*entry.path.split('/'))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(data)
            path.chmod(0o555 if entry.mode == '100755' else 0o444)
        return plan


class DockerSupervisor:
    def __init__(self, *, docker, source, root, key, image_digest, snapshot_volume=None, volume_root=None):
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError('supervisor-only signing key required')
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest):
            raise ValueError('pinned image required')
        self.docker = str(Path(docker).resolve(strict=True))
        self.source, self.key, self.image = source, key, image_digest
        self.root = Path(root).resolve(strict=True)
        self.snapshot_volume = snapshot_volume
        self.volume_root = Path(volume_root).resolve(strict=True) if volume_root else None
        if snapshot_volume and (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}', snapshot_volume)
                                or not self.volume_root or not self.root.is_relative_to(self.volume_root)):
            raise ValueError('snapshot volume must contain the supervisor execution root')
        self.evidence = self.root / 'receipts'
        self.evidence.mkdir(mode=0o700, exist_ok=True)
        self.cleanup_uncertain = False

    def cli(self, *args, timeout=15):
        code, out, _ = bounded_process([self.docker, *args], timeout=timeout)
        if code:
            raise SupervisorError('Docker lifecycle operation failed')
        return out

    def snapshot_mount(self, snapshot, target='/workspace'):
        if self.snapshot_volume:
            relative = Path(snapshot).resolve(strict=True).relative_to(self.volume_root).as_posix()
            return ('type=volume,source=' + self.snapshot_volume + ',target=' + target + ',readonly,'
                    'volume-subpath=' + relative + ',volume-nocopy')
        return 'type=bind,source=' + str(snapshot) + ',target=' + target + ',readonly'

    @contextmanager
    def slot(self):
        lock = self.root / '.active'
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError:
            raise SupervisorError('supervisor busy or stale run needs reconciliation') from None
        try:
            yield
        finally:
            if not self.cleanup_uncertain:
                (lock / 'intent.json').unlink(missing_ok=True)
                lock.rmdir()

    def execute(self, request, policy):
        if not isinstance(policy, ResourcePolicy) or policy.image_digest != self.image:
            raise SupervisorError('policy does not match operator-pinned image')
        with self.slot(), tempfile.TemporaryDirectory(prefix='snapshot-', dir=self.root) as temporary:
            snapshot = Path(temporary)
            plan = self.source.export(request, policy, snapshot)
            # The mount exposes only this snapshot; uid 10002 must traverse it.
            snapshot.chmod(0o755)
            (snapshot / 'dist').mkdir(mode=0o777, exist_ok=True)
            (snapshot / 'dist').chmod(0o777)
            image = json.loads(self.cli('image', 'inspect', self.image))[0]
            if image['Id'] != self.image:
                raise SupervisorError('local image identity mismatch')
            nonce = uuid4().hex
            name = 'fde-supervised-' + nonce
            with (self.root / '.active/intent.json').open('x', encoding='utf-8') as stream:
                json.dump({'container_name': name, 'request_digest': request.digest,
                           'head_sha': request.head_sha, 'policy_digest': policy.digest}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            # Container command and mounts are constructed here, never from test output.
            entrypoint = policy.command[0]
            command = list(policy.command[1:])
            args = ['create', '--pull=never', '--name', name, '--network=none', '--read-only',
                '--user=10002:10002', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
                '--memory=3g', '--memory-swap=3g', '--cpus=1.0', '--pids-limit=128',
                '--tmpfs=/tmp:rw,noexec,nosuid,size=16m,mode=1777',
                '--tmpfs=/workspace/source/dist:rw,nosuid,nodev,size=256m,mode=1777', '--log-driver=none',
                '--mount', self.snapshot_mount(snapshot, '/workspace/source'),
                '--workdir=/workspace/source',
                '--env=PATH=/workspace/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                '--env=NODE_PATH=/workspace/node_modules', '--env=NODE_OPTIONS=--max-old-space-size=2048',
                '--env=HOME=/tmp', '--env=PYTHONDONTWRITEBYTECODE=1',
                '--env=PYTHONUNBUFFERED=1', '--entrypoint='+entrypoint, self.image, *command]
            failure = None
            observed = None
            stdout = stderr = b''
            timed_out = False
            started = time.monotonic()
            try:
                self.cli(*args)
                config = json.loads(self.cli('inspect', name))[0]
                started = time.monotonic()
                try:
                    code, stdout, stderr = bounded_process([self.docker, 'start', '--attach', name],
                                                           timeout=policy.timeout_seconds)
                except TimeoutError as exc:
                    stdout, stderr = exc.stdout, exc.stderr
                    timed_out = True
                except OutputLimit as exc:
                    stdout, stderr = exc.stdout, exc.stderr
                    failure = 'output_limit'
                elapsed = int((time.monotonic() - started) * 1000)
                observed = json.loads(self.cli('inspect', name))[0]['State']
                if not timed_out and failure is None:
                    if observed['Status'] != 'exited' or observed['Running'] or observed['Error']:
                        raise SupervisorError('execution outcome is unknown')
                    if code != observed['ExitCode']:
                        raise SupervisorError('Docker exit observations disagree')
                    if observed.get('OOMKilled'):
                        failure = 'oom'
            finally:
                # Even detached descendants die here. Unknown cleanup prevents signing.
                # Removal by generated name also covers a lost create response.
                self.cleanup_uncertain = True
                self.cli('rm', '--force', name)
                if name.encode() in self.cli('ps', '-a', '--format', '{{.Names}}').splitlines():
                    raise SupervisorError('container cleanup could not be confirmed')
                self.cleanup_uncertain = False
            now = int(time.time())
            receipt = SupervisorReceipt(nonce=nonce, request_digest=request.digest,
                policy_digest=policy.digest, worker_id=policy.worker_id, image_digest=self.image,
                command=policy.command, exit_code=124 if timed_out else 125 if failure else observed['ExitCode'],
                timed_out=timed_out, elapsed_ms=elapsed,
                stdout_digest=hashlib.sha256(stdout).hexdigest(), stderr_digest=hashlib.sha256(stderr).hexdigest(),
                issued_at=now, expires_at=now + 300)
            envelope = sign_receipt(receipt, self.key)
            evidence = {'envelope': envelope, 'request_digest': request.digest,
                'head_sha': request.head_sha, 'patch_digest': plan.digest,
                'container_id': config['Id'], 'container_removed': True,
                'failure': failure, 'state_before_removal': observed,
                'output_digests_cover': 'bounded observed prefixes' if failure == 'output_limit' or timed_out else 'complete observed streams',
                'host_config': config['HostConfig'],
                'mounts': config['Mounts'], 'container_config': config['Config']}
            path = self.evidence / (nonce + '.json')
            with path.open('x', encoding='utf-8') as stream:
                json.dump(evidence, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            return evidence
