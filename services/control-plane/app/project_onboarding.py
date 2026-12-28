"""FR-009: Smart GitLab Tech-Stack Auto-Detection & Broker Token Onboarding Helpers.

Inspects a GitLab repository's root tree to automatically infer:
- Tech stack label (`Vue 3 / Vite`, `Python / FastAPI`, `Python / Standard`, `Go`, `Java / Maven`, `Node / Web`)
- Recommended `allowed_paths` (excluding static/vendor/lock clutter)
- Recommended offline sandbox test command (`command`)
- Recommended built-in Skills (`enabled_skill_ids`)
Also safely writes per-project `publication_token` entries into `/etc/fde/broker/runtime.json` without
exposing raw tokens in responses or logs.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
import urllib.parse

from . import product_runtime


def detect_repo_stack(tree_entries: list[dict[str, Any]], *, repo_path: str = "") -> dict[str, Any]:
    """Infer stack, recommended allowed_paths, test command, and skills from GitLab root tree."""
    names = {str(e.get("name") or "").strip(): str(e.get("type") or "") for e in (tree_entries or []) if isinstance(e, dict)}
    lower_names = {k.lower(): k for k in names}
    has_tests_dir = "tests" in lower_names and names[lower_names["tests"]] == "tree"
    has_src_dir = "src" in lower_names and names[lower_names["src"]] == "tree"
    has_app_dir = "app" in lower_names and names[lower_names["app"]] == "tree"

    def _add_if_exists(paths: list[str], candidate: str, *, is_dir: bool = False) -> None:
        key = candidate.rstrip("/").lower()
        if key in lower_names:
            real = lower_names[key]
            want_type = "tree" if is_dir else "blob"
            if names[real] == want_type:
                val = f"{real}/" if is_dir else real
                if val not in paths:
                    paths.append(val)

    # 1. Vue / Vite / React / Node frontend
    if "package.json" in lower_names:
        is_vue = any(k in lower_names for k in ("vite.config.js", "vite.config.ts", "vue.config.js", "nuxt.config.ts")) or "front" in repo_path.lower()
        stack = "Vue / Vite 前端" if is_vue else "Node / Web 前端"
        paths: list[str] = []
        _add_if_exists(paths, "src", is_dir=True)
        _add_if_exists(paths, "i18n", is_dir=True)
        _add_if_exists(paths, "settings", is_dir=True)
        _add_if_exists(paths, "tests", is_dir=True)
        _add_if_exists(paths, "index.html", is_dir=False)
        _add_if_exists(paths, "README.md", is_dir=False)
        if not paths:
            paths = ["src/", "tests/"] if has_src_dir else ["README.md"]
        cmd = (
            ["python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
            if has_tests_dir
            else ["npm", "run", "build"]
        )
        return {
            "stack": stack,
            "role": "frontend",
            "recommended_allowed_paths": paths,
            "recommended_command": cmd,
            "recommended_skills": [
                "vue-frontend-craft",
                "reuse-first-refactor",
                "testing-reliability",
                "root-cause-minimal-diff",
                "cross-repo-contract-strict",
            ],
        }

    # 2. Python / FastAPI / Flask / Django backend
    if any(k in lower_names for k in ("pyproject.toml", "requirements.txt", "run.py", "server.py", "main.py", "manage.py")):
        is_fastapi = has_app_dir or "run.py" in lower_names or "pyproject.toml" in lower_names
        stack = "Python / FastAPI 后端" if is_fastapi else "Python 后端服务"
        paths = []
        _add_if_exists(paths, "app", is_dir=True)
        _add_if_exists(paths, "src", is_dir=True)
        _add_if_exists(paths, "run.py", is_dir=False)
        _add_if_exists(paths, "server.py", is_dir=False)
        _add_if_exists(paths, "main.py", is_dir=False)
        _add_if_exists(paths, "tests", is_dir=True)
        _add_if_exists(paths, "README.md", is_dir=False)
        if not paths:
            paths = ["app/", "tests/"] if has_app_dir else ["tests/"]
        if "pyproject.toml" in lower_names or has_app_dir:
            cmd = ["python3", "-m", "pytest", "-p", "no:cacheprovider", "-W", "ignore::DeprecationWarning", "-q", "tests"]
        else:
            cmd = ["python3", "-m", "unittest", "discover", "-s", "tests" if has_tests_dir else ".", "-p", "test_*.py"]
        return {
            "stack": stack,
            "role": "backend",
            "recommended_allowed_paths": paths,
            "recommended_command": cmd,
            "recommended_skills": [
                "python-api-craft",
                "reuse-first-refactor",
                "security-owasp-guard",
                "testing-reliability",
                "root-cause-minimal-diff",
                "cross-repo-contract-strict",
            ],
        }

    # 3. Go service
    if "go.mod" in lower_names:
        paths = []
        for d in ("cmd", "internal", "pkg", "api", "app"):
            _add_if_exists(paths, d, is_dir=True)
        _add_if_exists(paths, "main.go", is_dir=False)
        _add_if_exists(paths, "README.md", is_dir=False)
        if not paths:
            paths = ["internal/", "cmd/"]
        return {
            "stack": "Go 后端服务",
            "role": "backend",
            "recommended_allowed_paths": paths,
            "recommended_command": ["go", "test", "./..."],
            "recommended_skills": ["reuse-first-refactor", "security-owasp-guard", "testing-reliability", "root-cause-minimal-diff"],
        }

    # 4. Java / Maven / Gradle
    if "pom.xml" in lower_names or "build.gradle" in lower_names:
        paths = ["src/"] if has_src_dir else ["README.md"]
        cmd = ["mvn", "-q", "test"] if "pom.xml" in lower_names else ["./gradlew", "test"]
        return {
            "stack": "Java / Spring 后端",
            "role": "backend",
            "recommended_allowed_paths": paths,
            "recommended_command": cmd,
            "recommended_skills": ["reuse-first-refactor", "security-owasp-guard", "testing-reliability", "root-cause-minimal-diff"],
        }

    # 5. Lightweight static web / generic repo fallback
    paths = []
    for f in ("index.html", "app.js", "styles.css", "README.md"):
        _add_if_exists(paths, f, is_dir=False)
    for d in ("src", "tests"):
        _add_if_exists(paths, d, is_dir=True)
    if not paths:
        first_dirs = [f"{k}/" for k, t in sorted(names.items()) if t == "tree" and not k.startswith(".")][:3]
        paths = first_dirs or ["README.md"]
    return {
        "stack": "通用代码仓库",
        "role": "general",
        "recommended_allowed_paths": paths,
        "recommended_command": ["python3", "-m", "unittest", "discover", "-s", "tests" if has_tests_dir else ".", "-p", "test_*.py"],
        "recommended_skills": ["reuse-first-refactor", "testing-reliability", "root-cause-minimal-diff"],
    }


def default_sandbox_image_digest() -> str:
    """Read active supervisor test_image digest so Web users never need to type a 64-hex SHA256 manually."""
    if product_runtime.enabled():
        try:
            sup_cfg = product_runtime.read_role("supervisor")
            img = str(sup_cfg.get("test_image") or "").strip()
            if img.startswith("sha256:") and len(img) == 71:
                return img
        except Exception:
            pass
    return "sha256:6b21a3fb7a2835e18ca4e148f8e71a9cf3421a4b67cd2ca6648b8473501c3a9f"


def upsert_broker_project_token(
    *,
    gitlab_project_id: int,
    repository: str,
    default_branch: str,
    publication_token: str,
    publication_user_id: int,
    gitlab_internal_url: str = "",
    broker_runtime_path: Path | None = None,
) -> bool:
    """Safely upsert a project's publication_token into broker runtime.json for FDE v2 GitLab writes."""
    tok = str(publication_token or "").strip()
    if not tok:
        return False
    bpath = broker_runtime_path
    if bpath is None:
        if not product_runtime.enabled():
            return False
        bpath = Path("/etc/fde/broker/runtime.json")
    if not bpath.is_file():
        return False

    cfg = json.loads(bpath.read_text(encoding="utf-8"))
    projects = cfg.setdefault("projects", {})
    host = "127.0.0.1"
    if gitlab_internal_url:
        parsed = urllib.parse.urlparse(gitlab_internal_url)
        if parsed.hostname:
            host = parsed.hostname
    elif projects:
        # Reuse existing broker git_remote host:port pattern
        sample = next((v for v in projects.values() if isinstance(v, dict) and v.get("git_remote")), None)
        if sample:
            p_rem = urllib.parse.urlparse(str(sample["git_remote"]))
            if p_rem.hostname:
                host = p_rem.hostname
                port = p_rem.port or 2222
                git_remote = f"ssh://git@{host}:{port}/{repository}.git"
            else:
                git_remote = f"ssh://git@{host}:2222/{repository}.git"
        else:
            git_remote = f"ssh://git@{host}:2222/{repository}.git"
    else:
        git_remote = f"ssh://git@{host}:2222/{repository}.git"

    projects[str(int(gitlab_project_id))] = {
        "repository": repository,
        "default_branch": default_branch or "main",
        "git_remote": git_remote,
        "known_hosts": "/etc/fde/broker/known_hosts",
        "publication_token": tok,
        "publication_user_id": int(publication_user_id),
        "identity": "/etc/fde/broker/broker_git_identity",
    }
    tmp = bpath.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(bpath)
    return True
