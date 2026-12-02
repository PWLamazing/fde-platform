"""Trusted host adapter for a single static staging service."""
from dataclasses import asdict, dataclass
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time
from uuid import UUID, uuid4

from .execution_supervisor import OutputLimit
from .generated_runtime import _CONTAINER
from .release_artifact import ArtifactRejected
from .release_transaction import ReleaseFrozen, ReleaseOutcomeUnknown, run_release
from .runtime_archive import read_runtime


_RUNTIME = '/opt/fde-site'
_SERVER = Path(__file__).resolve().parents[1] / 'deploy' / 'static_site_server.py'
_AUDIT = """
import hashlib
import json
from pathlib import Path
import sys

expected = json.load(sys.stdin)
root = Path('/opt/fde-site')
site = root/'site'/expected['version']['url_prefix'].strip('/')
files = {}
for path in site.rglob('*'):
    if path.is_symlink():
        raise SystemExit('unexpected static image link')
    if path.is_file():
        with path.open('rb') as stream:
            files[path.relative_to(site).as_posix()] = hashlib.sha256(stream.read(16777217)).hexdigest()
if (files != expected['files'] or json.loads((root/'version.json').read_bytes()) != expected['version']
        or hashlib.sha256((root/'serve.py').read_bytes()).hexdigest() != expected['server_sha256']):
    raise SystemExit('static image differs from the verified bundle')
"""
_PROBE = """
import hashlib
import json
import sys
import urllib.request

with urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2) as response:
    health = json.loads(response.read(4097))
with urllib.request.urlopen('http://127.0.0.1:8080/version', timeout=2) as response:
    version = json.loads(response.read(4097))
with urllib.request.urlopen('http://127.0.0.1:8080'+sys.argv[1]+'index.html', timeout=2) as response:
    entry = hashlib.sha256(response.read(16777217)).hexdigest()
print(json.dumps({'health':health,'version':version,'index_sha256':entry}))
"""


