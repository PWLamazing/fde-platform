"""Read-only review evidence comparison, never an approval/merge capability.

The trusted host supplies fresh authenticated platform reads and a protected
binding. This module neither authenticates a caller nor authorizes any write.
An approval list alone does not prove the SHA a person actually reviewed.
"""
from datetime import datetime, timezone


def assess_review(binding, live, *, now=None):
    """Fail closed on drift/unavailable fields; snapshots expire in five minutes.

    Even 'approval-observed' requires human SHA evidence and a new live check
    at any future merge. There is intentionally no 'approved' result here.
    """
    reasons = []
    try:
        if binding['schema'] != 1:
            reasons.append('binding-schema')
        observed = datetime.fromisoformat(live['observed_at'].replace('Z', '+00:00'))
        current = now or datetime.now(timezone.utc)
        age = (current - observed).total_seconds()
        if not 0 <= age <= 300:
            reasons.append('stale-snapshot')
        mr, ci = live['gitlab'], live['jenkins']
        for key in ('project_id', 'mr_iid', 'source_project_id', 'target_project_id',
                    'source_branch', 'target_branch', 'head_sha', 'base_sha'):
            if mr[key] != binding[key]:
                reasons.append(key)
        if mr['source_sha'] != binding['head_sha']:
            reasons.append('source-branch-drift')
        if mr['state'] != 'opened':
            reasons.append('mr-not-open')
        reviewer = mr['reviewer']
        if (mr['reviewer_ids'] != [binding['reviewer_id']]
                or reviewer['id'] != binding['reviewer_id']
                or reviewer['username'] != binding['reviewer_username']
                or reviewer['state'] != 'active'
                or reviewer['access_level'] < 40
                or mr['author_id'] == reviewer['id']):
            reasons.append('reviewer-changed-or-ineligible')
        job, build = ci['job'], ci['build']
        if (job['name'] != binding['jenkins_job']
                or build['url'] != binding['jenkins_build_url']
                or type(build['number']) is not int
                or build['number'] != binding['jenkins_build_number']
                or build['result'] != 'SUCCESS' or build['building'] is not False
                or job['lastBuild']['number'] != build['number']):
            reasons.append('ci-build-mismatch')
        if ci['artifact_sha256'] != binding['artifact_sha256']:
            reasons.append('ci-artifact-mismatch')
        if ci['pipeline_sha256'] != binding['pipeline_sha256']:
            reasons.append('ci-pipeline-mismatch')
        approvals = mr['approved_by_ids']
        if not isinstance(approvals, list) or any(type(x) is not int for x in approvals):
            reasons.append('invalid-approval-read')
    except (KeyError, TypeError, ValueError, OverflowError):
        reasons.append('incomplete-or-invalid-snapshot')
        approvals = []
    status = 'invalidated' if reasons else (
        'approval-observed-needs-sha-verification'
        if binding['reviewer_id'] in approvals else 'awaiting-human-review')
    return {'status': status, 'reasons': reasons, 'merge_authorized': False,
            'snapshot_only': True}
