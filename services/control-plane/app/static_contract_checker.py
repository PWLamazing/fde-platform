"""FR-002 (Part C): Millisecond Multi-Language Static Cross-Repo Contract Pre-Checker.

Zero-LLM deterministic static analyzer for Python backends and JS/TS/Vue frontends.
Runs before AI cross-repo diff audit to catch obvious route path mismatches or missing
contract endpoints in <10ms with zero false hallucinations.
"""
from __future__ import annotations

import re
from typing import Any


_PY_ROUTE_PATTERNS = [
    re.compile(r"""@(?:app|router)\.(get|post|put|delete|patch)\(\s*['"]([^'"]+)['"]""", re.IGNORECASE),
    re.compile(r"""path\s*==\s*['"](/api/[^'"\s]+)['"]"""),
    re.compile(r"""path\.startswith\(\s*['"](/api/[^'"\s]+)['"]"""),
    re.compile(r"""['"](/api/[A-Za-z0-9_./{}-]+)['"]"""),
]

_JS_API_PATTERNS = [
    re.compile(r"""(?:fetch|buildUrl|apiGet|apiPost|apiPut|apiDelete)\(\s*['"`]((?:/api/|https?://[^'"`]+/api/)[^'"`?$\s]+)['"`]"""),
    re.compile(r"""(?:axios\.(?:get|post|put|delete|patch))\(\s*['"`](/api/[^'"`?$\s]+)['"`]""", re.IGNORECASE),
    re.compile(r"""['"`](/api/[A-Za-z0-9_./-]+)['"`]"""),
]


def _normalize_route(raw: str) -> str:
    p = str(raw or "").strip()
    if "://" in p:
        idx = p.find("/api/")
        p = p[idx:] if idx >= 0 else p
    p = p.split("?", 1)[0].rstrip("/")
    return p or "/"


def extract_backend_routes(files: dict[str, str]) -> set[str]:
    routes: set[str] = set()
    for path, content in (files or {}).items():
        low = path.lower()
        if low.startswith("tests/") or "/tests/" in low or not low.endswith(".py"):
            continue
        txt = content or ""
        for pat in _PY_ROUTE_PATTERNS:
            for m in pat.finditer(txt):
                raw = m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(1)
                if raw.startswith("/api/"):
                    routes.add(_normalize_route(raw))
    return routes


def extract_frontend_api_calls(files: dict[str, str]) -> set[str]:
    calls: set[str] = set()
    for path, content in (files or {}).items():
        low = path.lower()
        if (
            low.startswith("tests/")
            or "/tests/" in low
            or low.startswith("vendor/")
            or low.endswith(".min.js")
            or low.endswith(".prod.js")
            or not low.endswith((".js", ".ts", ".vue", ".html", ".jsx", ".tsx"))
        ):
            continue
        txt = content or ""
        for pat in _JS_API_PATTERNS:
            for m in pat.finditer(txt):
                raw = m.group(1)
                if "/api/" in raw:
                    calls.add(_normalize_route(raw))
    return calls


def _route_matches_backend(front_route: str, backend_routes: set[str]) -> bool:
    if front_route in backend_routes:
        return True
    # Match parameterized FastAPI/prefix routes like /api/items/{id}
    for br in backend_routes:
        if "{" in br:
            regex = "^" + re.sub(r"\{[^}]+\}", r"[^/]+", re.escape(br).replace(r"\{", "{").replace(r"\}", "}")) + "$"
            if re.match(regex, front_route):
                return True
        if front_route.startswith(br + "/"):
            return True
    return False


def run_static_cross_repo_precheck(
    *,
    repo_files_list: list[dict[str, Any]],
    api_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare extracted frontend API calls against backend routes and locked api_contract endpoints."""
    backend_routes: set[str] = set()
    frontend_calls: set[str] = set()
    backend_pid: int | None = None
    frontend_pid: int | None = None

    for repo in (repo_files_list or []):
        pid = int(repo.get("project_id") or 0)
        hint = f"{repo.get('project_label', '')} {repo.get('project_path', '')}".lower()
        files = repo.get("files") or {}
        is_back = any(k in hint for k in ("back", "api", "server", "后端"))
        is_front = any(k in hint for k in ("front", "web", "ui", "vue", "前端"))
        if is_back:
            backend_pid = backend_pid or pid
            backend_routes |= extract_backend_routes(files)
        if is_front:
            frontend_pid = frontend_pid or pid
            frontend_calls |= extract_frontend_api_calls(files)

    findings: list[dict[str, Any]] = []

    # 1. Frontend calls an `/api/...` route that doesn't exist in backend
    if backend_routes and frontend_calls:
        for fc in sorted(frontend_calls):
            if not _route_matches_backend(fc, backend_routes):
                findings.append({
                    "severity": "blocker",
                    "category": "api_path",
                    "title": f"[静态预检] 前端调用了后端不存在的接口路径 {fc}",
                    "detail": f"前端源码调用 `{fc}`，但后端源码中仅检测到路由：{', '.join(sorted(backend_routes)) or '无'}",
                    "suggested_project_id": frontend_pid or backend_pid,
                    "suggested_fix": f"核对锁定接口契约，将前端请求路径 `{fc}` 与后端实际路由对齐。",
                    "source": "static_precheck",
                })

    # 2. Locked api_contract endpoints missing in backend
    endpoints = (api_contract or {}).get("endpoints") if isinstance(api_contract, dict) else []
    if backend_routes and isinstance(endpoints, list):
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            ep_path = _normalize_route(str(ep.get("path") or ""))
            if ep_path.startswith("/api/") and not _route_matches_backend(ep_path, backend_routes):
                findings.append({
                    "severity": "warning",
                    "category": "api_path",
                    "title": f"[静态预检] 契约声明接口 {ep_path} 未在后端源码中静态匹配到",
                    "detail": f"接口契约声明了 `{ep.get('method', 'POST')} {ep_path}`，但静态扫描后端路由列表为：{', '.join(sorted(backend_routes))}",
                    "suggested_project_id": backend_pid,
                    "suggested_fix": f"请确认后端已正确注册 `{ep_path}` 路由（如为动态路由拼接请人工复核）。",
                    "source": "static_precheck",
                })

    return {
        "backend_routes": sorted(backend_routes),
        "frontend_calls": sorted(frontend_calls),
        "findings": findings,
        "blocker_count": sum(1 for f in findings if f["severity"] == "blocker"),
    }