def _sha(value):
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class StaticImage:
    image_id: str
    revision: str
    bundle_sha256: str
    index_sha256: str
    url_prefix: str

    def __post_init__(self):
        if not (re.fullmatch(r'sha256:[a-f0-9]{64}', self.image_id)
                and re.fullmatch(r'[a-f0-9]{40}', self.revision)
                and all(re.fullmatch(r'[a-f0-9]{64}', value) for value in (self.bundle_sha256,self.index_sha256))
                and re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*', self.url_prefix)):
            raise ArtifactRejected('invalid pinned static image')

    @property
    def version(self):
        return {'revision':self.revision,'bundle_sha256':self.bundle_sha256,'url_prefix':self.url_prefix}


def seal_static_image(docker, *, bundle, policy, runtime_prefix, url_prefix, revision, base_image):
    """Place verified runtime bytes in a pinned server image without executing them."""
    if (not re.fullmatch(r'[A-Za-z0-9_-]+', runtime_prefix) or policy.runtime_paths != (runtime_prefix+'/',)
            or not re.fullmatch(r'[a-f0-9]{40}',revision) or not re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*',url_prefix)):
        raise ArtifactRejected('static artifact requires a pinned revision and output scope')
    files = read_runtime(bundle, policy=policy)
    index = files.get(runtime_prefix+'/index.html')
    if not index:
        raise ArtifactRejected('static artifact is missing its entry page')
    docker.image(base_image)
    version = {'revision':revision,'bundle_sha256':_sha(bundle),'url_prefix':url_prefix}
    name = 'fde-static-image-'+uuid4().hex
    try:
        with TemporaryDirectory(prefix='fde-static-image-') as temp:
            root = Path(temp)
            site = root/'site'/url_prefix.strip('/')
            site.mkdir(parents=True)
            shutil.copyfile(_SERVER, root/'serve.py')
            (root/'version.json').write_text(json.dumps(version),encoding='utf-8')
            for path, data in files.items():
                destination = site.joinpath(*path.split('/')[1:])
                destination.parent.mkdir(parents=True,exist_ok=True)
                with destination.open('xb') as stream:
                    stream.write(data)
            docker.check('create','--pull=never','--name',name,'--network=none',base_image,'python','-c','pass')
            docker.check('cp',str(root),name+':'+_RUNTIME,timeout=60)
            image = docker.check('commit','--change','USER 10002:10002',
                                 '--change','ENTRYPOINT ["python","/opt/fde-site/serve.py"]','--change','CMD []',
                                 '--change','LABEL org.opencontainers.image.revision='+revision,
                                 '--change','LABEL org.fde.bundle.sha256='+version['bundle_sha256'],name,timeout=60).decode().strip()
    finally:
        docker.remove_container(name)
    docker.image(image)
    audit = {'files':{path.split('/',1)[1]:_sha(data) for path,data in files.items()},
             'version':version,'server_sha256':_sha(_SERVER.read_bytes())}
    auditor = name+'-audit'
    try:
        try:
            docker.check('run','--rm','-i','--name',auditor,*_CONTAINER,'--memory=128m','--cpus=0.5',
                         '--entrypoint=python',image,'-c',_AUDIT,data=json.dumps(audit).encode(),timeout=45)
        finally:
            docker.remove_container(auditor)
    except Exception:
        docker.check('image','rm',image)
        raise
    return StaticImage(image,revision,version['bundle_sha256'],_sha(index),url_prefix)


class StaticTarget:
    def __init__(self, docker, *, policy, directory, loopback_port=None, readiness_seconds=12):
        if (not policy.enabled or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}',policy.environment)
                or loopback_port is not None and (type(loopback_port) is not int or not 1024 <= loopback_port <= 65535)
                or type(readiness_seconds) is not int or not 1 <= readiness_seconds <= 120):
            raise ArtifactRejected('explicit enabled static staging target required')
        self.docker, self.policy = docker, policy
        self.directory = Path(directory).resolve(strict=True)
        self.compose_path = self.directory/'compose.json'
        self.project = f'fde-static-p{policy.project_id}-{policy.environment}'
        self.port, self.readiness_seconds = loopback_port, readiness_seconds

    def compose_bytes(self, image):
        service = {
            'image':image.image_id,'container_name':self.project,'user':'10002:10002','read_only':True,
            'cap_drop':['ALL'],'security_opt':['no-new-privileges:true'],'pids_limit':64,
            'mem_limit':'128m','cpus':0.5,'pull_policy':'never','logging':{'driver':'none'},
        }
        if self.port is None:
            service['network_mode'] = 'none'
        else:
            service['ports'] = [f'127.0.0.1:{self.port}:8080']
        return (json.dumps({'services':{'site':service}},sort_keys=True,separators=(',', ':'))+'\n').encode()

    def _inspect(self, name):
        return json.loads(self.docker.check('inspect',name))[0]

    def _probe(self, name, image):
        data = json.loads(self.docker.check('exec',name,'python','-c',_PROBE,image.url_prefix,timeout=8))
        return data == {'health':{'status':'ok'},'version':image.version,'index_sha256':image.index_sha256}

    def _probe_loopback(self, image):
        connection = HTTPConnection('127.0.0.1', self.port, timeout=2)
        try:
            data = []
            for path, limit in (('/health', 4096), ('/version', 4096),
                                (image.url_prefix+'index.html', self.policy.maximum_file_bytes)):
                connection.request('GET', path)
                with connection.getresponse() as response:
                    content = response.read(limit + 1)
                    if response.status != 200 or len(content) > limit:
                        return False
                    data.append(content)
            health, version, entry = data
            return (json.loads(health) == {'status': 'ok'} and json.loads(version) == image.version
                    and _sha(entry) == image.index_sha256)
        finally:
            connection.close()

    def _ready(self, name, image, *, active):
        deadline = time.monotonic()+self.readiness_seconds
        while time.monotonic() < deadline:
            try:
                container = self._inspect(name)
                host, cfg = container['HostConfig'], container['Config']
                ports = {'8080/tcp':[{'HostIp':'127.0.0.1','HostPort':str(self.port)}]} if active and self.port else {}
                expected_network = self.project+'_default' if ports else 'none'
                if (container['Image']==image.image_id and container['State']['Running']
                        and cfg['User']=='10002:10002' and host['ReadonlyRootfs'] and not container['Mounts']
                        and (host['PortBindings'] or {})==ports and host['NetworkMode']==expected_network
                        and host['CapDrop']==['ALL'] and 'no-new-privileges:true' in host['SecurityOpt']
                        and (not active or self._owned(container)) and self._probe(name,image)
                        and (not ports or self._probe_loopback(image))):
                    return True
            except (ArtifactRejected, OSError, KeyError, ValueError, HTTPException, OutputLimit, TimeoutError):
                pass
            time.sleep(0.25)
        return False

    def _owned(self, container):
        labels = container['Config']['Labels']
        return (labels.get('com.docker.compose.project')==self.project
                and labels.get('com.docker.compose.service')=='site')

    def canary(self, image):
        name = self.project+'-canary-'+uuid4().hex[:12]
        try:
            self.docker.check('run','-d','--name',name,*_CONTAINER,'--memory=128m','--cpus=0.5',image.image_id)
            return self._ready(name,image,active=False)
        finally:
            self.docker.remove_container(name)

    def _install(self, data, *, allowed_images, allowed_configs):
        active = self._inspect(self.project)
        if (not self._owned(active) or active['Image'] not in allowed_images
                or self.compose_path.read_bytes() not in allowed_configs):
            raise ReleaseFrozen('active container or configuration differs')
        next_path = self.compose_path.with_name('compose.next')
        with next_path.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        next_path.replace(self.compose_path)
        try:
            self.docker.check('compose','--project-name',self.project,'--file',str(self.compose_path),
                              'up','-d','--no-deps','--pull','never','site',timeout=60)
        except (ArtifactRejected, OSError, TimeoutError, OutputLimit) as exc:
            raise ReleaseOutcomeUnknown('Compose mutation needs read-only reconciliation') from exc

    def apply(self, request_bytes, *, previous, candidate, authorize):
        """Use current externally verified approval as the mandatory authorization callback."""
        if not isinstance(request_bytes, bytes) or not 0 < len(request_bytes) <= 65536:
            raise ArtifactRejected('bounded release request required')
        request = json.loads(request_bytes)
        request_id = str(UUID(request['request_id']))
        before, after = self.compose_bytes(previous), self.compose_bytes(candidate)
        expected = {'schema':2,'request_id':request_id,'project_id':self.policy.project_id,
                    'repository':self.policy.repository,'environment':self.policy.environment,
                    'previous_revision':previous.revision,'previous_image_id':previous.image_id,
                    'merged_sha':candidate.revision,'image_id':candidate.image_id,
                    'bundle_sha256':candidate.bundle_sha256,'compose_before_sha256':_sha(before)}
        if (any(request.get(k)!=v or type(request[k]) is not type(v) for k,v in expected.items())
                or previous==candidate or previous.url_prefix!=candidate.url_prefix):
            raise ArtifactRejected('release request does not match the pinned staging target')
        directory = self.directory/'requests'/request_id
        directory.mkdir(parents=True,exist_ok=True)
        binding = (_sha(request_bytes)+'\n'+_sha(after)+'\n').encode()
        intent = directory/'binding.sha256'
        try:
            with intent.open('xb') as stream:
                stream.write(binding)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if intent.read_bytes()!=binding:
                raise ReleaseFrozen('existing release request has different bindings') from None

        def ready(image, compose):
            return self.compose_path.read_bytes()==compose and self._ready(self.project,image,active=True)

        def require_current():
            authorize()
            if not ready(previous,before):
                raise ArtifactRejected('active staging image or Compose configuration differs')
            if not self.canary(candidate):
                raise ArtifactRejected('candidate failed its separate canary check')
            authorize()

        def rollback():
            if not ready(previous,before):
                self._install(before,allowed_images=(previous.image_id,candidate.image_id),allowed_configs=(before,after))
            return ready(previous,before)

        def activate():
            self._install(after,allowed_images=(previous.image_id,),allowed_configs=(before,))

        return run_release(directory,self.directory/'release.lock',authorize=require_current,
                           activate=activate,verify=lambda:ready(candidate,after),rollback=rollback)


def apply_verified_static_release(target, request_bytes, *, previous, candidate, pins, read_live_evidence,
                                  review, bundle, manifest, source, report):
    """Compose the staged transaction with fresh platform and Jenkins observations."""
    from .delivery_evidence import verify_release_inputs

    def authorize():
        proof, approval = read_live_evidence()
        verify_release_inputs(request_bytes, policy=target.policy, pins=pins, proof=proof,
                              approval_observation=approval,
                              review=review, bundle=bundle, manifest=manifest, source=source, report=report)

    return target.apply(request_bytes,previous=previous,candidate=candidate,authorize=authorize)
