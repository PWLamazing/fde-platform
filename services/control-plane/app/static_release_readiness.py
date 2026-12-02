"""Read-only verification of the registered static staging handoff."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sys

from .delivery_evidence import read_bounded
from .delivery_policy import DeliveryPolicy
from .generated_runtime import Docker
from .generic_delivery import _unique_fields
from .release_artifact import ArtifactRejected
from .static_release import StaticImage, StaticTarget


def readiness(runtime, environment, review, pins, docker):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}', environment):
        raise ArtifactRejected('explicit registered staging environment required')
    expected = {'project_id': pins['project_id'], 'project': pins['project'],
                'target_branch': pins['target_branch'], 'config_version': pins['config_version'],
                'action_id': pins['request_id'], 'mr_iid': pins['mr_iid'],
                'source_head_sha': pins['head_sha']}
    if (review['status'] not in ('awaiting-human-review', 'awaiting-human-merge', 'merged-review-verified')
            or any(type(review.get(key)) is not type(value) or review[key] != value
                   for key, value in expected.items())
            or type(pins['project_id']) is not int or pins['project_id'] <= 0):
        raise ArtifactRejected('current GitLab review and P3 delivery pins differ')

    root = (runtime / 'staging-targets').resolve(strict=True)
    directory = root / f"p{pins['project_id']}-{environment}"
    if directory.resolve(strict=True) != directory:
        raise ArtifactRejected('staging target escaped its registry')
    policy_path = directory / 'delivery-policy.json'
    target_path = directory / 'target.json'
    for path in (policy_path, target_path, directory / 'compose.json'):
        if path.resolve(strict=True) != path:
            raise ArtifactRejected('linked staging registration files are forbidden')
    raw_policy = read_bounded(policy_path, 65536)
    raw_target = read_bounded(target_path, 65536)
    config = json.loads(raw_target, object_pairs_hook=_unique_fields)
    fields = json.loads(raw_policy, object_pairs_hook=_unique_fields)
    policy = DeliveryPolicy(**{**fields, 'runtime_paths': tuple(fields['runtime_paths'])})
    scope = {'project_id': pins['project_id'], 'repository': pins['project'], 'environment': environment}
    if (not policy.enabled or any(type(config.get(key)) is not type(value) or config[key] != value
                                  or getattr(policy, key) != value for key, value in scope.items())
            or policy.default_branch != pins['target_branch'] or policy.config_revision != pins['config_version']
            or len(policy.runtime_paths) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]+/', policy.runtime_paths[0])):
        raise ArtifactRejected('registered staging policy does not match the current task')

    previous = StaticImage(**config['previous'])
    target = StaticTarget(docker, policy=policy, directory=directory, loopback_port=config['loopback_port'])
    if ((directory / 'release.lock').exists()
            or read_bounded(target.compose_path, 65536) != target.compose_bytes(previous)):
        raise ArtifactRejected('staging target is locked or its baseline configuration differs')
    build_image = docker.image(pins['image_digest'])
    collector_image = docker.image(config['base_image'])
    if not target._ready(target.project, previous, active=True):
        raise ArtifactRejected('registered staging baseline is not healthy')

    return {'status': review['status'], **scope, 'mr_iid': review['mr_iid'],
            'reviewer': review['reviewer_username'], 'source_head_sha': review['source_head_sha'],
            'target_branch': policy.default_branch, 'config_revision': policy.config_revision,
            'approver': policy.approver, 'delivery_policy': str(policy_path),
            'delivery_policy_sha256': sha256(raw_policy).hexdigest(), 'target_config': str(target_path),
            'target_config_sha256': sha256(raw_target).hexdigest(), 'build_image': build_image,
            'collector_image': collector_image, 'baseline_revision': previous.revision,
            'baseline_image': previous.image_id, 'baseline_kind': config['baseline_kind'],
            'baseline_verified': True, 'jenkins_queued': False, 'deployment_triggered': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', required=True, type=Path)
    parser.add_argument('--environment', required=True)
    args = parser.parse_args()
    data = json.load(sys.stdin, object_pairs_hook=_unique_fields)
    try:
        result = readiness(args.runtime, args.environment, data['review'], data['pins'], Docker(shutil.which('docker')))
    except (ArtifactRejected, OSError, KeyError, TypeError, ValueError):
        print('Registered staging readiness check was rejected.', file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
