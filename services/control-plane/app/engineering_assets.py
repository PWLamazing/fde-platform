"""FR-001: Project Engineering/Business Standards, Reusable Method Catalog & Skill Assembly.

Provides:
- Built-in curated Engineering Skills + user-managed custom Skills (stored in system-settings.json)
- Per-project dual-layer standards (engineering_rules + business_rules) & reusable_catalog
  stored in `project_config_revisions.config["engineering_standards"]`, optionally merged
  with in-repo `.fde/project-rules.md`, `.fde/business-rules.md`, `.fde/reusable-catalog.json`
- Static AST/regex reusable method scanner for Python, JavaScript, TypeScript, and Vue files
- Token-budgeted prompt assembly for Planner, Coder, and Cross-Repo Auditor
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
from typing import Any

from . import product_runtime


BUILTIN_SKILLS: list[dict[str, Any]] = [
    {
        "id": "vue-frontend-craft",
        "name": "Vue / 前端工程与交互规范",
        "category": "frontend",
        "description": "约束前端状态管理、DOM 安全转义、表单防抖防重与零脆弱静态测试",
        "applies_to": ["frontend"],
        "triggers": ["vue", "html", "css", "页面", "按钮", "表格", "表单", "弹窗", "导出", "排序", "搜索", "前端"],
        "instructions": (
            "- 状态单一来源：派生展示数据优先使用 `computed`（严禁直接 mutate 原始接口数组）。\n"
            "- 安全渲染：拼接 HTML / 导出表格单元格时必须对 `& < > \" '` 做转义，禁止直接将用户输入塞进 `innerHTML`。\n"
            "- 交互健壮性：异步提交/下载/解析按钮须有 loading 或禁用态防连点；空数据或未登录时优雅禁用并给出明确提示。\n"
            "- 兼容既有 DOM 钩子：严禁随意删除/改名已有元素的 `id`、`name`、`data-*` 或既有 CSS 类名。\n"
            "- 测试稳健性：在 Python 静态单测中校验关键函数名、结构或 `re.search`，严禁把一整行 JS 复合语句原文写死在 `assertIn` 里；当沙盒无 node 环境时严禁调用 `subprocess.run(['node', ...])`，须纯用 Python 标准库完成校验。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "python-api-craft",
        "name": "Python 后端接口与契约规范",
        "category": "backend",
        "description": "约束 HTTP 路由兼容、严格参数边界校验、统一错误响应结构与无副作用查询",
        "applies_to": ["backend"],
        "triggers": ["api", "接口", "后端", "server", "python", "字段", "校验", "登录", "鉴权", "数据库", "存储"],
        "instructions": (
            "- 参数校验前置：所有入口请求体/查询参数必须在业务处理前完成必填、类型、长度与上下限校验，非法输入返回清晰 4xx JSON 错误体。\n"
            "- 严格向后兼容：不破坏既有路由路径、HTTP 方法、鉴权头与既有响应字段名；新增字段优先采用可选或带合理默认值。\n"
            "- 纯逻辑解耦：将解析、校验、格式化、排序等核心逻辑抽成独立纯函数，便于复用与单测直接覆盖。\n"
            "- 安全异常处理：捕获预期业务异常并返回明确错误码，绝不在错误响应中泄露堆栈、密钥或内部路径。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "reuse-first-refactor",
        "name": "公共方法优先复用（反重复造轮子）",
        "category": "architecture",
        "description": "强制 AI 修改代码前先检索项目公共方法目录，优先复用而非重写同类工具函数",
        "applies_to": ["all"],
        "triggers": ["复用", "公共", "工具", "格式化", "校验", "解析", "导出", "组件", "封装"],
        "instructions": (
            "- 修改前必查资产库：先核对 `reusable_methods_catalog` 中的现有公共函数/工具/辅助方法。\n"
            "- 复用优先于新建：若已有函数能直接满足或通过增加可选参数兼容，必须直接复用/平滑扩展，严禁在同仓复制粘贴同类工具逻辑。\n"
            "- 沉淀新通用能力：若本次确实需要新增通用纯函数（如格式化、转义、CSV/Excel 构造、校验器），请写为独立、无外部副作用、带清晰注释的函数以便后续复用。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "security-owasp-guard",
        "name": "安全审计与 OWASP 防护底线",
        "category": "security",
        "description": "防止 XSS、命令注入、路径穿越、越权与敏感信息硬编码",
        "applies_to": ["all"],
        "triggers": ["登录", "密码", "token", "权限", "鉴权", "上传", "下载", "导出", "文件", "sql", "安全", "cookie"],
        "instructions": (
            "- 严禁使用 `eval`、`new Function`、未参数化的 SQL 拼接或 `subprocess(..., shell=True)`。\n"
            "- 凡涉及用户态操作或数据导出，必须核验登录态/权限，未鉴权请求一律返回 401/403。\n"
            "- 文件名与文件路径须白名单清洗，严禁拼接 `..` 导致路径穿越；导出 CSV/Excel 单元格时留意防公式注入与 HTML 转义。\n"
            "- 严禁在源码、日志或测试用例中硬编码真实生产密码、私钥或 Token。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "testing-reliability",
        "name": "高可靠自动化回归测试规范",
        "category": "testing",
        "description": "保障新增回归测试验证真实可观测行为并覆盖边界/异常路径，严禁破坏主干基线测试",
        "applies_to": ["all"],
        "triggers": ["测试", "单测", "回归", "边界", "校验", "修复", "bug", "缺陷"],
        "instructions": (
            "- 主干已有 `tests/` 文件为只读基线，严禁修改或删除旧用例；新增回归用例一律放入 `tests/test_auto_<功能名>.py`。\n"
            "- 测行为不测实现：断言聚焦外部可观测结果（返回值、状态变化、错误码与页面关键行为），确保“把业务改坏时测试必挂，仅整理内部代码时测试仍过”。\n"
            "- Bug 先复现再修复：修复测试缺陷时，必须补充能精确复现该 Bug 场景的回归用例，并确保覆盖正向主路径 + `boundary_cases` 边界输入 + 错误/未授权分支。\n"
            "- 测试必须零外网依赖、可重复运行，严禁通过删除断言或放宽预期来伪造通过。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "root-cause-minimal-diff",
        "name": "根因修复与最小 Diff 工程纪律",
        "category": "architecture",
        "description": "直击问题源头修复、禁止用兜底吞错掩盖 Bug，并严控最小改动范围与入口边界校验",
        "applies_to": ["all"],
        "triggers": ["修复", "bug", "缺陷", "报错", "异常", "重构", "优化", "冲突", "功能", "新增", "修改"],
        "instructions": (
            "- 查根因禁贴创可贴：顺着报错或异常现象追到第一次出错的源头修复；若某非法状态本不该产生，严禁用无脑 `if`、`try/catch` 吞异常或静默兜底掩盖，并顺手排查同文件同类问题。\n"
            "- 最小化 Diff：用能解决问题的最小改动落地，严禁顺手重排、格式化、重命名或重构与当前需求无关的代码。\n"
            "- 边界收敛：参数校验与异常转换集中在入口边界（路由、表单、外部接口），内部核心逻辑保持纯函数并信任已校验数据，避免层层重复判空。"
        ),
        "enabled": True,
        "builtin": True,
    },
    {
        "id": "cross-repo-contract-strict",
        "name": "前后端强契约零偏差规范",
        "category": "architecture",
        "description": "确保多仓协同开发中 URL、字段名、类型、顺序与错误码两端 100% 一致",
        "applies_to": ["all"],
        "triggers": ["接口", "联调", "前后端", "契约", "字段", "表单", "提交", "查询", "列表"],
        "instructions": (
            "- 以锁定版 `api_contract` 和上游已落地的 `peer_repos_implemented_snapshot` 为唯一真相源。\n"
            "- URL 路径、HTTP Method、JSON 字段名大小写、数据类型、展示顺序与错误状态码必须与契约 100% 对齐，禁止擅自改名或私自加减校验边界。"
        ),
        "enabled": True,
        "builtin": True,
    },
]

BUILTIN_SKILL_IDS = {s["id"] for s in BUILTIN_SKILLS}


def _clean_skill_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]", "-", str(raw or "").strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")
    return cleaned[:48]


def normalize_skill(raw: dict[str, Any], *, builtin_map: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    sid = _clean_skill_id(str(raw.get("id") or ""))
    if not sid:
        return None
    base = (builtin_map or {}).get(sid) or {}
    name = str(raw.get("name") or base.get("name") or sid).strip()[:80]
    cat = str(raw.get("category") or base.get("category") or "custom").strip().lower()
    if cat not in ("frontend", "backend", "security", "testing", "architecture", "custom"):
        cat = "custom"
    applies_raw = raw.get("applies_to")
    if isinstance(applies_raw, str):
        applies_list = [x.strip().lower() for x in applies_raw.split(",") if x.strip()]
    elif isinstance(applies_raw, list):
        applies_list = [str(x).strip().lower() for x in applies_raw if str(x).strip()]
    else:
        applies_list = list(base.get("applies_to") or ["all"])
    applies_list = [x for x in applies_list if x in ("all", "frontend", "backend")] or ["all"]

    trig_raw = raw.get("triggers")
    if isinstance(trig_raw, str):
        triggers = [x.strip() for x in re.split(r"[,，\s]+", trig_raw) if x.strip()][:24]
    elif isinstance(trig_raw, list):
        triggers = [str(x).strip() for x in trig_raw if str(x).strip()][:24]
    else:
        triggers = list(base.get("triggers") or [])

    instructions = str(raw.get("instructions") if raw.get("instructions") is not None else base.get("instructions") or "").strip()[:4000]
    if not instructions:
        return None
    return {
        "id": sid,
        "name": name,
        "category": cat,
        "description": str(raw.get("description") if raw.get("description") is not None else base.get("description") or "").strip()[:240],
        "applies_to": applies_list,
        "triggers": triggers,
        "instructions": instructions,
        "enabled": bool(raw.get("enabled", base.get("enabled", True))),
        "builtin": sid in BUILTIN_SKILL_IDS,
    }


def merge_skill_library(saved_custom_or_overrides: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return full effective platform skill library (built-ins with optional overrides + custom skills)."""
    builtin_map = {s["id"]: dict(s) for s in BUILTIN_SKILLS}
    override_map: dict[str, dict[str, Any]] = {}
    custom_order: list[str] = []
    for item in (saved_custom_or_overrides or []):
        norm = normalize_skill(item, builtin_map=builtin_map)
        if not norm:
            continue
        override_map[norm["id"]] = norm
        if norm["id"] not in builtin_map and norm["id"] not in custom_order:
            custom_order.append(norm["id"])

    out: list[dict[str, Any]] = []
    for s in BUILTIN_SKILLS:
        out.append(override_map.get(s["id"], dict(s)))
    for cid in custom_order:
        out.append(override_map[cid])
    return out


