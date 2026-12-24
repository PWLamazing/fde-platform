"""Repository context optimization engine (Aider-style Repo Map + static asset filtering + smart selection).

Provides language-agnostic prompt budgeting for medium and large repositories:
1. Static/binary/lock/large-SVG asset filtering (keeps <=8KB icons & explicitly mentioned SVGs).
2. Lightweight AST/regex Repo Map (per-file symbol & route skeletons) so the LLM retains global visibility.
3. Keyword & entrypoint-aware file scoring for Planner snippets and Scout fallback selection.
4. Explicit path / stack-trace extractor so mentioned or failing files are never dropped from full context.
"""
from __future__ import annotations

import ast
import json
from pathlib import PurePosixPath
import re
from typing import Any


# Repos whose total filtered source chars are <= this threshold go straight to full-context coding (zero overhead).
SMALL_REPO_DIRECT_CHAR_THRESHOLD = 35_000
# Hard ceiling on full-file contents fed into a single Coder turn after Scout selection.
MAX_CODER_FULL_CONTEXT_CHARS = 140_000
# Max size for an SVG file to be kept inline automatically when not explicitly mentioned.
SVG_INLINE_MAX_CHARS = 8_192

_ALWAYS_OMIT_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff", ".avif",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".pdf", ".zip", ".gz", ".tar", ".tgz", ".7z", ".rar", ".jar", ".war",
    ".mp4", ".webm", ".mp3", ".wav", ".ogg", ".mov",
    ".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".bin", ".sqlite", ".sqlite3", ".db",
    ".min.js", ".min.css", ".map",
)

_ALWAYS_OMIT_BASENAMES = {
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "bun.lockb",
    "poetry.lock",
    "pipfile.lock",
    "cargo.lock",
    "composer.lock",
    "go.sum",
    "gemfile.lock",
}

_STATIC_ASSET_DIRS = ("assets/", "public/", "static/", "dist/", "build/", "vendor/", "fonts/", "images/", "img/")

_CORE_PATH_HINTS = (
    "app.vue", "main.js", "main.ts", "main.py", "run.py", "app/__init__.py",
    "settings/", "config.", "api/index", "router/", "store/", "layout/",
    "appprovider", "models/", "schemas/base", "core/crud", "core/dependency",
    "interceptors", "theme.json", "package.json",
)


def _path_is_mentioned(path: str, hint_lower: str) -> bool:
    if not hint_lower:
        return False
    pl = path.lower()
    if pl in hint_lower:
        return True
    base = PurePosixPath(pl).name
    if len(base) >= 5 and base in hint_lower:
        return True
    return False


def is_static_or_omitted_asset(path: str, content: str, *, hint_text: str = "") -> bool:
    """Return True if file content should be omitted from LLM prompts (path is still listed in manifest)."""
    pl = str(path or "").strip().lower()
    if not pl:
        return True
    base = PurePosixPath(pl).name
    if base in _ALWAYS_OMIT_BASENAMES:
        return True
    if any(pl.endswith(suf) for suf in _ALWAYS_OMIT_SUFFIXES):
        return True
    # Null-byte binary guard
    if "\x00" in content[:2048]:
        return True
    hint_lower = (hint_text or "").lower()
    if pl.endswith(".svg"):
        if len(content) <= SVG_INLINE_MAX_CHARS:
            return False
        return not _path_is_mentioned(pl, hint_lower)
    # Guard against huge static/vendor blobs (e.g. bundled icon JSON / mock dumps > 80KB)
    if len(content) > 80_000 and any(seg in pl for seg in _STATIC_ASSET_DIRS):
        return not _path_is_mentioned(pl, hint_lower)
    return False


def filter_prompt_files(
    files: dict[str, str],
    *,
    hint_text: str = "",
) -> tuple[dict[str, str], list[str]]:
    """Split repo files into (llm_source_files, omitted_static_asset_paths)."""
    kept: dict[str, str] = {}
    omitted: list[str] = []
    for path in sorted(files.keys()):
        content = files.get(path) or ""
        if is_static_or_omitted_asset(path, content, hint_text=hint_text):
            omitted.append(path)
        else:
            kept[path] = content
    return kept, omitted


