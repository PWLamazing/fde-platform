"""Prepare a static staging approval from fresh merge and Jenkins evidence."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from uuid import UUID

from .delivery_evidence import read_bounded, render_pinned_approval, require_merged_review
from .delivery_policy import DeliveryPolicy
from .generated_runtime import Docker
from .generic_artifact import verify_generic_bundle
from .generic_delivery import _unique_fields
from .release_gate import ReleaseDenied
from .static_release import StaticImage, StaticTarget, seal_static_image


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path, limit=65536):
    return json.loads(read_bounded(path, limit), object_pairs_hook=_unique_fields)


def require_fields(document, expected, reason):
    if any(type(document.get(key)) is not type(value) or document[key] != value
           for key, value in expected.items()):
        raise ReleaseDenied(reason)


def require_fresh(stamp, now):
    observed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if observed.tzinfo is None or not 0 <= (now - observed).total_seconds() <= 300:
        raise ReleaseDenied('platform observation expired')


def read_merged_artifact(directory, archive, review, now):
    intent = read_json(directory / 'jenkins-intent.json')
    spec = read_json(directory / 'build-input.json')
    config = spec['policy']
    policy = DeliveryPolicy(**{**config, 'runtime_paths': tuple(config['runtime_paths'])})
    job = f"fde-merge-p{policy.project_id}-mr{review['mr_iid']}-{review['merged_sha']}"
    request_id = spec['request_id']
    if (not policy.enabled or str(UUID(request_id)) != request_id
            or policy.validation_job != job or type(spec['queue_id']) is not int or spec['queue_id'] <= 0
            or not re.fullmatch('[0-9a-f]{64}', intent['pipeline_sha256'])):
        raise ReleaseDenied('valid merged build identity required')
    scope = {'job': job, 'request_id': request_id, 'merged_sha': review['merged_sha']}
    require_fields(intent, {**scope, 'review_sha256': spec['review_sha256']}, 'merged intent differs')
    require_fields(spec, {**scope, 'build_number': 1, 'action_id': review['action_id'],
                         'mr_iid': review['mr_iid'], 'merged_tree': review['merged_tree']}, 'merged build differs')
    require_fresh(archive['observed_at'], now)
    require_fields(archive, {
        'job': job, 'status': 'archive-observed', 'build_number': 1, 'latest_build_number': 1,
        'queue_id': spec['queue_id'], 'result': 'SUCCESS', 'building': False, 'disabled': True,
        'job_in_queue': False, 'pipeline_sha256': intent['pipeline_sha256'],
        'executed_pipeline_sha256': intent['pipeline_sha256'],
    }, 'live Jenkins archive or pipeline differs')
    limits = {'release.tar': policy.maximum_bundle_bytes, 'artifact-manifest.json': 2 * 1024 * 1024,
              'source-manifest.json': 2 * 1024 * 1024, 'build-report.json': 1024 * 1024, 'tested-sha.txt': 41}
    payloads = {}
    if set(archive['files']) != set(limits):
        raise ReleaseDenied('unexpected Jenkins archive files')
    for name, limit in limits.items():
        data = read_bounded(directory / 'results' / name, limit)
        require_fields(archive['files'][name], {'bytes': len(data), 'sha256': sha(data)}, 'Jenkins archive bytes differ')
        payloads[name] = data
    if payloads['tested-sha.txt'] != (review['merged_sha'] + '\n').encode('ascii'):
        raise ReleaseDenied('archived tested commit differs')
    report = json.loads(payloads['build-report.json'], object_pairs_hook=_unique_fields)
    require_fields(report, {
        **scope, 'schema': 2, 'project_id': policy.project_id, 'repository': policy.repository,
        'queue_id': spec['queue_id'], 'build_number': 1, 'review_sha256': spec['review_sha256'],
        'merged_tree': review['merged_tree'],
    }, 'archived build report differs')
    source = json.loads(payloads['source-manifest.json'], object_pairs_hook=_unique_fields)
    source_hashes = {row['path']: row['sha256'] for row in source['files']}
    manifest_hash = sha(payloads['artifact-manifest.json'])
    verify_generic_bundle(
        payloads['release.tar'], payloads['artifact-manifest.json'], payloads['source-manifest.json'],
        payloads['build-report.json'], policy=policy, merged_sha=review['merged_sha'],
        source_head_sha=review['source_head_sha'], merged_tree=review['merged_tree'], request_id=request_id,
        job=job, build_number=1, mr_iid=review['mr_iid'], approved_file_hashes=source_hashes,
        expected_manifest_sha256=manifest_hash,
    )
    return policy, spec, payloads['release.tar'], source_hashes, manifest_hash


def write_new(path, data):
    with path.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def prepare(directory, target_config, live, archive, docker):
    now = datetime.now(timezone.utc)
    require_fresh(live['gitlab_observed_at'], now)
    review_bytes = read_bounded(directory / 'review.json', 65536)
    review = json.loads(review_bytes, object_pairs_hook=_unique_fields)
    require_fields(live, {key: value for key, value in review.items() if key != 'gitlab_observed_at'},
                   'fresh GitLab review differs from the build review')
    policy, spec, bundle, source_hashes, manifest_hash = read_merged_artifact(directory, archive, review, now)
    if sha(review_bytes) != spec['review_sha256']:
        raise ReleaseDenied('review bytes differ from the archived build')
    pins = {'mr_iid': review['mr_iid'], 'approval_build_number': 1, 'request_id': spec['request_id'],
            'review_action_id': review['action_id'], 'reviewer_id': review['reviewer_id'],
            'review_config_version': review['config_version'], 'merged_tree': review['merged_tree'],
            'approved_source_hashes': source_hashes}
    scope = {'project_id': policy.project_id, 'repository': policy.repository, 'environment': policy.environment}
    config_bytes = read_bounded(target_config, 65536)
    config = json.loads(config_bytes, object_pairs_hook=_unique_fields)
    require_fields(config, scope, 'trusted staging configuration differs')
    previous = StaticImage(**config['previous'])
    target = StaticTarget(docker, policy=policy, directory=target_config.parent, loopback_port=config['loopback_port'])
    compose = target.compose_bytes(previous)
    if (len(policy.runtime_paths) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]+/', policy.runtime_paths[0])
            or previous.revision == review['merged_sha'] or (target.directory / 'release.lock').exists()
            or target.compose_path.read_bytes() != compose or not target._ready(target.project, previous, active=True)):
        raise ReleaseDenied('healthy distinct staging baseline required')
    request = {
        **scope, 'schema': 2, 'default_branch': policy.default_branch, 'config_revision': policy.config_revision,
        'delivery_policy_digest': policy.digest, 'eligible_approver': policy.approver, 'approval_job': policy.approval_job,
        'validation_job': policy.validation_job, 'validation_build_number': 1, 'approval_build_number': 1,
        'mr_iid': pins['mr_iid'], 'request_id': pins['request_id'], 'created_at': now.isoformat(),
        'automatic_proceed': False, 'merged_sha': review['merged_sha'], 'source_head_sha': review['source_head_sha'],
        'previous_revision': previous.revision, 'previous_image_id': previous.image_id,
        'compose_before_sha256': sha(compose), 'bundle_sha256': sha(bundle), 'artifact_manifest_sha256': manifest_hash,
        'source_pipeline_sha256': archive['executed_pipeline_sha256'], 'code_review_receipt_sha256': sha(review_bytes),
    }
    require_merged_review(review_bytes, json_bytes(request), pins, policy)
    prepared = directory / 'approval'
    already_prepared = prepared.exists()
    if already_prepared:
        saved_request = read_json(prepared / 'request.json')
        request['created_at'] = saved_request['created_at']
        candidate = StaticImage(**read_json(prepared / 'candidate.json'))
        if (candidate.revision != request['merged_sha'] or candidate.bundle_sha256 != request['bundle_sha256']
                or candidate.url_prefix != previous.url_prefix):
            raise ReleaseDenied('prepared image does not match the approved artifact')
        docker.image(candidate.image_id)
    else:
        prepared.mkdir()
        candidate = seal_static_image(
            docker, bundle=bundle, policy=policy, runtime_prefix=policy.runtime_paths[0][:-1],
            url_prefix=previous.url_prefix, revision=review['merged_sha'], base_image=config['base_image'],
        )
        write_new(prepared / 'candidate.json', json_bytes(asdict(candidate)))
        if not target.canary(candidate):
            raise ReleaseDenied('candidate did not pass the isolated canary')
    request['image_id'] = candidate.image_id
    request_bytes = json_bytes(request)
    pipeline = render_pinned_approval(request_bytes, policy, pins).encode('utf-8')
    pins['approval_pipeline_sha256'] = sha(pipeline)
    result = {'status': 'approval-prepared', 'job': policy.approval_job, 'approver': policy.approver,
              'build_number': 1, 'request_id': pins['request_id'], 'request_sha256': sha(request_bytes),
              'pipeline_sha256': pins['approval_pipeline_sha256'], 'merged_sha': review['merged_sha'],
              'target_config_sha256': sha(config_bytes), 'target_config_path': str(target_config.resolve(strict=True)),
              'candidate_image_id': candidate.image_id, 'jenkins_queued': False, 'deployment_triggered': False}
    files = {'request.json': request_bytes, 'pins.json': json_bytes(pins), 'Jenkinsfile': pipeline,
             'preparation.json': json_bytes(result)}
    baseline_snapshot = prepared / 'target-before.json'
    if already_prepared and baseline_snapshot.exists():
        if read_bounded(baseline_snapshot, 65536) != config_bytes:
            raise ReleaseDenied('prepared staging baseline snapshot differs')
    elif not already_prepared:
        write_new(baseline_snapshot, config_bytes)
    for name, data in files.items():
        path = prepared / name
        if already_prepared:
            if read_bounded(path, len(data)) != data:
                raise ReleaseDenied('existing release preparation differs')
        else:
            write_new(path, data)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--target-config', type=Path, required=True)
    args = parser.parse_args()
    try:
        limit = 2 * 1024 * 1024
        raw = sys.stdin.buffer.read(limit + 1)
        if not 0 < len(raw) <= limit:
            raise ReleaseDenied('bounded platform observation required')
        observation = json.loads(raw, object_pairs_hook=_unique_fields)
        result = prepare(args.directory, args.target_config, observation['review'], observation['archive'],
                         Docker(shutil.which('docker')))
        print(json.dumps(result))
        return 0
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
        print('Static release preparation rejected: ' + type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
