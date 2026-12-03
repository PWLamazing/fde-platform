"""Server-owned admission and model-output boundaries for the resident pilot."""
from datetime import datetime, timezone
import re

from .gitlab_mr import TaskRevoked
from .patch_validation import PatchFile, validate_patch
from .project_catalog import SAMPLE, path_allowed

PROVENANCE = 'resident-model-generated-candidate'
PREFIX = 'FDE-AUTO '


def check_resident_plan(plan, baseline_entries, allowed_paths=None):
    """Trusted services enforce scope even if a Worker skips model validation."""
    existing = {entry.path for entry in baseline_entries}
    tests = []
    scope = tuple(allowed_paths or ('README.md', 'src/app.py', 'tests/'))
    if not plan.changes:
        raise TaskRevoked('nonempty resident change required')
    for change in plan.changes:
        path = change.path
        if path_allowed(path, scope) and not (path.startswith('tests/') and path in existing):
            if path.startswith('tests/'):
                if not re.fullmatch(r'tests/test_auto_[a-z0-9_]{1,80}\.py', path):
                    raise TaskRevoked('new regression test name is outside resident policy')
                tests.append(path)
            continue
        raise TaskRevoked('resident changed protected or unassigned path')
    if any(path.startswith('tests/') for path in scope) and not tests:
        raise TaskRevoked('new regression test required')


def eligible(parent, cfg):
    """Explicit future opt-in; old marker and supplied-patch tasks stay inert."""
    cutoff = datetime.fromisoformat(cfg['not_before'])
    if cutoff.tzinfo is None:
        raise ValueError('timezone-aware installation cutoff required')
    snapshot = parent.get('policy') or {}
    resources = cfg.get('resources')
    if resources is not None and not isinstance(resources, dict):
        return False
    resource = resources.get(str(parent.get('project_id'))) if resources is not None else cfg.get('resource')
    if resources is not None and not isinstance(resource, dict):
        return False
    resource = resource or {}
    legacy_sample = (resources is None
                     and resource.get('project_id', SAMPLE['gitlab_project_id']) == SAMPLE['gitlab_project_id']
                     and resource.get('repository', SAMPLE['repository']) == SAMPLE['repository'])
    project_id = resource.get('project_id', SAMPLE['gitlab_project_id'] if legacy_sample else None)
    expected_repository = resource.get('repository', SAMPLE['repository'] if legacy_sample else None)
    expected_branch = resource.get('default_branch', SAMPLE['default_branch'] if legacy_sample else None)
    if project_id is None or expected_repository is None or expected_branch is None:
        return False
    repository = snapshot.get('repository')
    declared = re.search(r'(?:^|\n)仓库[：:]\s*([^\s]+)\s*(?:\n|$)', parent['description'])
    if repository is None:
        repository = declared.group(1) if declared else None
    if (repository != expected_repository or declared and declared.group(1) != expected_repository
            or snapshot.get('gitlab_project_id', project_id if legacy_sample else None) != project_id
            or snapshot.get('default_branch', expected_branch if legacy_sample else None) != expected_branch):
        return False
    creator_allowed = (
        cfg.get('allow_any_bound_member') is True
        and isinstance(parent.get('creator_id'), int) and parent['creator_id'] > 0
        and bool(parent.get('creator_name'))
    ) or (
        parent['creator_id'] == cfg.get('creator_id')
        and parent['creator_name'] == cfg.get('creator_name')
    )
    return bool(cfg.get('enabled') is True
        and parent['source'] == 'feishu-intake' and parent['state'] == 'new'
        and parent['execution_id'] is None and parent['created_at'] >= cutoff
        and creator_allowed
        and parent['title'].startswith(PREFIX) and len(parent['title']) > len(PREFIX)
        and repository == expected_repository)


def validate_candidate(value, *, base_sha, baseline, allowed_paths=None):
    if (not isinstance(value, dict) or set(value) != {'summary', 'files'}
            or not isinstance(value['summary'], str) or not 1 <= len(value['summary']) <= 2000
            or not isinstance(value['files'], list) or not 1 <= len(value['files']) <= 10):
        raise TaskRevoked('invalid bounded model output')
    files = []
    for item in value['files']:
        if (not isinstance(item, dict) or set(item) != {'path', 'content'}
                or not isinstance(item['path'], str) or not isinstance(item['content'], str)):
            raise TaskRevoked('invalid model file')
        path = item['path']
        scope = allowed_paths or ('README.md', 'src/app.py', 'tests/')
        if not path_allowed(path, scope):
            raise TaskRevoked('model changed a protected or unassigned path')
        if path.startswith('tests/') and path in baseline:
            raise TaskRevoked('existing tests are immutable')
        if path.startswith('tests/') and not re.fullmatch(r'tests/test_auto_[a-z0-9_]{1,80}\.py', path):
            raise TaskRevoked('new regression test name is outside resident policy')
        files.append(PatchFile(path, item['content'].encode('utf-8')))
    patch = validate_patch(base_sha=base_sha, expected_base_sha=base_sha, files=files)
    if any(path.startswith('tests/') for path in scope) and not any(f.path.startswith('tests/') for f in patch.files):
        raise TaskRevoked('new regression test required')
    if not any(baseline.get(f.path) != f.content for f in patch.files):
        raise TaskRevoked('empty candidate')
    return patch