def _skills_storage_path() -> Path:
    if product_runtime.enabled():
        return product_runtime.settings_path().parent / "skills-library.json"
    from .product_console import SETTINGS_FILE
    return SETTINGS_FILE.parent / "skills-library.json"


def load_skill_library() -> list[dict[str, Any]]:
    path = _skills_storage_path()
    saved: list[dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                saved = raw
            elif isinstance(raw, dict) and isinstance(raw.get("skills"), list):
                saved = raw["skills"]
        except Exception:
            saved = []
    return merge_skill_library(saved)


def _write_raw_skill_overrides(items: list[dict[str, Any]]) -> None:
    path = _skills_storage_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"skills": items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def upsert_skill(raw: dict[str, Any]) -> dict[str, Any]:
    builtin_map = {s["id"]: dict(s) for s in BUILTIN_SKILLS}
    norm = normalize_skill(raw, builtin_map=builtin_map)
    if not norm:
        raise ValueError("Skill 标识（字母/数字/短横线）与指导内容均不能为空")
    current = load_skill_library()
    by_id = {s["id"]: s for s in current}
    by_id[norm["id"]] = norm
    # Persist only custom skills or modified built-ins
    to_save: list[dict[str, Any]] = []
    for sid, item in by_id.items():
        if sid not in builtin_map or item != builtin_map[sid]:
            to_save.append(item)
    _write_raw_skill_overrides(to_save)
    return norm


def delete_skill(skill_id: str) -> dict[str, Any]:
    sid = _clean_skill_id(skill_id)
    builtin_map = {s["id"]: dict(s) for s in BUILTIN_SKILLS}
    current = load_skill_library()
    by_id = {s["id"]: s for s in current}
    if sid not in by_id:
        raise ValueError(f"Skill 不存在：{skill_id}")
    was_builtin = sid in builtin_map
    by_id.pop(sid, None)
    to_save: list[dict[str, Any]] = []
    for k, item in by_id.items():
        if k not in builtin_map or item != builtin_map[k]:
            to_save.append(item)
    _write_raw_skill_overrides(to_save)
    return {"id": sid, "reset_builtin": was_builtin}


def normalize_reusable_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:100]
    path = str(raw.get("path") or "").strip()[:200]
    if not name or not path:
        return None
    sig = str(raw.get("signature") or name).strip()[:240]
    purpose = str(raw.get("purpose") or "").strip()[:300]
    source = str(raw.get("source") or "manual").strip().lower()
    if source not in ("auto_scanned", "manual", "harvested"):
        source = "manual"
    return {
        "name": name,
        "path": path,
        "signature": sig,
        "purpose": purpose,
        "source": source,
    }


