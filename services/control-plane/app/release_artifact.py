"""Bounded runtime bundle validation; never extracts paths or deploys anything."""
import hashlib
import io
import json
import tarfile


class ArtifactRejected(ValueError):
    pass


def verify_bundle(bundle, manifest, source_bytes, report, *, merged_sha,
                  request_id, job, build_number, approved_file_hashes, mr_iid=1,
                  delivery_policy=None,expected_manifest_sha256=None,source_head_sha=None,merged_tree=None):
    """Require host-pinned identity/digests and the two approved runtime files.

    Caller must obtain CI files from authenticated fixed job reads and separately
    verify its trusted pipeline. SHA comparisons provide integrity, not signatures.
    Returns safe in-memory bytes; no tar extraction is permitted.
    """
    if delivery_policy is not None:
        from .generic_artifact import verify_generic_bundle
        return verify_generic_bundle(bundle,manifest,source_bytes,report,policy=delivery_policy,
            merged_sha=merged_sha,source_head_sha=source_head_sha,merged_tree=merged_tree,
            request_id=request_id,job=job,build_number=build_number,mr_iid=mr_iid,
            approved_file_hashes=approved_file_hashes,expected_manifest_sha256=expected_manifest_sha256)
    def require(ok, why):
        if not ok:
            raise ArtifactRejected(why)

    require(type(bundle) is bytes and 0 < len(bundle) <= 262144, 'bundle size')
    require(type(source_bytes) is bytes and len(source_bytes) <= 65536, 'source size')
    require(type(report) is bytes and len(report) <= 65536, 'report size')
    try:
        source=json.loads(source_bytes)
        require(manifest['schema']==1 and manifest['format']=='verified-runtime-source-tar', 'format')
        require(type(mr_iid) is int and mr_iid>0 and manifest['project_id']==2
                and type(manifest['mr_iid']) is int and manifest['mr_iid']==mr_iid, 'project/MR')
        require(source['project_id']==2 and type(source['mr_iid']) is int
                and source['mr_iid']==mr_iid, 'source project/MR')
        require(manifest['merged_sha']==merged_sha==source['merged_sha'], 'merged SHA')
        require(manifest['source_head_sha']==source['source_head_sha'], 'source head')
        require(manifest['merged_tree']==source['merged_tree'], 'tree')
        require(manifest['request_id']==request_id and manifest['job']==job, 'request or job')
        require(type(manifest['build_number']) is int and manifest['build_number']==build_number, 'build')
        require(hashlib.sha256(bundle).hexdigest()==manifest['bundle_sha256'], 'bundle digest')
        require(hashlib.sha256(source_bytes).hexdigest()==manifest['source_manifest_sha256'], 'source digest')
        require(hashlib.sha256(report).hexdigest()==manifest['test_report_sha256'], 'test digest')
        source_files={f['path']:f['sha256'] for f in source['files']}
        require(len(source_files)==len(source['files']) and source_files==approved_file_hashes, 'approved source drift')
        expected=['Dockerfile','src/app.py']
        require(source['runtime_paths']==expected, 'runtime allowlist')
        files=manifest['files']
        require([f['path'] for f in files]==expected, 'bundle manifest paths')
        content={}
        with tarfile.open(fileobj=io.BytesIO(bundle),mode='r:') as archive:
            # A small archive bound limits iteration even for adversarial headers.
            members=archive.getmembers()
            require([m.name for m in members]==expected, 'archive paths/duplicates')
            for member,record in zip(members,files):
                require(member.isfile() and member.type==tarfile.REGTYPE and not member.pax_headers, 'archive type')
                require(0 < member.size <= 131072 and member.size==record['bytes'], 'file size')
                require(member.mode==0o444 and member.uid==member.gid==member.mtime==0, 'archive metadata')
                stream=archive.extractfile(member)
                require(stream is not None,'file unreadable')
                with stream:
                    data=stream.read(131073)
                require(len(data)==member.size, 'file bytes')
                digest=hashlib.sha256(data).hexdigest()
                require(digest==record['sha256']==approved_file_hashes[member.name], 'file content')
                content[member.name]=data
        return content
    except ArtifactRejected:
        raise
    except (KeyError, TypeError, ValueError, OSError, tarfile.TarError) as exc:
        raise ArtifactRejected('malformed artifact') from exc