def extract_mentioned_paths(files: dict[str, str], text: str) -> list[str]:
    """Find file paths in `files` explicitly referenced by path or unique basename inside `text`."""
    if not text or not files:
        return []
    low = text.lower()
    # Count basename frequencies so generic names like `index.vue` / `index.js` are only matched by full/partial path
    base_counts: dict[str, int] = {}
    for p in files:
        b = PurePosixPath(p.lower()).name
        base_counts[b] = base_counts.get(b, 0) + 1

    matched: list[str] = []
    for p in sorted(files.keys()):
        pl = p.lower()
        if pl in low:
            matched.append(p)
            continue
        parts = pl.split("/")
        # Match last 2 segments (e.g. "system/user/index.vue" or "header/index.vue" or "settings/theme.json")
        if len(parts) >= 2 and "/".join(parts[-2:]) in low:
            matched.append(p)
            continue
        if len(parts) >= 3 and "/".join(parts[-3:]) in low:
            matched.append(p)
            continue
        base = parts[-1]
        if base_counts.get(base, 0) == 1 and len(base) >= 6 and base not in ("readme.md", "license"):
            if base in low:
                matched.append(p)
    return matched


def _extract_python_skeleton(content: str) -> list[str]:
    items: list[str] = []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        for m in re.finditer(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(([^)]{0,80})\)|^class\s+([A-Za-z_]\w*)", content, re.M):
            items.append(m.group(0).strip()[:90])
        return items[:20]

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            route = _extract_py_route_decorator(node)
            args = [a.arg for a in node.args.args if a.arg != "self"][:5]
            sig = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({', '.join(args)})"
            items.append(f"{route} {sig}".strip() if route else sig)
        elif isinstance(node, ast.ClassDef):
            methods = [
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("__")
            ][:6]
            if methods:
                items.append(f"class {node.name}({', '.join(methods)})")
            else:
                items.append(f"class {node.name}")
    return items[:24]


def _extract_py_route_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            meth = dec.func.attr.lower()
            if meth in ("get", "post", "put", "delete", "patch", "api_route"):
                path_arg = ""
                if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    path_arg = dec.args[0].value
                return f"[{meth.upper()} {path_arg}]"
    return ""


def _extract_vue_skeleton(content: str) -> list[str]:
    items: list[str] = []
    script_m = re.search(r"<script[^>]*>([\s\S]*?)</script>", content)
    if script_m:
        script = script_m.group(1)
        items.extend(_extract_js_skeleton(script)[:14])
        # Extract defineProps / defineEmits / store usage
        for m in re.finditer(r"\b(defineProps|defineEmits|use[A-Z]\w+Store)\b", script):
            tok = m.group(1)
            if tok not in items:
                items.append(tok)
    tpl_m = re.search(r"<template>([\s\S]*?)</template>", content)
    if tpl_m:
        tpl = tpl_m.group(1)
        comps = sorted(set(re.findall(r"<([A-Z][A-Za-z0-9]+)\b", tpl)))[:8]
        if comps:
            items.append("tpl:<" + ",".join(comps) + ">")
    return items[:20]


