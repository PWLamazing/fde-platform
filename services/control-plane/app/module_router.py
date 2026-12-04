"""Module Ownership Matrix & Automatic Owner/Reviewer Routing Engine.

Supports two-stage routing for Feishu issues and GitLab Draft MRs:
1. Issue-stage routing: matches problem title/description against module
   business keywords, path prefixes, and module names/keys.
2. Patch-stage routing (authoritative): matches actual modified file paths
   against longest-matching module path_prefixes to assign GitLab MR
   assignees (module owners) and reviewers (module reviewers).
"""

from __future__ import annotations

import re
from typing import Any


def _clean_path(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    return text or "."


def _path_matches(file_path: str, prefix: str) -> int:
    """Return specificity score (>0 if matched, 0 if not matched)."""
    fp = _clean_path(file_path)
    px = _clean_path(prefix)
    if px in ("", "."):
        return 1
    px_no_slash = px.rstrip("/")
    if fp == px_no_slash or fp.startswith(px_no_slash + "/"):
        return len(px_no_slash) + 10
    return 0


def _normalize_person(person: Any) -> dict | None:
    if not isinstance(person, dict):
        return None
    uid = person.get("id")
    username = str(person.get("username") or "").strip()
    name = str(person.get("name") or username).strip()
    feishu_open_id = str(person.get("feishu_open_id") or "").strip()
    if uid is None and not username and not feishu_open_id:
        return None
    out: dict[str, Any] = {}
    if isinstance(uid, int) and uid > 0:
        out["id"] = uid
    elif isinstance(uid, str) and uid.isdigit() and int(uid) > 0:
        out["id"] = int(uid)
    if username:
        out["username"] = username
    if name:
        out["name"] = name
    if person.get("access_level") is not None:
        out["access_level"] = person["access_level"]
    if feishu_open_id:
        out["feishu_open_id"] = feishu_open_id
    return out or None


def normalize_module(raw: dict) -> dict:
    """Normalize a single module definition while keeping P3 schema compatibility."""
    key = str(raw.get("key") or "default").strip()
    name = str(raw.get("name") or key).strip()

    prefixes: list[str] = []
    raw_prefixes = raw.get("path_prefixes")
    if isinstance(raw_prefixes, list):
        for p in raw_prefixes:
            cleaned = _clean_path(p)
            if cleaned and cleaned not in prefixes:
                prefixes.append(cleaned)
    primary = _clean_path(raw.get("path_prefix") or (prefixes[0] if prefixes else "."))
    if primary not in prefixes:
        prefixes.insert(0, primary)

    keywords: list[str] = []
    raw_kw = raw.get("keywords")
    if isinstance(raw_kw, str):
        raw_kw = re.split(r"[,，;；\n]+", raw_kw)
    if isinstance(raw_kw, list):
        for kw in raw_kw:
            item = str(kw or "").strip()
            if item and item not in keywords:
                keywords.append(item)

    raw_mode = str(raw.get("ownership_mode") or "exclusive").strip().lower()
    ownership_mode = "shared" if raw_mode == "shared" else "exclusive"

    return {
        "key": key,
        "name": name,
        "ownership_mode": ownership_mode,
        "path_prefix": primary,
        "path_prefixes": prefixes,
        "keywords": keywords,
        "owner": _normalize_person(raw.get("owner")),
        "reviewer": _normalize_person(raw.get("reviewer")),
        "is_default": bool(raw.get("is_default") or key == "default"),
    }


def normalize_modules(raw_modules: Any) -> list[dict]:
    if not isinstance(raw_modules, list):
        return []
    return [normalize_module(m) for m in raw_modules if isinstance(m, dict)]


def _default_module(modules: list[dict]) -> dict | None:
    for m in modules:
        if m.get("is_default"):
            return m
    for m in modules:
        if m.get("key") == "default":
            return m
    return modules[0] if modules else None


def match_modules_by_paths(raw_modules: Any, changed_paths: list[str]) -> list[dict]:
    """Match changed file paths to the most specific responsible module(s)."""
    modules = normalize_modules(raw_modules)
    if not modules or not changed_paths:
        return []

    by_key: dict[str, dict] = {}
    for file_path in changed_paths:
        fp = _clean_path(file_path)
        best_score = 0
        best_mod = None
        best_prefix = ""
        for mod in modules:
            for px in mod["path_prefixes"]:
                score = _path_matches(fp, px)
                if score > best_score:
                    best_score = score
                    best_mod = mod
                    best_prefix = px
        if best_mod is not None and best_score > 1:
            entry = by_key.setdefault(best_mod["key"], {"module": best_mod, "reasons": [], "score": 0})
            entry["score"] += best_score
            reason = f"改动文件命中目录 {best_prefix} ({fp})"
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)

    ranked = sorted(by_key.values(), key=lambda x: x["score"], reverse=True)
    return ranked


def match_modules_by_issue(raw_modules: Any, title: str, description: str = "") -> list[dict]:
    """Match an issue/question title+description against module prefixes, names, and keywords."""
    modules = normalize_modules(raw_modules)
    haystack = f"{title or ''}\n{description or ''}".strip()
    if not modules or not haystack:
        return []
    hay_lower = haystack.casefold()

    results = []
    for mod in modules:
        score = 0
        reasons: list[str] = []
        for px in mod["path_prefixes"]:
            clean_px = px.rstrip("/")
            if clean_px not in ("", ".") and clean_px.casefold() in hay_lower:
                score += 6
                reasons.append(f"提及目录 {px}")
        if mod["name"] and mod["name"].casefold() in hay_lower and mod["key"] != "default":
            score += 4
            reasons.append(f"提及模块名「{mod['name']}」")
        elif mod["key"] and mod["key"] != "default" and re.search(rf"(?<![a-z0-9_]){re.escape(mod['key'])}(?![a-z0-9_])", hay_lower):
            score += 4
            reasons.append(f"提及模块标识 {mod['key']}")
        for kw in mod["keywords"]:
            if kw.casefold() in hay_lower:
                score += 3
                reasons.append(f"命中关键词「{kw}」")
        if score > 0:
            results.append({"module": mod, "reasons": reasons, "score": score})

    results.sort(key=lambda x: x["score"], reverse=True)
    return results


