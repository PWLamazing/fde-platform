"""Operator entry point for rendering or verifying a pinned staging release."""

import argparse
import hashlib
import json
from pathlib import Path

from .delivery_policy import DeliveryPolicy
from .generic_delivery import _unique_fields, render_generic_approval
from .release_artifact import verify_bundle
from .release_gate import ReleaseDenied, check_release


APPROVAL_TEMPLATE = Path(__file__).resolve().parents[1] / 'deploy' / 'release-approval-v2.Jenkinsfile.template'
APPROVAL_FIELDS = (
    'approval_observed_at', 'job', 'build_number', 'status', 'result', 'building',
    'pipeline_sha256', 'executed_pipeline_sha256', 'pending_inputs', 'input_submissions', 'receipt_json',
)


def read_bounded(path, limit):
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError('File is empty or exceeds its size limit: ' + path.name)
    return data


def require_merged_review(review_bytes, request_bytes, pins, policy):
    request = json.loads(request_bytes, object_pairs_hook=_unique_fields)
    review = json.loads(review_bytes, object_pairs_hook=_unique_fields)
    if hashlib.sha256(review_bytes).hexdigest() != request['code_review_receipt_sha256']:
        raise ReleaseDenied('code review receipt digest differs from release request')
    scope = {
        'schema': 1, 'status': 'merged-review-verified', 'approval_observed': True, 'draft': False,
        'project_id': policy.project_id, 'project': policy.repository, 'target_branch': policy.default_branch,
        'mr_iid': pins['mr_iid'], 'action_id': pins['review_action_id'],
        'reviewer_id': pins['reviewer_id'], 'merged_by': pins['reviewer_id'],
        'config_version': pins['review_config_version'],
        'source_head_sha': request['source_head_sha'], 'merged_sha': request['merged_sha'],
        'source_tree': pins['merged_tree'], 'merged_tree': pins['merged_tree'],
    }
    if any(type(review.get(key)) is not type(value) or review[key] != value for key, value in scope.items()):
        raise ReleaseDenied('verified manual merge receipt required')
    draft = review['draft_validation']
    if (draft['head_sha'] != request['source_head_sha'] or draft['result'] != 'SUCCESS'
            or draft['pipeline_verified'] is not True or draft['supervisor_signature_verified'] is not True):
        raise ReleaseDenied('review receipt lacks the exact draft verification')


def render_pinned_approval(request_bytes, policy, pins):
    return render_generic_approval(
        APPROVAL_TEMPLATE.read_text(encoding='utf-8'), request_bytes, policy=policy,
        mr_iid=pins['mr_iid'], build_number=pins['approval_build_number'], request_id=pins['request_id'],
    )


def verify_release_inputs(request_bytes, *, policy, pins, proof, approval_observation,
                          review, bundle, manifest, source, report):
    require_merged_review(review, request_bytes, pins, policy)
    pipeline = render_pinned_approval(request_bytes, policy, pins)
    expected_pipeline_sha256 = hashlib.sha256(pipeline.encode('utf-8')).hexdigest()
    if expected_pipeline_sha256 != pins['approval_pipeline_sha256']:
        raise ReleaseDenied('approval pipeline pin differs from the trusted template')
    if not isinstance(approval_observation, dict):
        raise ReleaseDenied('Jenkins approval observation required')
    proof = {**proof, **{key: approval_observation.get(key) for key in APPROVAL_FIELDS}}
    request = check_release(
        request_bytes, proof, delivery_policy=policy, expected_mr_iid=pins['mr_iid'],
        expected_approval_build_number=pins['approval_build_number'], expected_request_id=pins['request_id'],
        expected_pipeline_sha256=expected_pipeline_sha256,
    )
    if hashlib.sha256(bundle).hexdigest() != request['bundle_sha256']:
        raise ReleaseDenied('runtime bundle differs from human-approved digest')
    files = verify_bundle(
        bundle, manifest, source, report, merged_sha=request['merged_sha'], request_id=request['request_id'],
        job=policy.validation_job, build_number=request['validation_build_number'],
        approved_file_hashes=pins['approved_source_hashes'], mr_iid=pins['mr_iid'],
        delivery_policy=policy, expected_manifest_sha256=request['artifact_manifest_sha256'],
        source_head_sha=request['source_head_sha'], merged_tree=pins['merged_tree'],
    )
    return request, files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, required=True, help='Trusted project policy JSON')
    parser.add_argument('--pins', type=Path, required=True, help='Trusted operator pins JSON')
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--review', type=Path, required=True, help='Verified P5 merge review receipt')
    commands = parser.add_subparsers(dest='command', required=True)
    render = commands.add_parser('render')
    render.add_argument('--output', type=Path, required=True)
    verify = commands.add_parser('verify')
    for name in ('proof', 'approval-observation', 'bundle', 'manifest', 'source', 'report'):
        verify.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        policy_data = json.loads(read_bounded(args.policy, 65536))
        if 'runtime_paths' in policy_data:
            policy_data['runtime_paths'] = tuple(policy_data['runtime_paths'])
        policy = DeliveryPolicy(**policy_data)
        pins = json.loads(read_bounded(args.pins, 2 * 1024 * 1024))
        request_bytes = read_bounded(args.request, 65536)
        review = read_bounded(args.review, 65536)
        if args.command == 'render':
            require_merged_review(review, request_bytes, pins, policy)
            pipeline = render_pinned_approval(request_bytes, policy, pins)
            with args.output.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(pipeline)
            print(json.dumps({'status': 'rendered', 'job': policy.approval_job}))
            return 0

        request, files = verify_release_inputs(
            request_bytes, policy=policy, pins=pins, proof=json.loads(read_bounded(args.proof, 65536), object_pairs_hook=_unique_fields),
            approval_observation=json.loads(read_bounded(args.approval_observation, 65536), object_pairs_hook=_unique_fields),
            review=review, bundle=read_bounded(args.bundle, policy.maximum_bundle_bytes),
            manifest=read_bounded(args.manifest, 2 * 1024 * 1024),
            source=read_bounded(args.source, 2 * 1024 * 1024), report=read_bounded(args.report, 1024 * 1024),
        )
        print(json.dumps({'status': 'evidence-verified', 'project_id': policy.project_id,
                          'merged_sha': request['merged_sha'], 'runtime_files': len(files)}))
        return 0
    except (KeyError, OSError, ValueError, TypeError) as exc:
        print(json.dumps({'status': 'rejected', 'reason': type(exc).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
