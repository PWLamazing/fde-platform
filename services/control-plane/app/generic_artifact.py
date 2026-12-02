"""Bounded generic runtime tar verification from authenticated pinned CI bytes."""
import hashlib
import json
import re
from uuid import UUID

from .delivery_policy import DeliveryPolicy
from .release_artifact import ArtifactRejected
from .patch_validation import canonical_path
from .runtime_archive import read_runtime, runtime_records


def _scope(policy, mr_iid, merged_sha, source_head_sha, merged_tree):
    return {'project_id': policy.project_id, 'repository': policy.repository,
            'default_branch': policy.default_branch, 'delivery_policy_digest': policy.digest,
            'mr_iid': mr_iid, 'merged_sha': merged_sha, 'source_head_sha': source_head_sha,
            'merged_tree': merged_tree}


def build_runtime_evidence(bundle, report, *, policy, mr_iid, merged_sha, source_head_sha,
                           merged_tree, request_id, build_number, approved_file_hashes):
    """Create source and artifact manifests after trusted merged-source and CI capture."""
    if not isinstance(report, bytes) or not 0 < len(report) <= 1024*1024:
        raise ArtifactRejected('bounded CI report required')
    try:
        if str(UUID(request_id)) != request_id:
            raise ArtifactRejected('canonical release request identity required')
        if not isinstance(approved_file_hashes, dict) or not approved_file_hashes:
            raise ArtifactRejected('approved source snapshot required')
        content = read_runtime(bundle, policy=policy)
        scope = _scope(policy, mr_iid, merged_sha, source_head_sha, merged_tree)
        source = {**scope, 'runtime_paths': list(policy.runtime_paths),
                  'files': [{'path': path, 'sha256': digest}
                            for path, digest in sorted(approved_file_hashes.items())]}
        source_bytes = json.dumps(source, sort_keys=True, separators=(',', ':')).encode()
        manifest = {**scope, 'schema': 2, 'format': 'verified-runtime-tar', 'request_id': request_id,
                    'job': policy.validation_job, 'build_number': build_number,
                    'bundle_sha256': hashlib.sha256(bundle).hexdigest(),
                    'source_manifest_sha256': hashlib.sha256(source_bytes).hexdigest(),
                    'test_report_sha256': hashlib.sha256(report).hexdigest(),
                    'files': runtime_records(content)}
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
        verify_generic_bundle(
            bundle, manifest_bytes, source_bytes, report, policy=policy, merged_sha=merged_sha,
            source_head_sha=source_head_sha, merged_tree=merged_tree, request_id=request_id,
            job=policy.validation_job, build_number=build_number, mr_iid=mr_iid,
            approved_file_hashes=approved_file_hashes,
            expected_manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        )
        return manifest_bytes, source_bytes
    except ArtifactRejected:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise ArtifactRejected('invalid build evidence input') from exc


def verify_generic_bundle(bundle,manifest_bytes,source_bytes,report,*,policy,merged_sha,
        source_head_sha,merged_tree,request_id,job,build_number,mr_iid,
        approved_file_hashes,expected_manifest_sha256):
    """Pin compiled assets to trusted CI manifest and source to reviewed Git.

    Manifest digest must come from the protected release request/CI capture,
    never from the candidate. Returns in-memory verified files, never extracts.
    """
    def require(ok,why):
        if not ok: raise ArtifactRejected(why)
    def sha(value): return hashlib.sha256(value).hexdigest()
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result: raise ArtifactRejected('duplicate artifact JSON key')
            result[key]=value
        return result
    try:
        require(isinstance(policy,DeliveryPolicy) and policy.enabled,'unregistered or read-only delivery project')
        for value,limit in ((bundle,policy.maximum_bundle_bytes),(manifest_bytes,2*1024*1024),
                            (source_bytes,2*1024*1024),(report,1024*1024)):
            require(isinstance(value,bytes) and 0<len(value)<=limit,'artifact byte bound')
        require(isinstance(expected_manifest_sha256,str) and re.fullmatch('[0-9a-f]{64}',expected_manifest_sha256)
                and sha(manifest_bytes)==expected_manifest_sha256,'trusted manifest digest missing or changed')
        manifest=json.loads(manifest_bytes,object_pairs_hook=unique)
        source=json.loads(source_bytes,object_pairs_hook=unique)
        require(manifest['schema']==2 and type(manifest['schema']) is int
                and manifest['format']=='verified-runtime-tar','generic runtime format')
        identity = _scope(policy, mr_iid, merged_sha, source_head_sha, merged_tree)
        require(type(mr_iid) is int and mr_iid>0 and type(build_number) is int and build_number>0,'pinned MR/build required')
        for value in (merged_sha,source_head_sha,merged_tree):
            require(isinstance(value,str) and re.fullmatch('[0-9a-f]{40}',value),'pinned Git identity required')
        for document in (manifest,source):
            for key,value in identity.items():
                require(document[key]==value and type(document[key]) is type(value),'artifact scope '+key)
        require(manifest['job']==job==policy.validation_job and manifest['request_id']==request_id
                and type(manifest['build_number']) is int and manifest['build_number']==build_number,'artifact CI binding')
        require(manifest['bundle_sha256']==sha(bundle) and manifest['source_manifest_sha256']==sha(source_bytes)
                and manifest['test_report_sha256']==sha(report),'artifact content digests')
        require(isinstance(approved_file_hashes,dict) and bool(approved_file_hashes),
                'approved source snapshot is required')
        for path, file_digest in approved_file_hashes.items():
            require(canonical_path(path)==path and isinstance(file_digest,str)
                    and re.fullmatch('[0-9a-f]{64}',file_digest),'invalid source pin')
        source_files={f['path']:f['sha256'] for f in source['files']}
        require(len(source_files)==len(source['files']) and source_files==approved_file_hashes,'reviewed source drift')
        require(source['runtime_paths']==list(policy.runtime_paths),'runtime scope changed')
        content = read_runtime(bundle, policy=policy)
        files = manifest['files']
        require(isinstance(files,list) and len(files)==len(content),'runtime file count')
        for expected, actual in zip(files, runtime_records(content)):
            require(type(expected['bytes']) is int and all(expected[k]==value for k,value in actual.items()),
                    'runtime file manifest')
        return content
    except ArtifactRejected: raise
    except (KeyError,TypeError,ValueError,OSError) as exc:
        raise ArtifactRejected('malformed generic runtime artifact') from exc