def normalize_project_standards(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    eng = str(src.get("engineering_rules") or "").strip()[:8000]
    biz = str(src.get("business_rules") or "").strip()[:8000]
    raw_sids = src.get("enabled_skill_ids")
    sids: list[str] = []
    if isinstance(raw_sids, list):
        for s in raw_sids:
            cid = _clean_skill_id(str(s))
            if cid and cid not in sids:
                sids.append(cid)
    raw_cat = src.get("reusable_catalog")
    catalog: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    if isinstance(raw_cat, list):
        for item in raw_cat[:80]:
            norm = normalize_reusable_item(item)
            if not norm:
                continue
            k = (norm["path"], norm["name"])
            if k not in seen_keys:
                seen_keys.add(k)
                catalog.append(norm)
    return {
        "engineering_rules": eng,
        "business_rules": biz,
        "enabled_skill_ids": sids,
        "auto_match_skills": bool(src.get("auto_match_skills", True)),
        "reusable_catalog": catalog,
        "updated_at": str(src.get("updated_at") or ""),
    }


def infer_repo_role(project_label: str, project_path: str, file_paths: list[str] | None = None) -> str:
    hint = f"{project_label} {project_path}".lower()
    if any(k in hint for k in ("front", "web", "ui", "vue", "react", "前端")):
        return "frontend"
    if any(k in hint for k in ("back", "api", "server", "backend", "后端")):
        return "backend"
    fps = [p.lower() for p in (file_paths or [])]
    if any(p.endswith((".vue", ".jsx", ".tsx", ".html")) for p in fps):
        return "frontend"
    if any(p.endswith((".py", ".go", ".java")) and not p.startswith("tests/") for p in fps):
        return "backend"
    return "all"


def _scan_python_file(path: str, source: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return items

    def _format_args(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        parts: list[str] = []
        for a in fn.args.args:
            if a.arg in ("self", "cls"):
                continue
            parts.append(a.arg)
        if fn.args.vararg:
            parts.append("*" + fn.args.vararg.arg)
        for a in fn.args.kwonlyargs:
            parts.append(a.arg)
        if fn.args.kwarg:
            parts.append("**" + fn.args.kwarg.arg)
        return ", ".join(parts[:8])

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("__") and node.name.endswith("__"):
                continue
            if node.name in ("main", "run"):
                continue
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            purpose = doc[0][:180] if doc else f"Python 函数（位于 {path}:{node.lineno}）"
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            items.append({
                "name": node.name,
                "path": path,
                "signature": f"{prefix} {node.name}({_format_args(node)})",
                "purpose": purpose,
                "source": "auto_scanned",
            })
        elif isinstance(node, ast.ClassDef):
            cls_doc = (ast.get_docstring(node) or "").strip().splitlines()
            # Skip HTTP Handler boilerplate unless it defines helper methods
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if sub.name.startswith("__") or sub.name in ("do_GET", "do_POST", "do_PUT", "do_DELETE", "do_OPTIONS", "log_message"):
                        continue
                    sub_doc = (ast.get_docstring(sub) or "").strip().splitlines()
                    purpose = sub_doc[0][:180] if sub_doc else (
                        f"{node.name} 类方法（{cls_doc[0][:80]}）" if cls_doc else f"{node.name} 类方法（位于 {path}:{sub.lineno}）"
                    )
                    items.append({
                        "name": f"{node.name}.{sub.name}",
                        "path": path,
                        "signature": f"{node.name}.{sub.name}({_format_args(sub)})",
                        "purpose": purpose,
                        "source": "auto_scanned",
                    })
    return items


_JS_FUNC_RE = re.compile(
    r"^[ \t]*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)\n]{0,120})\)",
    re.MULTILINE,
)
_JS_CONST_ARROW_RE = re.compile(
    r"^[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\(([^)\n]{0,120})\)\s*=>",
    re.MULTILINE,
)
_JS_METHOD_RE = re.compile(
    r"^[ \t]{4,8}(?:async\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)\n]{0,120})\)\s*\{",
    re.MULTILINE,
)
_JS_KEYWORDS_SKIP = {
    "if", "for", "while", "switch", "catch", "constructor", "data", "mounted",
    "created", "unmounted", "beforeUnmount", "watch", "setup", "render",
}


def _preceding_comment(source: str, pos: int) -> str:
    head = source[:pos].rstrip()
    lines = head.splitlines()
    if not lines:
        return ""
    last = lines[-1].strip()
    if last.startswith("//"):
        return last.lstrip("/").strip()[:160]
    if last.endswith("*/"):
        for ln in reversed(lines[-5:]):
            clean = ln.strip().lstrip("/*").rstrip("*/").strip()
            if clean:
                return clean[:160]
    return ""


def _scan_js_vue_file(path: str, source: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for regex, kind in (
        (_JS_FUNC_RE, "JS 函数"),
        (_JS_CONST_ARROW_RE, "JS 工具函数"),
        (_JS_METHOD_RE, "前端方法"),
    ):
        for m in regex.finditer(source):
            name = m.group(1).strip()
            if not name or name in _JS_KEYWORDS_SKIP or name in seen:
                continue
            seen.add(name)
            params = re.sub(r"\s+", " ", m.group(2).strip())[:100]
            comment = _preceding_comment(source, m.start())
            line_no = source.count("\n", 0, m.start()) + 1
            items.append({
                "name": name,
                "path": path,
                "signature": f"{name}({params})",
                "purpose": comment or f"{kind}（位于 {path}:{line_no}）",
                "source": "auto_scanned",
            })
    return items


def scan_reusable_catalog(files: dict[str, str], *, source_tag: str = "auto_scanned") -> list[dict[str, Any]]:
    """Extract reusable functions/methods from repo source files (excluding tests/ and vendor/)."""
    discovered: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(files.keys()):
        low = path.lower()
        if (
            low.startswith("tests/")
            or "/tests/" in low
            or low.startswith("vendor/")
            or "/vendor/" in low
            or low.startswith("node_modules/")
            or low.endswith(".min.js")
            or low.endswith(".prod.js")
        ):
            continue
        content = files.get(path) or ""
        if not content or len(content) > 120_000:
            continue
        found: list[dict[str, Any]] = []
        if low.endswith(".py"):
            found = _scan_python_file(path, content)
        elif low.endswith((".js", ".mjs", ".ts", ".vue")):
            found = _scan_js_vue_file(path, content)
        for item in found:
            item["source"] = source_tag
            k = (item["path"], item["name"])
            if k not in seen:
                seen.add(k)
                discovered.append(item)
            if len(discovered) >= 60:
                return discovered
    return discovered


def merge_reusable_catalogs(
    existing: list[dict[str, Any]],
    scanned: list[dict[str, Any]],
    *,
    prune_stale_auto: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Merge newly scanned methods into existing catalog while preserving manual descriptions."""
    norm_existing = [x for x in (normalize_reusable_item(i) for i in (existing or [])) if x]
    norm_scanned = [x for x in (normalize_reusable_item(i) for i in (scanned or [])) if x]
    scanned_map = {(x["path"], x["name"]): x for x in norm_scanned}
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for item in norm_existing:
        k = (item["path"], item["name"])
        if prune_stale_auto and item["source"] in ("auto_scanned", "harvested") and k not in scanned_map:
            continue
        if k in scanned_map:
            sc = scanned_map[k]
            merged.append({
                **item,
                "signature": sc["signature"] or item["signature"],
                # Keep human-edited purpose if it isn't a generic placeholder
                "purpose": item["purpose"] if (item["source"] == "manual" and item["purpose"]) else (sc["purpose"] or item["purpose"]),
            })
        else:
            merged.append(item)
        seen.add(k)

    added = 0
    for sc in norm_scanned:
        k = (sc["path"], sc["name"])
        if k not in seen and len(merged) < 80:
            merged.append(sc)
            seen.add(k)
            added += 1
    return merged, added


def select_effective_skills(
    *,
    skill_library: list[dict[str, Any]],
    enabled_skill_ids: list[str],
    auto_match_skills: bool,
    repo_role: str,
    requirement_text: str,
    max_skills: int = 5,
) -> list[dict[str, Any]]:
    """Select active Skills for a repo + requirement (pinned first, then auto-matched by role/triggers)."""
    lib_by_id = {s["id"]: s for s in skill_library if s.get("enabled", True)}
    chosen: list[dict[str, Any]] = []
    chosen_ids: set[str] = set()

    # 1. Explicitly pinned skills for this project
    for sid in (enabled_skill_ids or []):
        s = lib_by_id.get(sid)
        if s and sid not in chosen_ids:
            chosen.append({**s, "match_reason": "项目显式挂载"})
            chosen_ids.add(sid)

    # 2. Auto-match enabled platform skills by repo role & requirement keywords
    if auto_match_skills and len(chosen) < max_skills:
        low_req = str(requirement_text or "").lower()
        scored: list[tuple[int, dict[str, Any], str]] = []
        for s in skill_library:
            sid = s["id"]
            if not s.get("enabled", True) or sid in chosen_ids:
                continue
            applies = s.get("applies_to") or ["all"]
            if "all" not in applies and repo_role != "all" and repo_role not in applies:
                continue
            hits = [t for t in (s.get("triggers") or []) if t and t.lower() in low_req]
            role_bonus = 2 if (repo_role != "all" and repo_role in applies) else (1 if sid in ("reuse-first-refactor", "testing-reliability") else 0)
            score = len(hits) * 3 + role_bonus
            if score > 0:
                reason = f"关键词命中: {', '.join(hits[:3])}" if hits else f"按仓库类型({repo_role})自动装配"
                scored.append((score, s, reason))
        scored.sort(key=lambda x: x[0], reverse=True)
        for _, s, reason in scored:
            if len(chosen) >= max_skills:
                break
            chosen.append({**s, "match_reason": reason})
            chosen_ids.add(s["id"])

    return chosen[:max_skills]


def assemble_project_context(
    *,
    project_cfg: dict[str, Any] | None,
    project_label: str,
    project_path: str,
    repo_files: dict[str, str] | None,
    requirement_text: str,
    skill_library: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble dual-source (Console + in-repo `.fde/`) standards, reusable catalog, and active skills."""
    cfg = project_cfg if isinstance(project_cfg, dict) else {}
    std = normalize_project_standards(cfg.get("engineering_standards"))
    files = repo_files or {}

    # Optional in-repo `.fde/` overlay merge
    eng_parts = [std["engineering_rules"]] if std["engineering_rules"] else []
    biz_parts = [std["business_rules"]] if std["business_rules"] else []
    repo_eng = str(files.get(".fde/project-rules.md") or "").strip()
    repo_biz = str(files.get(".fde/business-rules.md") or "").strip()
    if repo_eng and repo_eng not in std["engineering_rules"]:
        eng_parts.append(f"[仓库 .fde/project-rules.md]\n{repo_eng[:4000]}")
    if repo_biz and repo_biz not in std["business_rules"]:
        biz_parts.append(f"[仓库 .fde/business-rules.md]\n{repo_biz[:4000]}")

    catalog = list(std["reusable_catalog"])
    repo_cat_raw = files.get(".fde/reusable-catalog.json")
    if repo_cat_raw:
        try:
            parsed = json.loads(repo_cat_raw)
            if isinstance(parsed, list):
                catalog, _ = merge_reusable_catalogs(catalog, parsed)
        except Exception:
            pass
    # If project has no saved catalog yet, provide a live lightweight scan so AI still sees existing helpers!
    if not catalog and files:
        catalog = scan_reusable_catalog(files, source_tag="auto_scanned")[:25]

    repo_role = infer_repo_role(project_label, project_path, list(files.keys()))
    active_skills = select_effective_skills(
        skill_library=skill_library,
        enabled_skill_ids=std["enabled_skill_ids"],
        auto_match_skills=std["auto_match_skills"],
        repo_role=repo_role,
        requirement_text=requirement_text,
    )

    compact_skills = [
        {
            "id": s["id"],
            "name": s["name"],
            "category": s["category"],
            "match_reason": s.get("match_reason", ""),
            "instructions": s["instructions"][:1400],
        }
        for s in active_skills
    ]
    compact_catalog = [
        {
            "path": c["path"],
            "name": c["name"],
            "signature": c["signature"],
            "purpose": c["purpose"],
        }
        for c in catalog[:35]
    ]

    return {
        "engineering_rules": "\n\n".join(eng_parts)[:6000],
        "business_rules": "\n\n".join(biz_parts)[:6000],
        "reusable_catalog": compact_catalog,
        "active_skills": compact_skills,
        "repo_role": repo_role,
        "summary_badge": (
            f"FR-001 生效资产：{len(compact_skills)} 个 Skill"
            + (f"（{', '.join(s['name'] for s in compact_skills[:3])}{'等' if len(compact_skills) > 3 else ''}）" if compact_skills else "")
            + f" · {len(compact_catalog)} 个可复用方法"
            + (" · 含项目规范" if (eng_parts or biz_parts) else "")
        ),
    }
