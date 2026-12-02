"""Isolated generated runtime capture for the operator's build pipeline."""
import hashlib
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from .execution_supervisor import bounded_process
from .release_artifact import ArtifactRejected
from .runtime_archive import read_runtime


_CONTAINER = ('--pull=never', '--network=none', '--read-only', '--user=10002:10002',
              '--cap-drop=ALL', '--security-opt=no-new-privileges:true', '--pids-limit=128',
              '--log-driver=none')
_COLLECT = """
import json
import sys
from app.delivery_policy import DeliveryPolicy
from app.runtime_archive import pack_runtime

policy = json.loads(sys.argv[1])
policy['runtime_paths'] = tuple(policy['runtime_paths'])
sys.stdout.buffer.write(pack_runtime('/runtime', prefix=sys.argv[2], policy=DeliveryPolicy(**policy)))
"""


class Docker:
    def __init__(self, executable):
        self.executable = str(Path(executable).resolve(strict=True))

    def call(self, *args, timeout=20, limit=256*1024, data=None):
        return bounded_process([self.executable, *args], timeout=timeout, limit=limit, data=data)

    def check(self, *args, timeout=20, limit=256*1024, data=None):
        code, output, _ = self.call(*args, timeout=timeout, limit=limit, data=data)
        if code:
            raise ArtifactRejected(f'Docker {args[0]} did not succeed')
        return output

    def image(self, identity):
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', identity):
            raise ArtifactRejected('local image must be pinned by digest')
        actual = self.check('image', 'inspect', '--format', '{{.Id}}', identity).decode().strip()
        if actual != identity:
            raise ArtifactRejected('local image identity changed')
        return identity

    def remove_container(self, name):
        self.call('rm', '--force', '--volumes', name)
        if self.check('ps', '-a', '--filter', 'name=^/'+name+'$', '--format', '{{.Names}}').strip():
            raise ArtifactRejected('temporary container removal is uncertain')

    def remove_volume(self, name):
        self.call('volume', 'rm', name)
        if name.encode() in self.check('volume', 'ls', '--format', '{{.Name}}').splitlines():
            raise ArtifactRejected('temporary output volume removal is uncertain')


def _mount(kind, source, target, *, read_only=True):
    source = str(source)
    if ',' in source or '\n' in source or '\r' in source:
        raise ArtifactRejected('invalid Docker mount source')
    options = ['type='+kind, 'source='+source, 'target='+target]
    if kind == 'volume':
        options.append('volume-nocopy')
    if read_only:
        options.append('readonly')
    return ','.join(options)


def _validate_mounts(container, expected):
    host = container['HostConfig']
    actual = {m['Destination']: (m['Type'], m['RW']) for m in container['Mounts']}
    if (host['NetworkMode'] != 'none' or not host['ReadonlyRootfs'] or host.get('PortBindings')
            or actual != expected or len(actual) != len(container['Mounts'])):
        raise ArtifactRejected('container isolation does not match the build contract')


def capture_generated(docker, *, source, policy, build_image, collector_image, command, prefix, timeout=120):
    """Return a canonical archive from an isolated build that can write only its output volume."""
    from dataclasses import asdict

    if (not policy.enabled or not isinstance(command, (list, tuple)) or not command
            or any(not isinstance(part, str) or not part or '\0' in part for part in command)
            or not re.fullmatch(r'[A-Za-z0-9_-]+', prefix) or policy.runtime_paths != (prefix+'/',)
            or type(timeout) is not int or not 1 <= timeout <= 900):
        raise ArtifactRejected('generated runtime requires a trusted command and one output directory')
    source = Path(source).resolve(strict=True)
    output_dir = source/prefix
    output_dir.mkdir(exist_ok=False)
    docker.image(build_image)
    docker.image(collector_image)
    identity = 'fde-generated-'+uuid4().hex
    writer, reader, volume = identity+'-build', identity+'-collector', identity+'-output'
    app = Path(__file__).resolve().parent
    try:
        size = policy.maximum_bundle_bytes
        docker.check('volume', 'create', '--driver', 'local', '--opt', 'type=tmpfs', '--opt', 'device=tmpfs',
                     '--opt', f'o=size={size},uid=10002,gid=10002,mode=0770,nodev,nosuid,noexec', volume)
        volume_info = json.loads(docker.check('volume', 'inspect', volume))[0]
        if volume_info['Driver'] != 'local' or volume_info['Options'].get('type') != 'tmpfs':
            raise ArtifactRejected('bounded memory-backed output volume required')
        docker.check('run', '-d', '--name', reader, *_CONTAINER, '--memory=256m', '--cpus=0.5',
                     '--mount', _mount('volume', volume, '/runtime'), '--mount', _mount('bind', app, '/code/app'),
                     '--env=PYTHONPATH=/code', '--env=PYTHONDONTWRITEBYTECODE=1',
                     '--entrypoint=python', collector_image, '-c', f'import time; time.sleep({timeout+120})')
        reader_info = json.loads(docker.check('inspect', reader))[0]
        _validate_mounts(reader_info, {'/runtime':('volume', False), '/code/app':('bind', False)})
        target = '/workspace/source/' + prefix
        docker.check('create', '--name', writer, *_CONTAINER, '--memory=3g', '--memory-swap=3g', '--cpus=1',
                     '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777',
                     '--mount', _mount('bind', source, '/workspace/source'),
                     '--mount', _mount('volume', volume, target, read_only=False),
                     '--workdir=/workspace/source', '--env=HOME=/tmp', '--env=PYTHONDONTWRITEBYTECODE=1',
                     '--env=PATH=/workspace/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                     '--env=NODE_PATH=/workspace/node_modules', '--env=NODE_OPTIONS=--max-old-space-size=2048',
                     '--entrypoint='+command[0], build_image, *command[1:])
        writer_info = json.loads(docker.check('inspect', writer))[0]
        _validate_mounts(writer_info, {'/workspace/source':('bind', False), target:('volume', True)})
        started = time.monotonic()
        code, stdout, stderr = docker.call('start', '--attach', writer, timeout=timeout)
        duration_ms = int((time.monotonic()-started)*1000)
        state = json.loads(docker.check('inspect', '--format', '{{json .State}}', writer))
        if code != 0 or state['Status'] != 'exited' or state['ExitCode'] != 0 or state['OOMKilled'] or state['Error']:
            raise ArtifactRejected('isolated build did not finish successfully')
        docker.remove_container(writer)
        bundle = docker.check('exec', reader, 'python', '-c', _COLLECT, json.dumps(asdict(policy)), prefix,
                              limit=policy.maximum_bundle_bytes, timeout=45)
        files = read_runtime(bundle, policy=policy)
    finally:
        try:
            docker.remove_container(writer)
        finally:
            try:
                docker.remove_container(reader)
            finally:
                docker.remove_volume(volume)
    return bundle, files, {
        'exit_code': code, 'elapsed_ms': duration_ms, 'network': 'none',
        'build_image': build_image, 'collector_image': collector_image, 'command': list(command),
        'output_memory_limit': size, 'writer_removed_before_capture': True, 'temporary_resources_removed': True,
        'stdout_sha256': hashlib.sha256(stdout).hexdigest(), 'stderr_sha256': hashlib.sha256(stderr).hexdigest(),
    }
