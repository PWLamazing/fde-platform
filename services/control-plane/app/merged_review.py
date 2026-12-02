"""Verify a manual GitLab merge against a pinned candidate and archived Jenkins result."""
from datetime import datetime, timezone
import json
import re
import sys


class ReviewRejected(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise ReviewRejected(reason)


def _stamp(value):
    _require(isinstance(value, str), 'missing-platform-timestamp')
    moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(moment.tzinfo is not None, 'missing-platform-timezone')
    return moment


def _sha(value, length=40):
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{'+str(length)+'}', value) is not None


def _levels(entries, allowed_level):
    return (isinstance(entries, list) and bool(entries)
            and all(type(entry['access_level']) is int and entry['access_level'] == allowed_level
                    and not any(entry.get(key) is not None
                                for key in ('user_id','group_id','deploy_key_id','member_role_id'))
                    for entry in entries))


def verify_merge_review(pins, gitlab, jenkins, *, now=None):
    try:
        return _verify_merge_review(pins, gitlab, jenkins, now or datetime.now(timezone.utc))
    except ReviewRejected:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ReviewRejected('incomplete-platform-review-evidence') from exc


def _verify_merge_review(pins, gitlab, jenkins, current):
    observed = _stamp(gitlab['observed_at'])
    _require(0 <= (current-observed).total_seconds() <= 300, 'stale-gitlab-read')
    fields = {'project_id':'project_id', 'mr_iid':'mr_iid', 'repository':'project',
              'source_project_id':'project_id', 'target_project_id':'project_id',
              'source_branch':'source_branch', 'target_branch':'target_branch', 'default_branch':'target_branch'}
    _require(all(gitlab[key] == pins[pin] and type(gitlab[key]) is type(pins[pin])
                 for key,pin in fields.items()), 'project-mr-or-branch-drift')
    _require(gitlab['project_archived'] is False and gitlab['merge_method'] == 'merge'
             and gitlab['marker'] == 'fde-action:'+pins['request_id'], 'project-or-action-policy-drift')
    _require(gitlab['auto_merge'] is False and gitlab['squash_commit_sha'] is None, 'automatic-or-squash-merge')
    protection = gitlab['protection']
    _require(isinstance(protection, list) and bool(protection)
             and all(rule['force_push'] is False and _levels(rule['push'],0) and _levels(rule['merge'],40)
                     for rule in protection), 'protected-branch-policy-drift')
    reviewer = gitlab['reviewer']
    _require(type(reviewer['id']) is int and reviewer['id'] == pins['reviewer_id']
             and reviewer['human'] is True and reviewer['active'] is True
             and type(reviewer['access_level']) is int and reviewer['access_level'] >= 40
             and gitlab['author_id'] != reviewer['id'], 'designated-reviewer-ineligible')
    head, base = pins['head_sha'], pins['base_sha']
    diff, source = gitlab['diff'], gitlab['reviewed_source']
    _require(_sha(head) and _sha(base) and head != base
             and diff['head'] == source['sha'] == head and diff['base'] == diff['start'] == base
             and source['parents'] == [base] and _sha(source['tree']), 'approved-source-or-diff-drift')
    diff_at = _stamp(diff['created_at'])
    completed = _stamp(jenkins['completed_at'])
    _require(jenkins['job'] == pins['job'] and jenkins['result'] == 'SUCCESS'
             and type(jenkins['build_number']) is int and jenkins['build_number'] == 1
             and type(jenkins['queue_id']) is int and jenkins['queue_id'] > 0
             and jenkins['head_sha'] == head and jenkins['supervisor_signature_verified'] is True
             and jenkins['pipeline_verified'] is True and _sha(jenkins['pipeline_sha256'],64)
             and _sha(jenkins['artifact_sha256'],64) and _sha(jenkins['receipt_digest'],64)
             and completed <= observed and diff_at <= observed, 'pinned-draft-jenkins-evidence-required')

    approvals = gitlab['approvals']
    _require(isinstance(approvals, list) and len(approvals) <= 1, 'ambiguous-review-approval')
    approval = approvals[0] if approvals else None
    approval_at = None
    if approval is not None:
        approval_at = _stamp(approval['created_at'])
        _require(type(approval['user_id']) is int and approval['user_id'] == reviewer['id']
                 and _sha(diff['patch_id']) and approval['patch_id'] == diff['patch_id']
                 and max(completed,diff_at) <= approval_at <= observed, 'approval-does-not-match-tested-diff')

    result = {'schema':1, 'project_id':pins['project_id'], 'project':pins['project'], 'mr_iid':pins['mr_iid'],
              'action_id':pins['request_id'], 'config_version':pins['config_version'],
              'source_head_sha':head, 'source_tree':source['tree'], 'base_sha':base,
              'target_branch':pins['target_branch'], 'reviewer_id':reviewer['id'],
              'reviewer_username':reviewer['username'], 'diff_id':diff['id'], 'diff_patch_id':diff['patch_id'],
              'gitlab_observed_at':gitlab['observed_at'], 'draft_validation':jenkins,
              'approval_observed':approval is not None, 'draft':gitlab['draft']}
    if approval is not None:
        result['approval_created_at'] = approval['created_at']
    if gitlab['state'] == 'opened':
        _require(gitlab['target_sha'] == base and gitlab['merge']['sha'] is None, 'open-mr-target-drift')
        result['status'] = 'awaiting-human-merge' if approval else 'awaiting-human-review'
        return result

    _require(gitlab['state'] == 'merged' and gitlab['draft'] is False and approval_at is not None,
             'manual-review-and-merge-required')
    merge = gitlab['merge']
    _require(type(merge['user_id']) is int and merge['user_id'] == reviewer['id']
             and approval_at <= _stamp(merge['at']) <= observed, 'human-merger-or-time-drift')
    _require(_sha(merge['sha']) and merge['sha'] == gitlab['target_sha']
             and merge['parents'] == [base,head] and merge['tree'] == source['tree'], 'merge-parents-tree-or-target-drift')
    result.update(status='merged-review-verified', merged_sha=merge['sha'], merged_tree=merge['tree'],
                  merged_at=merge['at'], merged_by=merge['user_id'])
    return result


if __name__ == '__main__':
    try:
        raw = sys.stdin.buffer.read(262145)
        _require(0 < len(raw) <= 262144, 'review-evidence-size')
        payload = json.loads(raw)
        print(json.dumps(verify_merge_review(payload['pins'],payload['gitlab'],payload['jenkins'])))
    except (KeyError, ValueError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, ReviewRejected) else 'incomplete-review-input'
        print(json.dumps({'status':'rejected','reason':reason}))
        raise SystemExit(2)
