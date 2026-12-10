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


class EditMatchError(ValueError):
    """Raised when a Search/Replace partial edit fails unique match or safety checks."""


def _apply_one_search_replace(content: str, target: str, replacement: str, path: str) -> str:
    """Apply a single Search/Replace edit with strict uniqueness across 3 progressive matching tiers."""
    if not target:
        raise EditMatchError(f"文件 {path} 的 target 不能为空")
    if any(mk in replacement for mk in ("<<<<<<<", "=======", ">>>>>>>")):
        raise EditMatchError(f"文件 {path} 的 replacement 中包含非法冲突标记")

    # Tier 1: Exact verbatim substring match
    cnt = content.count(target)
    if cnt == 1:
        return content.replace(target, replacement, 1)
    if cnt > 1:
        raise EditMatchError(f"目标片段在 {path} 中出现 {cnt} 次（不唯一），请增加更多前后上下文行使其唯一匹配")

    # Tier 2: CRLF -> LF normalized exact match
    norm_content = content.replace("\r\n", "\n")
    norm_target = target.replace("\r\n", "\n")
    norm_repl = replacement.replace("\r\n", "\n")
    cnt2 = norm_content.count(norm_target)
    if cnt2 == 1:
        return norm_content.replace(norm_target, norm_repl, 1)
    if cnt2 > 1:
        raise EditMatchError(f"目标片段在 {path} 中出现 {cnt2} 次（不唯一），请增加更多前后上下文行使其唯一匹配")

    # Tier 3: Trailing-whitespace-tolerant line-block match (still strictly requiring 1 unique match)
    src_lines = norm_content.split("\n")
    tgt_lines = norm_target.split("\n")
    # Trim a single trailing empty line if target ended with '\n'
    if len(tgt_lines) > 1 and tgt_lines[-1] == "":
        tgt_lines = tgt_lines[:-1]
        if norm_repl.endswith("\n"):
            norm_repl = norm_repl[:-1]
    n_tgt = len(tgt_lines)
    if n_tgt > 0 and n_tgt <= len(src_lines):
        tgt_r = [ln.rstrip() for ln in tgt_lines]
        matches = []
        for idx in range(0, len(src_lines) - n_tgt + 1):
            if [src_lines[idx + j].rstrip() for j in range(n_tgt)] == tgt_r:
                matches.append(idx)
        if len(matches) == 1:
            pos = matches[0]
            repl_lines = norm_repl.split("\n")
            merged = src_lines[:pos] + repl_lines + src_lines[pos + n_tgt :]
            return "\n".join(merged)
        if len(matches) > 1:
            raise EditMatchError(f"目标片段在 {path} 中匹配到 {len(matches)} 处（不唯一），请增加更多上下文行")

    first_line = norm_target.splitlines()[0][:80] if norm_target.splitlines() else norm_target[:80]
    raise EditMatchError(
        f"在 {path} 中未找到匹配的 target 原文片段（首行：{first_line!r}），请核对原文缩进与字符，或对该文件改用 files 整文件输出兜底"
    )


def materialize_candidate_files(
    value,
    *,
    current_files: dict[str, str],
    baseline: dict[str, bytes],
    allowed_paths=None,
) -> tuple[dict, dict]:
    """Expand hybrid LLM output (`files` + `edits`) into a standard `{'summary', 'files'}` payload.

    - `files`: [{"path": ..., "content": ...}] for newly created files or full-file fallback rewrites.
    - `edits`: [{"path": ..., "target": ..., "replacement": ...}] (aliases: old/new, search/replace)
      for surgical partial patches on existing files.
    """
    if not isinstance(value, dict):
        raise TaskRevoked('invalid bounded model output')
    allowed_keys = {'summary', 'files', 'edits'}
    if not set(value).issubset(allowed_keys) or 'summary' not in value:
        raise TaskRevoked('invalid bounded model output')
    summary = value.get('summary')
    if not isinstance(summary, str) or not 1 <= len(summary) <= 2000:
        raise TaskRevoked('invalid bounded model output')

    raw_files = value.get('files') if value.get('files') is not None else []
    raw_edits = value.get('edits') if value.get('edits') is not None else []
    if not isinstance(raw_files, list) or not isinstance(raw_edits, list):
        raise TaskRevoked('invalid bounded model output')
    if not raw_files and not raw_edits:
        raise TaskRevoked('invalid bounded model output')
    if len(raw_edits) > 40:
        raise EditMatchError('单轮局部补丁 edits 数量超过 40 处上限，请合并相邻修改')

    scope = allowed_paths or ('README.md', 'src/app.py', 'tests/')
    working: dict[str, str] = dict(current_files)
    touched_order: list[str] = []

    def _touch(p: str) -> None:
        if p not in touched_order:
            touched_order.append(p)

    full_files_count = 0
    for item in raw_files:
        if not isinstance(item, dict) or not isinstance(item.get('path'), str) or not isinstance(item.get('content'), str):
            raise TaskRevoked('invalid model file')
        path = item['path'].strip()
        if not path_allowed(path, scope):
            raise TaskRevoked('model changed a protected or unassigned path')
        if path.startswith('tests/') and path in baseline:
            raise TaskRevoked('existing tests are immutable')
        working[path] = item['content']
        _touch(path)
        full_files_count += 1

    edits_count = 0
    for idx, ed in enumerate(raw_edits, 1):
        if not isinstance(ed, dict) or not isinstance(ed.get('path'), str):
            raise EditMatchError(f'第 {idx} 条 edit 缺少合法的 path 字段')
        path = ed['path'].strip()
        if not path_allowed(path, scope):
            raise TaskRevoked('model changed a protected or unassigned path')
        if path.startswith('tests/') and path in baseline:
            raise TaskRevoked('existing tests are immutable')
        if path not in working:
            raise EditMatchError(f'局部补丁目标文件 {path} 不存在（新建文件请放入 files 列表，不要放入 edits）')
        target = ed.get('target')
        if target is None:
            target = ed.get('old') if ed.get('old') is not None else ed.get('search')
        replacement = ed.get('replacement')
        if replacement is None:
            replacement = ed.get('new') if ed.get('new') is not None else ed.get('replace')
        if not isinstance(target, str) or not isinstance(replacement, str):
            raise EditMatchError(f'第 {idx} 条 edit ({path}) 缺少字符串类型的 target / replacement')
        working[path] = _apply_one_search_replace(working[path], target, replacement, path)
        _touch(path)
        edits_count += 1

    if not 1 <= len(touched_order) <= 10:
        raise TaskRevoked('invalid bounded model output')

    materialized = {
        'summary': summary,
        'files': [{'path': p, 'content': working[p]} for p in touched_order],
    }
    if edits_count > 0 and full_files_count > 0:
        mode = 'hybrid'
    elif edits_count > 0:
        mode = 'search_replace'
    else:
        mode = 'full_file'
    meta = {
        'patch_mode': mode,
        'edits_count': edits_count,
        'full_files_count': full_files_count,
        'touched_files': touched_order,
    }
    return materialized, meta


def validate_candidate(value, *, base_sha, baseline, allowed_paths=None):
    if isinstance(value, dict) and 'edits' in value:
        current_text = {k: v.decode('utf-8', errors='replace') for k, v in (baseline or {}).items()}
        value, _ = materialize_candidate_files(
            value,
            current_files=current_text,
            baseline=baseline,
            allowed_paths=allowed_paths,
        )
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