def _extract_js_skeleton(content: str) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()

    def _add(sig: str) -> None:
        s = sig.strip()[:90]
        if s and s not in seen:
            seen.add(s)
            items.append(s)

    for m in re.finditer(
        r"(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(([^)]{0,60})\)",
        content,
    ):
        _add(f"fn {m.group(1)}({m.group(2).strip()})")
    for m in re.finditer(
        r"(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:defineStore|createRouter|ref|reactive|computed|(?:async\s*)?\([^)]{0,50}\)\s*=>)",
        content,
    ):
        _add(f"const {m.group(1)}")
    # Object method definitions (e.g. Vue API maps in src/api/index.js: `getUserList: (params) => ...`)
    for m in re.finditer(
        r"^\s{2,4}([A-Za-z_$][\w$]{2,40})\s*:\s*(?:async\s*)?\([^)]{0,50}\)\s*=>",
        content,
        re.M,
    ):
        _add(f"api.{m.group(1)}()")
    # HTTP endpoint paths referenced in JS (e.g. '/user/list', '/base/userinfo')
    urls = sorted(set(re.findall(r"""['"](/[a-z0-9_/-]{3,48})['"]""", content)))[:8]
    if urls:
        _add("paths:" + ",".join(urls))
    return items[:22]


def extract_file_skeleton(path: str, content: str) -> str:
    """Return a concise one-line structural skeleton for `path` (Aider Repo Map style)."""
    pl = path.lower()
    line_cnt = content.count("\n") + 1
    syms: list[str] = []
    if pl.endswith(".py"):
        syms = _extract_python_skeleton(content)
    elif pl.endswith(".vue"):
        syms = _extract_vue_skeleton(content)
    elif pl.endswith((".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs")):
        syms = _extract_js_skeleton(content)
    elif pl.endswith(".json"):
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                syms = ["keys:" + ",".join(list(obj.keys())[:12])]
        except Exception:
            pass
    elif pl.endswith((".css", ".scss", ".less")):
        vars_found = sorted(set(re.findall(r"--[a-zA-Z0-9_-]{2,40}", content)))[:8]
        if vars_found:
            syms = ["vars:" + ",".join(vars_found)]
    elif pl.endswith((".go", ".java", ".kt", ".rs")):
        for m in re.finditer(r"^(?:pub\s+)?(?:public\s+|private\s+)?(?:class|interface|struct|type|func|fn)\s+([A-Za-z_]\w*)", content, re.M):
            syms.append(m.group(0).strip()[:70])
            if len(syms) >= 12:
                break

    if syms:
        return f"{path} ({line_cnt}L): " + "; ".join(syms[:14])
    return f"{path} ({line_cnt}L)"


def build_repo_map(
    files: dict[str, str],
    *,
    exclude_paths: set[str] | None = None,
    max_chars: int = 24_000,
) -> str:
    """Build a compact Repo Map listing structural skeletons for repository files within `max_chars`."""
    excl = exclude_paths or set()
    ordered = sorted(
        (p for p in files.keys() if p not in excl),
        key=lambda p: (
            1 if p.lower().startswith("tests/") else 0,
            0 if any(h in p.lower() for h in _CORE_PATH_HINTS) else 1,
            p,
        ),
    )
    lines: list[str] = []
    used = 0
    for p in ordered:
        line = extract_file_skeleton(p, files[p])
        if used + len(line) + 1 > max_chars:
            rem = len(ordered) - len(lines)
            if rem > 0:
                lines.append(f"... ({rem} more files omitted from repo map)")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def _extract_keywords(text: str) -> list[str]:
    low = (text or "").lower()
    # Extract English/identifier tokens (>=3 chars) + CJK terms (2-4 chars)
    en_tokens = re.findall(r"[a-z][a-z0-9_-]{2,32}", low)
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "true", "false", "null", "none",
        "http", "https", "json", "file", "files", "test", "tests", "auto", "code", "data",
        "api", "vfa", "fde", "req", "return", "const", "import", "export", "function",
    }
    out: list[str] = []
    seen: set[str] = set()
    for t in en_tokens:
        if t not in stop and t not in seen:
            seen.add(t)
            out.append(t)
    # Map common Chinese UI/business terms to typical code path keywords
    zh_map = {
        "主题": ["theme", "color", "primary", "style", "provider", "setting"],
        "色调": ["theme", "color", "primary", "style", "provider", "setting"],
        "颜色": ["theme", "color", "primary", "style", "provider"],
        "右上角": ["header", "layout", "navbar", "toolbar"],
        "头部": ["header", "layout"],
        "导航": ["header", "sidebar", "menu", "layout", "router"],
        "侧边栏": ["sidebar", "menu", "layout"],
        "登录": ["login", "auth", "base", "token", "jwt"],
        "用户": ["user", "users"],
        "角色": ["role", "roles"],
        "部门": ["dept", "depts"],
        "菜单": ["menu", "menus"],
        "接口": ["api", "apis"],
        "审计": ["auditlog", "audit"],
        "日志": ["auditlog", "log"],
        "密码": ["password", "user", "profile", "login"],
        "工作台": ["workbench", "home"],
        "个人中心": ["profile", "user"],
        "导出": ["export", "csv", "excel", "table"],
        "弹窗": ["modal", "crud"],
        "表格": ["table", "crud"],
        "权限": ["permission", "role", "auth", "menu"],
        "国际化": ["i18n", "lang", "locale"],
        "语言": ["i18n", "lang", "languages"],
    }
    for zh, mapped in zh_map.items():
        if zh in low:
            for m in mapped:
                if m not in seen:
                    seen.add(m)
                    out.append(m)
    return out[:40]


