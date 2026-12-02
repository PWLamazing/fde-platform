"""Read or apply a prepared static staging release using live platform evidence."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from uuid import UUID

from .delivery_evidence import read_bounded, verify_release_inputs
from .delivery_policy import DeliveryPolicy
from .execution_supervisor import OutputLimit, bounded_process
from .generated_runtime import Docker
from .generic_delivery import _unique_fields
from .release_artifact import ArtifactRejected
from .release_gate import ReleaseDenied
from .release_transaction import ReleaseFrozen
from .static_release import StaticImage, StaticTarget, apply_verified_static_release
from .static_release_preparation import json_bytes, read_json, read_merged_artifact, require_fields, require_fresh, sha, write_new


class PreparedStaticRelease:
    def __init__(self, directory, target_config, docker):
        self.directory = directory
        self.target_config = target_config.resolve(strict=True)
        self.docker = docker
        self.prepared = directory / 'approval'
        self.record = read_json(self.prepared / 'preparation.json')
        self.request_bytes = read_bounded(self.prepared / 'request.json', 65536)
        self.request = json.loads(self.request_bytes, object_pairs_hook=_unique_fields)
        self.pins = read_json(self.prepared / 'pins.json', 2 * 1024 * 1024)
        self.review_bytes = read_bounded(directory / 'review.json', 65536)
        self.review = json.loads(self.review_bytes, object_pairs_hook=_unique_fields)
        policy = read_json(directory / 'build-input.json')['policy']
        self.policy = DeliveryPolicy(**{**policy, 'runtime_paths': tuple(policy['runtime_paths'])})
        self.candidate = StaticImage(**read_json(self.prepared / 'candidate.json'))
        request_id = str(UUID(self.request['request_id']))
        expected_approval_job = f"fde-approve-p{self.policy.project_id}-mr{self.review['mr_iid']}-{self.review['merged_sha']}"
        scope = {'job': expected_approval_job, 'build_number': 1, 'request_id': request_id}
        require_fields(self.record, {
            **scope, 'status': 'approval-prepared', 'request_sha256': sha(self.request_bytes),
            'approver': self.policy.approver, 'candidate_image_id': self.candidate.image_id,
            'pipeline_sha256': self.pins['approval_pipeline_sha256'], 'target_config_path': str(self.target_config),
        }, 'prepared release identity differs')
        require_fields(self.request, {'request_id': request_id, 'image_id': self.candidate.image_id,
                                      'merged_sha': self.candidate.revision, 'bundle_sha256': self.candidate.bundle_sha256},
                       'candidate does not match the prepared request')
        intent = read_json(self.prepared / 'queue-intent.json')
        require_fields(intent, {**scope, 'pipeline_sha256': self.record['pipeline_sha256'],
                               'request_sha256': self.record['request_sha256']}, 'approval queue intent differs')
        queue = read_json(self.prepared / 'queue-result.json')
        require_fields(queue, {**scope, 'status': 'approval-queued', 'jenkins_queued': True},
                       'recorded approval queue differs')
        self.queue_id = queue['queue_id']
        if type(self.queue_id) is not int or self.queue_id <= 0:
            raise ReleaseDenied('authoritative approval queue identity required')
        self.baseline_snapshot = self.prepared / 'target-before.json'
        snapshot = self.baseline_snapshot if self.baseline_snapshot.is_file() else self.target_config
        self.original_config = read_bounded(snapshot, 65536)
        if sha(self.original_config) != self.record['target_config_sha256']:
            raise ReleaseDenied('original staging registration differs from preparation')
        config = json.loads(self.original_config, object_pairs_hook=_unique_fields)
        require_fields(config, {'project_id': self.policy.project_id, 'repository': self.policy.repository,
                                'environment': self.policy.environment}, 'staging target differs')
        self.previous = StaticImage(**config['previous'])
        self.target = StaticTarget(docker, policy=self.policy, directory=self.target_config.parent,
                                   loopback_port=config['loopback_port'])
        require_fields(self.request, {
            'previous_revision': self.previous.revision, 'previous_image_id': self.previous.image_id,
            'compose_before_sha256': sha(self.target.compose_bytes(self.previous)),
        }, 'prepared rollback baseline differs')
        self.transaction = self.target.directory / 'requests' / request_id
        results = directory / 'results'
        self.payload = {
            'review': self.review_bytes,
            'bundle': read_bounded(results / 'release.tar', self.policy.maximum_bundle_bytes),
            'manifest': read_bounded(results / 'artifact-manifest.json', 2 * 1024 * 1024),
            'source': read_bounded(results / 'source-manifest.json', 2 * 1024 * 1024),
            'report': read_bounded(results / 'build-report.json', 1024 * 1024),
        }

    def read_target_config(self):
        content = read_bounded(self.target_config, 65536)
        if sha(content) != self.record['target_config_sha256']:
            raise ReleaseDenied('registered staging target changed after preparation')

    def terminal_receipt(self):
        state = read_json(self.transaction / 'transaction.json')
        if state['status'] not in ('healthy', 'rolled-back'):
            raise ReleaseFrozen('Existing transaction needs read-only reconciliation')
        require_fields(state, {'switched': True, 'rolled_back': state['status'] == 'rolled-back'},
                       'recorded transaction result is inconsistent')
        after = self.target.compose_bytes(self.candidate)
        binding = (sha(self.request_bytes) + '\n' + sha(after) + '\n').encode()
        if read_bounded(self.transaction / 'binding.sha256', 130) != binding:
            raise ReleaseFrozen('Recorded transaction binding differs')
        return state

    def active_matches(self, image):
        return (read_bounded(self.target.compose_path, 65536) == self.target.compose_bytes(image)
                and self.target._ready(self.target.project, image, active=True))

    def advance_baseline(self):
        lock = self.target.directory / 'release.lock'
        try:
            stream = lock.open('xb')
        except FileExistsError as exc:
            raise ReleaseFrozen('Environment locked before baseline registration') from exc
        try:
            with stream:
                stream.write(str(self.transaction).encode())
                stream.flush()
                os.fsync(stream.fileno())
            if self.terminal_receipt()['status'] != 'healthy' or not self.active_matches(self.candidate):
                raise ReleaseFrozen('Current staging version is not the verified candidate')
            config = json.loads(self.original_config, object_pairs_hook=_unique_fields)
            tag = f'fde-static-baseline-p{self.policy.project_id}-{self.policy.environment}:{self.candidate.revision}'
            next_config = json_bytes({**config, 'previous': asdict(self.candidate), 'image_tag': tag,
                                      'baseline_kind': 'approved-release',
                                      'baseline_request_id': self.request['request_id'],
                                      'baseline_approval_job': self.record['job']})
            current = read_bounded(self.target_config, 65536)
            if current not in (self.original_config, next_config):
                raise ReleaseFrozen('Another staging baseline is already registered')
            receipt = self.transaction / 'baseline-advance.json'
            receipt_bytes = json_bytes({
                'request_id': self.request['request_id'], 'approval_job': self.record['job'],
                'request_sha256': sha(self.request_bytes), 'target_before_sha256': sha(self.original_config),
                'target_after_sha256': sha(next_config), 'revision': self.candidate.revision,
                'image_id': self.candidate.image_id, 'image_tag': tag,
            })
            if receipt.exists():
                if read_bounded(receipt, 65536) != receipt_bytes:
                    raise ReleaseFrozen('Existing baseline receipt differs')
            elif current == next_config:
                raise ReleaseFrozen('Registered baseline receipt is missing')
            else:
                write_new(receipt, receipt_bytes)

            tags = self.docker.check('image', 'ls', '--filter', f'reference={tag}', '--no-trunc',
                                     '--format', '{{.ID}}').decode().splitlines()
            if not tags and current == self.original_config:
                self.docker.check('image', 'tag', self.candidate.image_id, tag)
                tags = [self.docker.check('image', 'inspect', '--format', '{{.Id}}', tag).decode().strip()]
            if tags != [self.candidate.image_id]:
                raise ReleaseFrozen('Retained baseline tag differs from the active image')
            if self.baseline_snapshot.exists():
                if read_bounded(self.baseline_snapshot, 65536) != self.original_config:
                    raise ReleaseFrozen('Original staging baseline snapshot differs')
            else:
                write_new(self.baseline_snapshot, self.original_config)
            if current == next_config:
                return 'already-registered'
            temporary = self.transaction / 'target-next.json'
            if temporary.exists():
                if read_bounded(temporary, 65536) != next_config:
                    raise ReleaseFrozen('Pending baseline registration differs')
            else:
                write_new(temporary, next_config)
            os.replace(temporary, self.target_config)
            return 'advanced'
        finally:
            lock.unlink()

    def baseline_result(self):
        try:
            return {'baseline_status': self.advance_baseline()}
        except (OSError, ArtifactRejected, ReleaseFrozen, ReleaseDenied, OutputLimit, KeyError, ValueError) as exc:
            return {'baseline_status': 'reconciliation-required', 'baseline_failure': type(exc).__name__}

    def check_live_review(self, review):
        require_fresh(review['gitlab_observed_at'], datetime.now(timezone.utc))
        require_fields(review, {key: value for key, value in self.review.items() if key != 'gitlab_observed_at'},
                       'live review or merge authorization changed')

    def check_approval_identity(self, approval):
        if approval['status'] == 'build-missing':
            return
        require_fields(approval, {
            'job': self.record['job'], 'build_number': 1, 'queue_id': self.queue_id,
            'latest_build_number': 1, 'job_in_queue': False,
        }, 'live approval does not match the recorded Jenkins queue')

    def live_evidence(self, observation):
        review, approval = observation['review'], observation['approval']
        self.check_live_review(review)
        self.check_approval_identity(approval)
        if approval['status'] != 'completed-observed':
            raise ReleaseDenied('Jenkins approval is no longer complete')
        now = datetime.now(timezone.utc)
        archive = observation['archive']
        policy, spec, bundle, source_hashes, manifest_hash = read_merged_artifact(
            self.directory, archive, self.review, now,
        )
        if (policy != self.policy or spec['review_sha256'] != sha(self.review_bytes)
                or spec['request_id'] != self.request['request_id']
                or source_hashes != self.pins['approved_source_hashes'] or bundle != self.payload['bundle']):
            raise ReleaseDenied('live archive does not match the prepared release')
        self.read_target_config()
        compose = read_bounded(self.target.compose_path, 65536)
        if compose != self.target.compose_bytes(self.previous) or not self.target._ready(
            self.target.project, self.previous, active=True,
        ):
            raise ReleaseDenied('current staging baseline differs')
        proof = {
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'project_id': review['project_id'], 'repository': review['project'], 'mr_iid': review['mr_iid'],
            'config_revision': policy.config_revision, 'delivery_policy_digest': policy.digest,
            'default_branch': review['target_branch'], 'mr_target_branch': review['target_branch'],
            'mr_state': 'merged', 'target_head_sha': review['merged_sha'], 'mr_merged_sha': review['merged_sha'],
            'reviewed_head_sha': review['source_head_sha'], 'code_review_verified': True,
            'code_review_receipt_sha256': sha(self.review_bytes),
            'tested_sha': spec['merged_sha'], 'source_build_result': archive['result'],
            'validation_job': archive['job'], 'validation_build_number': archive['build_number'],
            'source_pipeline_sha256': archive['executed_pipeline_sha256'], 'artifact_manifest_sha256': manifest_hash,
            'image_id': self.docker.image(self.candidate.image_id),
            'previous_image_id': self.docker.image(self.previous.image_id),
            'active_revision': self.previous.revision, 'compose_sha256': sha(compose),
        }
        return proof, approval

    def run(self, observe, *, apply=False):
        scope = {'project': self.policy.repository, 'environment': self.policy.environment,
                 'merged_sha': self.request['merged_sha'], 'request_id': self.request['request_id']}
        if (self.transaction / 'transaction.json').exists():
            state = self.terminal_receipt()
            active = self.candidate if state['status'] == 'healthy' else self.previous
            current = self.active_matches(active)
            baseline = self.baseline_result() if apply and state['status'] == 'healthy' and current else {}
            return {**scope, **state, 'replayed_receipt': True, 'current_target_matches_receipt': current,
                    'deployment_triggered': False, **baseline}

        observation = observe()
        self.check_live_review(observation['review'])
        approval = observation['approval']
        self.check_approval_identity(approval)
        if approval['status'] != 'completed-observed':
            return {**scope, 'status': approval['status'], 'deployment_triggered': False}
        proof, approval = self.live_evidence(observation)
        verify_release_inputs(self.request_bytes, policy=self.policy, pins=self.pins, proof=proof,
                              approval_observation=approval, **self.payload)
        if not apply:
            return {**scope, 'status': 'approval-verified', 'deployment_triggered': False}

        live_reads = 0

        def read_locked_evidence():
            nonlocal live_reads
            live_reads += 1
            return self.live_evidence(observe())

        result = apply_verified_static_release(
            self.target, self.request_bytes, previous=self.previous, candidate=self.candidate,
            pins=self.pins, read_live_evidence=read_locked_evidence, **self.payload,
        )
        baseline = self.baseline_result() if result['status'] == 'healthy' else {}
        return {**scope, **result, 'replayed_receipt': live_reads == 0, 'deployment_triggered': live_reads > 0, **baseline}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('directory', 'target-config', 'evidence-directory', 'powershell'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('parent-id', 'action-id', 'stack'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        release = PreparedStaticRelease(args.directory, args.target_config, Docker(shutil.which('docker')))
        if str(UUID(args.action_id)) != release.review['action_id']:
            raise ReleaseDenied('release action does not match the merged review')
        script = Path(__file__).resolve().parents[2] / 'Read-FdeStaticReleasePlatform.ps1'
        command = [
            str(args.powershell.resolve(strict=True)), '-NoProfile', '-File', str(script),
            '-ParentId', str(UUID(args.parent_id)), '-RequestId', str(UUID(args.action_id)),
            '-Stack', args.stack, '-EvidenceDirectory', str(args.evidence_directory),
            '-ExpectedApprovalPipelineSha256', release.record['pipeline_sha256'],
        ]

        def observe():
            code, output, _ = bounded_process(command, timeout=120, limit=262144)
            if code:
                raise ReleaseDenied('trusted platform observation failed')
            return json.loads(output, object_pairs_hook=_unique_fields)

        result = release.run(observe, apply=args.apply)
        print(json.dumps(result))
        return 2 if result.get('baseline_status') == 'reconciliation-required' else 0
    except (ReleaseDenied, ReleaseFrozen) as exc:
        print(json.dumps({'status': 'release-stopped', 'reason': str(exc)}))
        return 2
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
        print(json.dumps({'status': 'release-stopped', 'reason': type(exc).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
