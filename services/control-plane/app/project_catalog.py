"""Project-specific execution facts kept in the task policy.

The catalog is deliberately data-driven: a task captures the selected project
at intake time, so later project changes cannot silently change an in-flight
execution.  The defaults preserve the existing sample-api contract while
allowing a second project to carry its own branch, workspace, command and
scope.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from .patch_validation import PatchValidationError, validate_scope


SAMPLE = {
    "gitlab_project_id": 2,
    "repository": "fde-pilot/sample-api",
    "default_branch": "main",
    "work_dir": "/var/lib/fde-agent/projects/sample-api",
    "command": ("python", "-m", "unittest", "discover", "-s", "tests", "-v"),
    "allowed_paths": ("README.md", "src/app.py", "tests/"),
}

VUE_MODEL_PATHS = (
    "README.md", "package.json", "src/api/", "src/router/", "src/stores/",
    "src/utils/", "src/main.ts", "vite.config.ts", "tsconfig.json",
)
PROJECT_FIELDS = ('gitlab_project_id', 'repository', 'default_branch', 'work_dir')
SHELL_COMMANDS = {'ash', 'bash', 'cmd', 'cmd.exe', 'dash', 'fish', 'ksh', 'powershell', 'pwsh', 'sh', 'zsh'}


def valid_repository(value):
    return (isinstance(value, str) and len(value) <= 200
            and re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', value) is not None
            and all(part not in ('.', '..') for part in value.split('/')))


def valid_branch(value):
    return (isinstance(value, str) and len(value) <= 120
            and re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', value) is not None
            and '..' not in value and not value.endswith('.')
            and all(not part.startswith('.') and not part.endswith('.lock') for part in value.split('/')))


def _sequence(value, name):
    if not isinstance(value, (list, tuple)) or not value or any(not isinstance(part, str) or not part for part in value):
        raise ValueError(f'invalid project {name}')
    return tuple(value)


def _scope(value, name):
    paths = _sequence(value, name)
    if len(set(paths)) != len(paths):
        raise ValueError(f'duplicate project {name}')
    for path in paths:
        canonical = path[:-1] if path.endswith('/') else path
        if any(char in canonical for char in '*?[]'):
            raise ValueError(f'invalid project {name}')
        validate_scope(canonical, '.')
    return paths


def spec(policy: dict) -> dict:
    """Return a normalized immutable project execution specification."""
    if not isinstance(policy, dict):
        raise ValueError("project policy must be an object")
    raw = policy.get('project', policy)
    if not isinstance(raw, dict):
        raise ValueError('project policy must be an object')
    project_id = raw.get('gitlab_project_id', SAMPLE['gitlab_project_id'])
    repository = raw.get('repository', SAMPLE['repository'])
    if type(project_id) is not int or project_id < 1:
        raise ValueError('invalid GitLab project id')
    legacy_sample = (project_id, repository) == (SAMPLE['gitlab_project_id'], SAMPLE['repository'])
    if not legacy_sample and (
        not all(key in raw for key in (*PROJECT_FIELDS, 'allowed_paths'))
        or not ({'command', 'test_command'} & raw.keys())
    ):
        raise ValueError('explicit project execution settings required')
    result = dict(SAMPLE)
    for key in PROJECT_FIELDS:
        if key in raw:
            result[key] = raw[key]
    if "test_command" in raw:
        result["command"] = _sequence(raw["test_command"], 'test command')
        if "command" in raw and result["command"] != _sequence(raw["command"], 'test command'):
            raise ValueError('conflicting project test commands')
    elif "command" in raw:
        result["command"] = _sequence(raw["command"], 'test command')
    if "allowed_paths" in raw:
        result["allowed_paths"] = _scope(raw["allowed_paths"], 'path scope')
    if "model_paths" in raw:
        result["model_paths"] = _scope(raw["model_paths"], 'model path scope')
    elif (project_id, repository) == (4, 'pwl/vue-next-admin'):
        # Existing captured Vue tasks predate explicit model paths.
        result["model_paths"] = VUE_MODEL_PATHS
    else:
        result["model_paths"] = result["allowed_paths"]
    if not valid_repository(repository):
        raise ValueError("invalid repository")
    if not valid_branch(result['default_branch']):
        raise ValueError("invalid default branch")
    directory = result['work_dir']
    if (not isinstance(directory, str) or len(directory) > 240
            or not re.fullmatch(r"/var/lib/fde-agent/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", directory)
            or '..' in PurePosixPath(directory).parts or '/./' in directory or directory.endswith('/.')
            or not legacy_sample and directory == SAMPLE['work_dir']):
        raise ValueError("invalid project work directory")
    if (PurePosixPath(result['command'][0]).name.casefold() in SHELL_COMMANDS
            or any(any(c in part for c in ";&|$`\n\r\0") for part in result["command"])):
        raise ValueError("invalid project test command")
    return result


def path_allowed(path: str, allowed_paths) -> bool:
    return any(path == value or value.endswith("/") and path.startswith(value) for value in allowed_paths)


def model_path_allowed(path: str, model_paths) -> bool:
    if not path_allowed(path, model_paths):
        return False
    try:
        validate_scope(path, '.')
    except PatchValidationError:
        return False
    return True