def resolve_mr_assignment(
    raw_modules: Any,
    *,
    changed_paths: list[str] | None = None,
    title: str = "",
    description: str = "",
    actor: dict | None = None,
    actor_is_reporter: bool = False,
    reporter_label: str = "",
    fallback_owner: dict | None = None,
    fallback_reviewer: dict | None = None,
) -> dict:
    """Resolve responsible modules, MR assignee_ids, reviewer_ids, and Feishu mentions."""
    modules = normalize_modules(raw_modules)
    actor_person = None if actor_is_reporter else _normalize_person(actor)
    stage = "fallback"
    matched: list[dict] = []

    if changed_paths:
        matched = match_modules_by_paths(modules, changed_paths)
        if matched:
            stage = "changed_paths"
    if not matched and (title or description):
        matched = match_modules_by_issue(modules, title, description)
        if matched:
            stage = "issue_text"
    if not matched:
        default_mod = _default_module(modules)
        if default_mod:
            matched = [{"module": default_mod, "reasons": ["未命中细分模块，使用默认兜底模块"], "score": 0}]
            stage = "default_module"

    owners: list[dict] = []
    reviewers: list[dict] = []
    seen_owner_keys: set[tuple] = set()
    seen_rev_keys: set[tuple] = set()

    def _add_person(target: list[dict], seen: set[tuple], person: dict | None) -> None:
        if not person:
            return
        k = (person.get("id"), person.get("username"), person.get("feishu_open_id"))
        if k not in seen:
            seen.add(k)
            target.append(person)

    for item in matched:
        mod = item["module"]
        if mod.get("ownership_mode") == "shared":
            # 公共模块：研发提交时指派给提交人跟进；若提单人为测试/运营等非研发岗，则自动转派给公共模块兜底研发负责人
            _add_person(owners, seen_owner_keys, actor_person or mod.get("owner"))
        else:
            _add_person(owners, seen_owner_keys, mod.get("owner"))
        _add_person(reviewers, seen_rev_keys, mod.get("reviewer"))

    if not owners and fallback_owner:
        _add_person(owners, seen_owner_keys, _normalize_person(fallback_owner))
    if not reviewers and fallback_reviewer:
        _add_person(reviewers, seen_rev_keys, _normalize_person(fallback_reviewer))

    assignee_ids = [p["id"] for p in owners if isinstance(p.get("id"), int)]
    reviewer_ids = [p["id"] for p in reviewers if isinstance(p.get("id"), int)]
    feishu_mentions = [
        p["feishu_open_id"] for p in (*owners, *reviewers)
        if isinstance(p.get("feishu_open_id"), str) and p["feishu_open_id"]
    ]
    # Deduplicate preserving order
    feishu_mentions = list(dict.fromkeys(feishu_mentions))

    matched_summary = [
        {
            "key": item["module"]["key"],
            "name": item["module"]["name"],
            "ownership_mode": item["module"].get("ownership_mode", "exclusive"),
            "path_prefixes": item["module"]["path_prefixes"],
            "reasons": item["reasons"],
            "owner": (actor_person or item["module"].get("owner"))
            if item["module"].get("ownership_mode") == "shared"
            else item["module"].get("owner"),
            "reviewer": item["module"].get("reviewer"),
        }
        for item in matched
    ]

    mod_lines = [
        f"- **{m['name']}** (`{m['key']}` · {'公共协作模块' if m.get('ownership_mode') == 'shared' else '专属负责模块'})：{'；'.join(m['reasons'])}"
        for m in matched_summary
    ]
    owner_str = ", ".join(f"@{p['username']}" if p.get("username") else f"UID:{p.get('id')}" for p in owners) or "未指定"
    reviewer_str = ", ".join(f"@{p['username']}" if p.get("username") else f"UID:{p.get('id')}" for p in reviewers) or "未指定"
    stage_label = {
        "changed_paths": "按实际改动文件路径精准匹配",
        "issue_text": "按问题关键词与目录语义匹配",
        "default_module": "默认兜底模块",
        "fallback": "全局默认负责人兜底",
    }[stage]
    reporter_line = ""
    if actor_is_reporter:
        label_txt = reporter_label.strip() or "测试 / 运营 / 产品提单人"
        reporter_line = f"- **飞书提单人**：{label_txt}（非研发岗提单，已自动路由至研发负责人）\n"
    summary_markdown = (
        f"🧭 **[FDE 模块责任自动路由]**（{stage_label}）\n\n"
        + ("\n".join(mod_lines) + "\n\n" if mod_lines else "")
        + reporter_line
        + f"- **指派负责人 (Assignee)**：{owner_str}\n"
        + f"- **指派审核人 (Reviewer)**：{reviewer_str}"
    )

    return {
        "stage": stage,
        "primary_module_key": matched_summary[0]["key"] if matched_summary else "default",
        "matched_modules": matched_summary,
        "owners": owners,
        "reviewers": reviewers,
        "assignee_ids": assignee_ids,
        "reviewer_ids": reviewer_ids,
        "feishu_mentions": feishu_mentions,
        "actor_is_reporter": actor_is_reporter,
        "reporter_label": reporter_label.strip() if actor_is_reporter else "",
        "summary_markdown": summary_markdown,
    }