def score_file_relevance(path: str, content: str, *, hint_text: str = "") -> int:
    """Deterministic relevance score for snippet/fallback file selection."""
    pl = path.lower()
    score = 0
    if pl.startswith("tests/"):
        score -= 10
    if any(h in pl for h in _CORE_PATH_HINTS):
        score += 12
    if _path_is_mentioned(pl, (hint_text or "").lower()):
        score += 100
    kws = _extract_keywords(hint_text)
    sample = content[:2500].lower()
    for kw in kws:
        if kw in pl:
            score += 20
        elif kw in sample:
            score += 5
    return score


def select_planner_snippets(
    files: dict[str, str],
    *,
    hint_text: str = "",
    max_files: int = 6,
    per_file_chars: int = 1200,
) -> dict[str, str]:
    """Pick the most relevant implementation snippets for Planner instead of blind alphabetical slicing."""
    candidates = [(p, c) for p, c in files.items() if not p.lower().startswith("tests/")]
    scored = sorted(
        candidates,
        key=lambda item: (-score_file_relevance(item[0], item[1], hint_text=hint_text), len(item[0]), item[0]),
    )
    return {p: c[:per_file_chars] for p, c in scored[:max_files]}


def build_bounded_coder_selection(
    files: dict[str, str],
    *,
    scout_paths: list[str],
    must_include_paths: list[str],
    hint_text: str = "",
    max_chars: int = MAX_CODER_FULL_CONTEXT_CHARS,
) -> tuple[dict[str, str], list[str]]:
    """Assemble full-file contents for Coder respecting `max_chars`, guaranteeing must-include & scout picks first."""
    selected: dict[str, str] = {}
    used = 0
    ordered_picks: list[str] = []
    seen: set[str] = set()

    for group in (must_include_paths, scout_paths):
        for p in group:
            if p in files and p not in seen:
                seen.add(p)
                ordered_picks.append(p)

    # Ensure at least one baseline test file or core entrypoint is included if space remains
    remaining_ranked = sorted(
        (p for p in files if p not in seen),
        key=lambda p: (-score_file_relevance(p, files[p], hint_text=hint_text), len(files[p]), p),
    )

    for p in ordered_picks:
        c = files[p]
        if selected and used + len(c) > max_chars:
            continue
        selected[p] = c
        used += len(c)

    # Top up with a few high-relevance core files if scout picked very few files and plenty of budget remains
    min_target_chars = min(max_chars // 2, 45_000)
    for p in remaining_ranked:
        if len(selected) >= 18 or used >= min_target_chars:
            break
        if score_file_relevance(p, files[p], hint_text=hint_text) < 12:
            break
        c = files[p]
        if used + len(c) > max_chars:
            continue
        selected[p] = c
        used += len(c)

    omitted_to_map = sorted(p for p in files if p not in selected)
    return selected, omitted_to_map
