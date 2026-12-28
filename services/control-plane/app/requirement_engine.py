"""FDE v2 Multi-Repo Collaborative Requirement Engine.

Implements:
- Cross-repo requirement planning & locked API contract generation
- Optional contract-approval gate (controlled by system setting `require_contract_approval`)
- Fixed-branch (`fde/req-...`) multi-round incremental AI coding & isolated sandbox unit testing
- Human takeover (`manual_takeover`), live GitLab commit drift detection, and human commit sandbox verification
- Dual-target MR lifecycle:
  1. `fde/req-... -> dev` (`should_remove_source_branch=false`) merged by Code Owner (Developer 30+)
  2. Test environment Jenkins deployment (QA / Dev / Admin) + AI QA bug triage & rework loop
  3. Clean `fde/req-... -> main` Release MR merged in order by Maintainer (40+)
- Native Feishu group `<at user_id="...">` notifications across every handoff
"""
from __future__ import annotations

import ast
import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from . import engineering_assets, feishu_multimodal, product_runtime, repo_context, static_contract_checker, v2_queue
from .module_router import resolve_mr_assignment
from .resident_policy import EditMatchError, materialize_candidate_files, validate_candidate


_SUBTASK_LOCKS_GUARD = threading.Lock()
_SUBTASK_LOCKS: dict[str, threading.Lock] = {}
_AI_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fde-v2-ai")
_CACHE_LOCK = threading.Lock()
# Immutable Git compare cache keyed by (gpid, main_sha, branch_head_sha), bounded to 100 entries
_DIFF_CACHE: OrderedDict[tuple[int, str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = OrderedDict()
_DIFF_CACHE_MAX = 100
# Short 30s read-only membership cache keyed by (gpid, uid); NEVER used for write operations!
_MEMBER_CACHE: dict[tuple[int, int], tuple[float, int]] = {}
_MEMBER_CACHE_TTL = 30.0
# Short 15s branch head cache for read-only default branch main SHA lookups
_MAIN_SHA_CACHE: dict[tuple[int, str], tuple[float, str]] = {}
_MAIN_SHA_TTL = 15.0

# In-memory cooperative abort registry for mid-flight planning / AI coding cancellation or pause
_CANCEL_LOCK = threading.Lock()
_CANCELLED_REQ_IDS: set[str] = set()
_CANCELLED_SUBTASK_IDS: set[str] = set()


class CancelledExecutionError(RuntimeError):
    """Raised when an in-flight LLM planning or coding round is cancelled or paused by a user."""


def _mark_cancelled(*, req_id: str | None = None, subtask_ids: list[str] | None = None) -> None:
    with _CANCEL_LOCK:
        if req_id:
            _CANCELLED_REQ_IDS.add(str(req_id))
        for sid in (subtask_ids or []):
            if sid:
                _CANCELLED_SUBTASK_IDS.add(str(sid))


def _clear_subtask_cancelled(subtask_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCELLED_SUBTASK_IDS.discard(str(subtask_id))


def _is_cancelled(req_id: str | None = None, subtask_id: str | None = None, *, check_db: bool = False) -> bool:
    with _CANCEL_LOCK:
        if req_id and str(req_id) in _CANCELLED_REQ_IDS:
            return True
        if subtask_id and str(subtask_id) in _CANCELLED_SUBTASK_IDS:
            return True
    if check_db:
        try:
            with _db("console") as conn:
                if req_id:
                    r = conn.execute("SELECT status FROM requirements WHERE id = %s", (str(req_id),)).fetchone()
                    if r and r["status"] == "cancelled":
                        _mark_cancelled(req_id=str(req_id))
                        return True
                if subtask_id:
                    s = conn.execute("SELECT status, execution_owner FROM requirement_subtasks WHERE id = %s", (str(subtask_id),)).fetchone()
                    if s and (s["status"] == "cancelled" or s["execution_owner"] == "human"):
                        _mark_cancelled(subtask_ids=[str(subtask_id)])
                        return True
        except Exception:
            pass
    return False


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _record_step_timing(
    req_id: str,
    *,
    step_key: str,
    label: str,
    duration_ms: int,
    status: str = "ok",
    project_id: int | None = None,
    repo_label: str = "",
    round_no: int | None = None,
    detail: str = "",
    started_at: str = "",
    ended_at: str = "",
) -> None:
    """Best-effort append-only step timing telemetry stored in audit_logs (zero schema migration)."""
    if not req_id:
        return
    try:
        dur = max(0, int(duration_ms))
        end_ts = ended_at or _iso_now()
        payload: dict[str, Any] = {
            "requirement_id": str(req_id),
            "step_key": str(step_key)[:48],
            "label": str(label)[:120],
            "duration_ms": dur,
            "status": "ok" if status == "ok" else str(status)[:24],
            "repo_label": str(repo_label or "")[:80],
            "round_no": int(round_no) if round_no is not None else None,
            "detail": str(detail or "")[:240],
            "started_at": started_at or end_ts,
            "ended_at": end_ts,
        }
        pid = int(project_id) if project_id else 1
        with _db("control") as conn:
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,'fde-timer',%s,'v2.step_timing',%s,%s)",
                (pid, "ok" if status == "ok" else "error", Jsonb(payload)),
            )
    except Exception:
        pass


def _load_step_timings(conn, req_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read recorded pipeline step timings for a requirement and compute category breakdown."""
    rows = conn.execute(
        """
        SELECT data, created_at
        FROM audit_logs
        WHERE action = 'v2.step_timing' AND data->>'requirement_id' = %s
        ORDER BY id ASC
        LIMIT 200
        """,
        (str(req_id),),
    ).fetchall()
    items: list[dict[str, Any]] = []
    totals = {"total_recorded_ms": 0, "ai_ms": 0, "sandbox_ms": 0, "git_ms": 0, "deploy_ms": 0, "step_count": 0}
    ai_keys = {"feishu_classify", "plan_contract", "subtask_context_scout", "subtask_llm_gen", "cross_repo_audit", "dev_clean_merge"}
    sandbox_keys = {"subtask_sandbox_test"}
    git_keys = {"subtask_git_fetch", "subtask_git_commit"}
    deploy_keys = {"deploy_test", "deploy_prod", "verify_candidate"}
    for r in rows:
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        dur = max(0, int(d.get("duration_ms") or 0))
        skey = str(d.get("step_key") or "")
        items.append({
            "step_key": skey,
            "label": str(d.get("label") or skey),
            "duration_ms": dur,
            "status": str(d.get("status") or "ok"),
            "repo_label": str(d.get("repo_label") or ""),
            "round_no": d.get("round_no"),
            "detail": str(d.get("detail") or ""),
            "started_at": str(d.get("started_at") or r.get("created_at") or ""),
            "ended_at": str(d.get("ended_at") or r.get("created_at") or ""),
        })
        totals["total_recorded_ms"] += dur
        totals["step_count"] += 1
        if skey in ai_keys:
            totals["ai_ms"] += dur
        elif skey in sandbox_keys:
            totals["sandbox_ms"] += dur
        elif skey in git_keys:
            totals["git_ms"] += dur
        elif skey in deploy_keys:
            totals["deploy_ms"] += dur
    return items, totals


def _cached_member_level(gpid: int, gl_user: dict[str, Any] | None, gl_token: str | None) -> int:
    """Read-only 30s cached GitLab access_level lookup for list/detail rendering (write ops bypass this!)."""
    if not gl_user or not gl_token:
        return 0
    if gl_user.get("is_admin"):
        return 50
    uid = int(gl_user["id"])
    key = (int(gpid), uid)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _MEMBER_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    level = 0
    m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{uid}", token=gl_token, use_bearer=True)
    if m_st == 200 and isinstance(member, dict) and member.get("state") == "active":
        level = int(member.get("access_level") or 0)
    with _CACHE_LOCK:
        _MEMBER_CACHE[key] = (now + _MEMBER_CACHE_TTL, level)
        if len(_MEMBER_CACHE) > 500:
            _MEMBER_CACHE.clear()
    return level


def _cached_main_sha(gpid: int, default_branch: str) -> str:
    key = (int(gpid), default_branch)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _MAIN_SHA_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    st, data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{urllib.parse.quote(default_branch, safe='')}")
    sha = str((data.get("commit") or {}).get("id") or "") if st == 200 and isinstance(data, dict) else ""
    if sha:
        with _CACHE_LOCK:
            _MAIN_SHA_CACHE[key] = (now + _MAIN_SHA_TTL, sha)
    return sha


def _cached_compare_diff(gpid: int, default_branch: str, branch_name: str, live_head: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (diffs, commits) cached immutably by (gpid, main_sha, live_head)."""
    main_sha = _cached_main_sha(gpid, default_branch)
    cache_key = (int(gpid), main_sha, live_head) if (main_sha and live_head) else None
    if cache_key:
        with _CACHE_LOCK:
            cached = _DIFF_CACHE.get(cache_key)
            if cached is not None:
                _DIFF_CACHE.move_to_end(cache_key)
                return cached
    enc_from = urllib.parse.quote(main_sha or default_branch, safe="")
    enc_to = urllib.parse.quote(live_head or branch_name, safe="")
    st_cmp, cmp_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/compare?from={enc_from}&to={enc_to}")
    diffs: list[dict[str, Any]] = []
    commits: list[dict[str, Any]] = []
    if st_cmp == 200 and isinstance(cmp_data, dict):
        diffs = [
            {
                "old_path": d.get("old_path"),
                "new_path": d.get("new_path"),
                "new_file": bool(d.get("new_file")),
                "deleted_file": bool(d.get("deleted_file")),
                "diff": str(d.get("diff") or "")[:16000],
            }
            for d in (cmp_data.get("diffs") or [])[:30]
            if isinstance(d, dict)
        ]
        for c in (cmp_data.get("commits") or [])[:30]:
            if isinstance(c, dict):
                aname = str(c.get("author_name") or "")
                commits.append({
                    "id": str(c.get("id") or ""),
                    "short_id": str(c.get("short_id") or str(c.get("id") or "")[:8]),
                    "title": str(c.get("title") or ""),
                    "author_name": aname,
                    "is_ai": aname.lower().startswith("fde"),
                    "created_at": c.get("created_at") or "",
                })
        if cache_key:
            with _CACHE_LOCK:
                _DIFF_CACHE[cache_key] = (diffs, commits)
                _DIFF_CACHE.move_to_end(cache_key)
                while len(_DIFF_CACHE) > _DIFF_CACHE_MAX:
                    _DIFF_CACHE.popitem(last=False)
    return diffs, commits


def _summarize_test_file_ast(path: str, source_text: str) -> str:
    """Extract compact test function/class/assertion skeleton via AST to keep prompts lean."""
    if path.endswith(".py"):
        try:
            tree = ast.parse(source_text, filename=path)
            lines = [f"# {path}"]
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    lines.append(f"class {node.name}:")
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test"):
                            doc = ast.get_docstring(sub) or ""
                            first_doc = f" # {doc.splitlines()[0][:60]}" if doc else ""
                            lines.append(f"  def {sub.name}(){first_doc}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    lines.append(f"def {node.name}()")
            if len(lines) > 1:
                return "\n".join(lines[:40])
        except SyntaxError:
            pass
    # Fallback for non-Python tests: extract test names via regex
    names = re.findall(r"(?:def\s+(test_[A-Za-z0-9_]+)|(?:it|test)\(\s*['\"]([^'\"]{1,80})['\"])", source_text)
    flat = [a or b for a, b in names if (a or b)][:30]
    return f"# {path}: " + (", ".join(flat) if flat else f"{len(source_text.splitlines())} lines")


def _subtask_lock(subtask_id: str) -> threading.Lock:
    with _SUBTASK_LOCKS_GUARD:
        lock = _SUBTASK_LOCKS.get(subtask_id)
        if lock is None:
            lock = threading.Lock()
            _SUBTASK_LOCKS[subtask_id] = lock
        return lock


def _db(role: str = "control"):
    from psycopg import connect
    from psycopg.rows import dict_row

    cfg = product_runtime.read_role(role)
    return connect(
        host=cfg["db_host"],
        dbname=cfg["db_name"],
        user=cfg["db_user"],
        password=cfg["db_password"],
        connect_timeout=5,
        row_factory=dict_row,
    )


def _load_settings() -> dict[str, Any]:
    from .product_console import _load_system_settings
    return _load_system_settings()


def _load_broker_tokens() -> dict[int, dict[str, Any]]:
    """Read per-project publication_token from broker runtime config."""
    out: dict[int, dict[str, Any]] = {}
    if not product_runtime.enabled():
        return out
    try:
        broker_cfg = product_runtime.read_role("broker")
        for gpid_str, entry in (broker_cfg.get("projects") or {}).items():
            if isinstance(entry, dict) and str(gpid_str).isdigit():
                out[int(gpid_str)] = entry
    except Exception:
        pass
    return out


def _gitlab_api(
    method: str,
    path: str,
    *,
    token: str | None = None,
    use_bearer: bool = False,
    payload: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    settings = _load_settings()
    base = str(settings.get("gitlab_internal_url") or "http://127.0.0.1:8081").rstrip("/")
    tok = token or str(settings.get("gitlab_read_token") or "")
    headers = {"Accept": "application/json", "User-Agent": "fde-v2-engine/1.0"}
    if tok:
        headers["Authorization" if use_bearer else "PRIVATE-TOKEN"] = (
            f"Bearer {tok}" if use_bearer else tok
        )
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw.strip() else {}
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw.strip() else {}
        except ValueError:
            return exc.code, raw
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def _gitlab_raw_file(gpid: int, file_path: str, ref: str, *, token: str | None = None) -> str | None:
    enc_path = urllib.parse.quote(file_path, safe="")
    enc_ref = urllib.parse.quote(ref, safe="")
    status, data = _gitlab_api(
        "GET", f"/api/v4/projects/{gpid}/repository/files/{enc_path}?ref={enc_ref}", token=token
    )
    if status != 200 or not isinstance(data, dict):
        return None
    content = data.get("content")
    if not isinstance(content, str):
        return None
    try:
        return base64.b64decode(content).decode("utf-8")
    except Exception:
        return None


_SKIP_REPO_DIRS = (
    "node_modules/",
    ".git/",
    "dist/",
    "build/",
    "__pycache__/",
    ".venv/",
    "venv/",
    ".next/",
    "coverage/",
    ".pytest_cache/",
)

_SKIP_BINARY_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".pdf", ".zip", ".tar", ".gz", ".7z", ".rar",
    ".mp4", ".mp3", ".wav", ".avi", ".mov",
    ".exe", ".dll", ".so", ".dylib", ".pyc", ".pyo", ".class", ".jar",
    ".db", ".sqlite", ".sqlite3", ".xlsx", ".xls", ".docx", ".pptx",
)


def _should_skip_repo_blob(fpath: str) -> bool:
    norm = fpath.replace("\\", "/").lstrip("/")
    low = norm.lower()
    if any(low.startswith(d) or f"/{d}" in low for d in _SKIP_REPO_DIRS):
        return True
    if any(low.endswith(ext) for ext in _SKIP_BINARY_EXTS):
        return True
    return False


def _gitlab_repo_tree(gpid: int, ref: str, *, token: str | None = None, max_pages: int = 20) -> list[dict[str, Any]]:
    """Fetch full recursive repository tree across GitLab pagination (supporting >100-file repos)."""
    enc_ref = urllib.parse.quote(ref, safe="")
    items: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        status, chunk = _gitlab_api(
            "GET",
            f"/api/v4/projects/{gpid}/repository/tree?ref={enc_ref}&recursive=true&per_page=100&page={page}",
            token=token,
        )
        if status != 200 or not isinstance(chunk, list):
            break
        items.extend(x for x in chunk if isinstance(x, dict))
        if len(chunk) < 100:
            break
    return items


def _gitlab_repo_files(gpid: int, ref: str, *, allowed_paths: list[str] | None = None, token: str | None = None) -> dict[str, str]:
    """Fetch text files from GitLab repository at a specific ref/SHA (paginated, skipping vendor/binary blobs)."""
    from .project_catalog import model_path_allowed

    tree = _gitlab_repo_tree(gpid, ref, token=token)
    if not tree:
        return {}
    files: dict[str, str] = {}
    for item in tree:
        if item.get("type") != "blob":
            continue
        fpath = str(item.get("path") or "")
        if not fpath or _should_skip_repo_blob(fpath):
            continue
        if allowed_paths and not model_path_allowed(fpath, allowed_paths):
            continue
        text = _gitlab_raw_file(gpid, fpath, ref, token=token)
        if text is not None and len(text.encode("utf-8")) <= 128 * 1024:
            files[fpath] = text
    return files


def _strip_json_response(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except ValueError as first_exc:
        parsed = None
        decoder = json.JSONDecoder()
        pos = text.find("{")
        while pos != -1:
            try:
                obj, _ = decoder.raw_decode(text, pos)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except ValueError:
                pass
            pos = text.find("{", pos + 1)
        if parsed is None:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(text[start : end + 1])
            else:
                raise first_exc
    if not isinstance(parsed, dict):
        raise ValueError("LLM output must be a JSON object")
    return parsed


def _record_llm_usage(
    *,
    stage: str,
    model_tier: str,
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int,
    duration_ms: int,
    success: bool = True,
    estimated: bool = False,
    error_brief: str = "",
    usage_ctx: dict[str, Any] | None = None,
) -> None:
    """Best-effort append-only LLM token & latency telemetry stored in audit_logs (zero schema migration)."""
    try:
        ctx = usage_ctx or {}
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        ch_tok = max(0, min(p_tok, int(cache_hit_tokens or 0)))
        payload: dict[str, Any] = {
            "stage": str(stage or "general")[:48],
            "model_tier": "fast" if str(model_tier) == "fast" else "primary",
            "model_name": str(model_name or "")[:120],
            "requirement_id": str(ctx.get("requirement_id") or "")[:64],
            "requirement_code": str(ctx.get("requirement_code") or "")[:64],
            "subtask_id": str(ctx.get("subtask_id") or "")[:64],
            "project_id": int(ctx["project_id"]) if ctx.get("project_id") else None,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "cache_hit_tokens": ch_tok,
            "total_tokens": p_tok + c_tok,
            "estimated": bool(estimated),
            "duration_ms": max(0, int(duration_ms or 0)),
            "success": bool(success),
            "error_brief": str(error_brief or "")[:200],
        }
        pid = int(ctx["project_id"]) if ctx.get("project_id") else 1
        with _db("control") as conn:
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,'fde-llm-meter',%s,'v2.llm_usage',%s,%s)",
                (pid, "ok" if success else "error", Jsonb(payload)),
            )
    except Exception:
        pass


_LLM_STAGE_LABELS: dict[str, str] = {
    "plan_contract": "需求拆解与契约规划",
    "code_scout": "大仓侦察选文件 (Scout)",
    "code_gen": "AI 编码与自愈修复",
    "dev_merge": "dev 侧三方无污染融合",
    "dev_merge_fix": "dev 融合测试兼容修复",
    "cross_repo_audit": "跨仓契约安全审计",
    "defect_triage": "QA 缺陷归因分派",
    "feishu_route": "飞书语义路由选仓",
    "feishu_qa": "飞书群只读研发问答",
    "general": "其他 AI 调用",
}


def get_llm_usage_summary(*, days: int = 7, requirement_id: str | None = None) -> dict[str, Any]:
    """Aggregate LLM token usage, cache hit rate, model tier split, and recent calls."""
    safe_days = max(1, min(90, int(days or 7)))
    with _db("console") as conn:
        if requirement_id:
            rows = conn.execute(
                """
                SELECT id, created_at, result, data
                FROM audit_logs
                WHERE action = 'v2.llm_usage' AND data->>'requirement_id' = %s
                ORDER BY id DESC
                LIMIT 300
                """,
                (str(requirement_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, created_at, result, data
                FROM audit_logs
                WHERE action = 'v2.llm_usage' AND created_at >= now() - (%s || ' days')::interval
                ORDER BY id DESC
                LIMIT 1000
                """,
                (str(safe_days),),
            ).fetchall()

    totals = {
        "calls": 0,
        "success_calls": 0,
        "fast_tier_calls": 0,
        "primary_tier_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_hit_tokens": 0,
        "total_tokens": 0,
        "total_duration_ms": 0,
        "cache_hit_rate": 0.0,
    }
    by_stage: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    recent: list[dict[str, Any]] = []

    for r in rows:
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        p_tok = max(0, int(d.get("prompt_tokens") or 0))
        c_tok = max(0, int(d.get("completion_tokens") or 0))
        ch_tok = max(0, min(p_tok, int(d.get("cache_hit_tokens") or 0)))
        tot_tok = max(p_tok + c_tok, int(d.get("total_tokens") or 0))
        dur = max(0, int(d.get("duration_ms") or 0))
        ok = bool(d.get("success", r.get("result") == "ok"))
        tier = "fast" if d.get("model_tier") == "fast" else "primary"
        stage = str(d.get("stage") or "general")
        mname = str(d.get("model_name") or "unknown")

        totals["calls"] += 1
        if ok:
            totals["success_calls"] += 1
        if tier == "fast":
            totals["fast_tier_calls"] += 1
        else:
            totals["primary_tier_calls"] += 1
        totals["prompt_tokens"] += p_tok
        totals["completion_tokens"] += c_tok
        totals["cache_hit_tokens"] += ch_tok
        totals["total_tokens"] += tot_tok
        totals["total_duration_ms"] += dur

        st_agg = by_stage.setdefault(
            stage,
            {
                "stage": stage,
                "label": _LLM_STAGE_LABELS.get(stage, stage),
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cache_hit_tokens": 0,
                "total_tokens": 0,
                "duration_ms": 0,
            },
        )
        st_agg["calls"] += 1
        st_agg["prompt_tokens"] += p_tok
        st_agg["completion_tokens"] += c_tok
        st_agg["cache_hit_tokens"] += ch_tok
        st_agg["total_tokens"] += tot_tok
        st_agg["duration_ms"] += dur

        m_key = f"{tier}:{mname}"
        m_agg = by_model.setdefault(
            m_key,
            {
                "model_name": mname,
                "model_tier": tier,
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cache_hit_tokens": 0,
                "total_tokens": 0,
                "duration_ms": 0,
            },
        )
        m_agg["calls"] += 1
        m_agg["prompt_tokens"] += p_tok
        m_agg["completion_tokens"] += c_tok
        m_agg["cache_hit_tokens"] += ch_tok
        m_agg["total_tokens"] += tot_tok
        m_agg["duration_ms"] += dur

        if len(recent) < 30:
            recent.append({
                "id": int(r["id"]),
                "created_at": str(r.get("created_at") or ""),
                "stage": stage,
                "stage_label": _LLM_STAGE_LABELS.get(stage, stage),
                "model_tier": tier,
                "model_name": mname,
                "requirement_id": str(d.get("requirement_id") or ""),
                "requirement_code": str(d.get("requirement_code") or ""),
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "cache_hit_tokens": ch_tok,
                "total_tokens": tot_tok,
                "estimated": bool(d.get("estimated")),
                "duration_ms": dur,
                "success": ok,
                "error_brief": str(d.get("error_brief") or ""),
            })

    if totals["prompt_tokens"] > 0:
        totals["cache_hit_rate"] = round(totals["cache_hit_tokens"] * 100.0 / totals["prompt_tokens"], 1)

    settings = _load_settings()
    fast_configured = bool(str(settings.get("fast_model_name") or "").strip())
    return {
        "days": safe_days,
        "requirement_id": requirement_id or "",
        "active_primary_model": str(settings.get("model_name") or ""),
        "active_fast_model": str(settings.get("fast_model_name") or "") if fast_configured else "",
        "fast_tier_enabled": fast_configured,
        "totals": totals,
        "by_stage": sorted(by_stage.values(), key=lambda x: -x["total_tokens"]),
        "by_model": sorted(by_model.values(), key=lambda x: -x["total_tokens"]),
        "recent": recent,
    }


def _resolve_llm_target(
    settings: dict[str, Any],
    *,
    model_tier: str = "primary",
    reasoning_effort: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Resolve (base_url, model_name, api_key, effort, actual_tier) with safe fallback to primary model."""
    p_base = str(settings.get("model_base_url") or "").strip().rstrip("/")
    p_model = str(settings.get("model_name") or "").strip()
    p_key = str(settings.get("model_api_key") or "").strip()
    p_eff = str(settings.get("model_reasoning_effort") or "").strip().lower()

    f_model = str(settings.get("fast_model_name") or "").strip()
    if str(model_tier) == "fast" and f_model:
        f_base = str(settings.get("fast_model_base_url") or "").strip().rstrip("/") or p_base
        f_key = str(settings.get("fast_model_api_key") or "").strip() or p_key
        f_eff = str(
            reasoning_effort if reasoning_effort is not None
            else (settings.get("fast_model_reasoning_effort") or "low")
        ).strip().lower()
        return f_base, f_model, f_key, f_eff, "fast"

    eff = str(reasoning_effort if reasoning_effort is not None else p_eff).strip().lower()
    return p_base, p_model, p_key, eff, "primary"


def _extract_usage_tokens(usage_obj: dict[str, Any] | None) -> tuple[int, int, int] | None:
    """Extract (prompt_tokens, completion_tokens, cache_hit_tokens) from OpenAI/DeepSeek usage payloads."""
    if not isinstance(usage_obj, dict):
        return None
    p = usage_obj.get("prompt_tokens")
    c = usage_obj.get("completion_tokens")
    if p is None and c is None:
        return None
    prompt_t = max(0, int(p or 0))
    comp_t = max(0, int(c or 0))
    cache_t = 0
    if usage_obj.get("prompt_cache_hit_tokens") is not None:
        cache_t = max(0, int(usage_obj.get("prompt_cache_hit_tokens") or 0))
    elif isinstance(usage_obj.get("prompt_tokens_details"), dict):
        cache_t = max(0, int((usage_obj["prompt_tokens_details"]).get("cached_tokens") or 0))
    elif usage_obj.get("cached_tokens") is not None:
        cache_t = max(0, int(usage_obj.get("cached_tokens") or 0))
    return prompt_t, comp_t, min(prompt_t, cache_t)


def _call_llm_json(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 180.0,
    stream: bool = True,
    max_stream_bytes: int = 524288,
    reasoning_effort: str | None = None,
    cancel_check: Any = None,
    model_tier: str = "primary",
    stage: str = "general",
    usage_ctx: dict[str, Any] | None = None,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """Call OpenAI-compatible LLM with dual-model routing, fast->primary fallback, multimodal images, and token telemetry."""
    attempts = 2 if float(timeout) >= 30.0 else 1
    last_exc: Exception | None = None
    settings = _load_settings()
    has_distinct_fast = (str(model_tier) == "fast") and bool(str(settings.get("fast_model_name") or "").strip())
    cur_tier = "fast" if has_distinct_fast else "primary"

    for idx in range(attempts):
        if cancel_check and cancel_check():
            raise CancelledExecutionError("任务已被用户取消或暂停")
        try:
            return _call_llm_json_once(
                system_prompt,
                user_prompt,
                timeout=timeout,
                stream=stream,
                max_stream_bytes=max_stream_bytes,
                reasoning_effort=reasoning_effort,
                cancel_check=cancel_check,
                model_tier=cur_tier,
                stage=stage,
                usage_ctx=usage_ctx,
                images=images,
            )
        except CancelledExecutionError:
            raise
        except Exception as exc:
            last_exc = exc
            # If the optional fast model fails for any reason, transparently fall back to the primary model once!
            if cur_tier == "fast":
                cur_tier = "primary"
                if idx + 1 >= attempts:
                    return _call_llm_json_once(
                        system_prompt,
                        user_prompt,
                        timeout=timeout,
                        stream=stream,
                        max_stream_bytes=max_stream_bytes,
                        reasoning_effort=reasoning_effort,
                        cancel_check=cancel_check,
                        model_tier="primary",
                        stage=stage,
                        usage_ctx=usage_ctx,
                        images=images,
                    )
                continue
            # Never blindly re-run another 270s after a full wall-clock timeout! Only retry fast transient network/5xx/429 errors.
            is_wall_timeout = isinstance(exc, TimeoutError) or "超过总时限" in str(exc)
            if idx + 1 < attempts and not is_wall_timeout and _classify_failure_kind(exc) == "infra":
                time.sleep(3.0)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _call_llm_json_once(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 180.0,
    stream: bool = True,
    max_stream_bytes: int = 524288,
    reasoning_effort: str | None = None,
    cancel_check: Any = None,
    model_tier: str = "primary",
    stage: str = "general",
    usage_ctx: dict[str, Any] | None = None,
    images: list[str] | None = None,
) -> dict[str, Any]:
    settings = _load_settings()
    base_url, model_name, api_key, effort, actual_tier = _resolve_llm_target(
        settings, model_tier=model_tier, reasoning_effort=reasoning_effort
    )
    if not base_url or not model_name:
        raise RuntimeError("系统尚未配置 AI 大模型接口或模型名称")
    url = base_url + "/chat/completions"
    user_content = feishu_multimodal.build_multimodal_user_content(user_prompt, images)
    body: dict[str, Any] = {
        "model": model_name,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    is_deepseek = ("deepseek" in base_url.lower()) or ("deepseek" in model_name.lower())
    if effort == "none" and is_deepseek:
        body["thinking"] = {"type": "disabled"}
    elif effort in ("none", "low", "medium", "high", "xhigh"):
        body["reasoning_effort"] = effort
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json" if stream else "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # Four guards: TTFT/chunk socket timeout (up to 120s for slow reasoning models), content/reasoning 512KB caps, wall-clock cap
    per_read_timeout = min(120.0, max(15.0, float(timeout))) if stream else float(timeout)
    t0 = time.monotonic()
    deadline = t0 + float(timeout)
    observed_usage: tuple[int, int, int] | None = None
    content_chars = 0
    reasoning_chars = 0
    call_ok = False
    err_brief = ""
    try:
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        try:
            resp_cm = opener.open(req, timeout=per_read_timeout)
        except urllib.error.HTTPError as exc:
            has_multimodal = isinstance(body["messages"][1]["content"], list)
            if exc.code in (400, 422) and (has_multimodal or "stream_options" in body or "reasoning_effort" in body or "thinking" in body):
                body.pop("stream_options", None)
                body.pop("reasoning_effort", None)
                body.pop("thinking", None)
                if has_multimodal:
                    body["messages"][1]["content"] = user_prompt
                req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
                resp_cm = opener.open(req, timeout=per_read_timeout)
            else:
                raise
        with resp_cm as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if not stream or "application/json" in ctype:
                raw_body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw_body)
                observed_usage = _extract_usage_tokens(data.get("usage"))
                choices = data.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    raise RuntimeError("AI 模型返回为空")
                content = (choices[0].get("message") or {}).get("content") or ""
                content_chars = len(content)
                parsed = _strip_json_response(content)
                call_ok = True
                return parsed

            # Consume OpenAI-compatible SSE stream with bounded content/reasoning size & wall-clock deadline
            parts: list[str] = []
            raw_fallback: list[str] = []
            total_wire_bytes = 0
            max_wire_bytes = 32 * 1024 * 1024
            max_reasoning_chars = 524288
            while True:
                if cancel_check and cancel_check():
                    raise CancelledExecutionError("任务已被用户取消或暂停")
                if time.monotonic() > deadline:
                    raise TimeoutError(f"AI 模型流式生成超过总时限 ({int(timeout)}s)")
                raw_line = resp.readline(262144)
                if not raw_line:
                    break
                total_wire_bytes += len(raw_line)
                if total_wire_bytes > max_wire_bytes:
                    raise RuntimeError("AI 流式传输超过 32MB 底层安全上限，已中止")
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    payload_str = line[5:].strip()
                    if payload_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(payload_str)
                    except ValueError:
                        continue
                    u_evt = _extract_usage_tokens(evt.get("usage"))
                    if u_evt is not None:
                        observed_usage = u_evt
                    choices = evt.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        delta = choices[0].get("delta") or {}
                        rchunk = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(rchunk, str) and rchunk:
                            reasoning_chars += len(rchunk)
                            if reasoning_chars > max_reasoning_chars:
                                raise RuntimeError("AI 思考过程超过 512KB 安全上限，已中止")
                        chunk = delta.get("content")
                        if isinstance(chunk, str) and chunk:
                            parts.append(chunk)
                            content_chars += len(chunk)
                            if content_chars > max_stream_bytes:
                                raise RuntimeError("AI 输出正文超过 512KB 安全上限，已中止")
                        elif isinstance(choices[0].get("message"), dict):
                            msg_c = choices[0]["message"].get("content")
                            if isinstance(msg_c, str) and msg_c:
                                parts.append(msg_c)
                                content_chars += len(msg_c)
                else:
                    raw_fallback.append(line)

            content = "".join(parts).strip()
            if not content and raw_fallback:
                joined = "\n".join(raw_fallback)
                try:
                    data = json.loads(joined)
                    u_fb = _extract_usage_tokens(data.get("usage"))
                    if u_fb is not None:
                        observed_usage = u_fb
                    choices = data.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        content = (choices[0].get("message") or {}).get("content") or ""
                except ValueError:
                    content = joined
            if not content:
                raise RuntimeError("AI 模型流式返回内容为空")
            parsed = _strip_json_response(content)
            call_ok = True
            return parsed
    except Exception as exc:
        err_brief = str(exc)[:200]
        raise
    finally:
        dur_ms = int((time.monotonic() - t0) * 1000)
        if observed_usage is not None:
            p_tok, c_tok, ch_tok = observed_usage
            est = False
        else:
            p_tok = max(1, (len(system_prompt) + len(user_prompt)) // 3)
            c_tok = max(0, (content_chars + reasoning_chars) // 3)
            ch_tok = 0
            est = True
        _record_llm_usage(
            stage=stage,
            model_tier=actual_tier,
            model_name=model_name,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cache_hit_tokens=ch_tok,
            duration_ms=dur_ms,
            success=call_ok,
            estimated=est,
            error_brief=err_brief,
            usage_ctx=usage_ctx,
        )


def _call_llm_text(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 55.0,
    reasoning_effort: str = "low",
    max_stream_bytes: int = 131072,
    model_tier: str = "fast",
    stage: str = "feishu_qa",
    usage_ctx: dict[str, Any] | None = None,
    images: list[str] | None = None,
) -> str:
    """Read-only plain-text streaming LLM call (prefers fast tier with transparent primary fallback)."""
    settings = _load_settings()
    has_distinct_fast = (str(model_tier) == "fast") and bool(str(settings.get("fast_model_name") or "").strip())
    tiers_to_try = ["fast", "primary"] if has_distinct_fast else ["primary"]
    last_exc: Exception | None = None
    for try_tier in tiers_to_try:
        try:
            return _call_llm_text_once(
                system_prompt,
                user_prompt,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
                max_stream_bytes=max_stream_bytes,
                model_tier=try_tier,
                stage=stage,
                usage_ctx=usage_ctx,
                images=images,
            )
        except Exception as exc:
            last_exc = exc
            if try_tier == "fast":
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _call_llm_text_once(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 55.0,
    reasoning_effort: str = "low",
    max_stream_bytes: int = 131072,
    model_tier: str = "fast",
    stage: str = "feishu_qa",
    usage_ctx: dict[str, Any] | None = None,
    images: list[str] | None = None,
) -> str:
    settings = _load_settings()
    base_url, model_name, api_key, eff, actual_tier = _resolve_llm_target(
        settings, model_tier=model_tier, reasoning_effort=reasoning_effort
    )
    if not base_url or not model_name:
        raise RuntimeError("系统尚未配置 AI 大模型接口或模型名称")
    url = base_url + "/chat/completions"
    user_content = feishu_multimodal.build_multimodal_user_content(user_prompt, images)
    body: dict[str, Any] = {
        "model": model_name,
        "temperature": 0.2,
        "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    if eff in ("none", "low", "medium", "high", "xhigh"):
        body["reasoning_effort"] = eff
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    per_read_timeout = min(45.0, max(12.0, float(timeout)))
    t0 = time.monotonic()
    deadline = t0 + float(timeout)
    observed_usage: tuple[int, int, int] | None = None
    content_chars = 0
    reasoning_chars = 0
    call_ok = False
    err_brief = ""
    try:
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        try:
            resp_cm = opener.open(req, timeout=per_read_timeout)
        except urllib.error.HTTPError as exc:
            has_multimodal = isinstance(body["messages"][1]["content"], list)
            if exc.code in (400, 422) and (has_multimodal or "stream_options" in body or "reasoning_effort" in body):
                body.pop("stream_options", None)
                body.pop("reasoning_effort", None)
                if has_multimodal:
                    body["messages"][1]["content"] = user_prompt
                req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
                resp_cm = opener.open(req, timeout=per_read_timeout)
            else:
                raise
        with resp_cm as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                observed_usage = _extract_usage_tokens(data.get("usage"))
                choices = data.get("choices") or []
                raw = (choices[0].get("message") or {}).get("content") or "" if choices and isinstance(choices[0], dict) else ""
                content_chars = len(str(raw))
                text = re.sub(r"<think>.*?</think>", "", str(raw), flags=re.DOTALL).strip()
                call_ok = True
                return text
            parts: list[str] = []
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"只读问答流式生成超过时限 ({int(timeout)}s)")
                raw_line = resp.readline(131072)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload_str = line[5:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    evt = json.loads(payload_str)
                except ValueError:
                    continue
                u_evt = _extract_usage_tokens(evt.get("usage"))
                if u_evt is not None:
                    observed_usage = u_evt
                choices = evt.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    rchunk = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(rchunk, str) and rchunk:
                        reasoning_chars += len(rchunk)
                        if reasoning_chars > 262144:
                            break
                    chunk = delta.get("content")
                    if isinstance(chunk, str) and chunk:
                        parts.append(chunk)
                        content_chars += len(chunk)
                        if content_chars > max_stream_bytes:
                            break
            text = re.sub(r"<think>.*?</think>", "", "".join(parts), flags=re.DOTALL).strip()
            if not text:
                raise RuntimeError("AI 模型返回内容为空")
            call_ok = True
            return text
    except Exception as exc:
        err_brief = str(exc)[:200]
        raise
    finally:
        dur_ms = int((time.monotonic() - t0) * 1000)
        if observed_usage is not None:
            p_tok, c_tok, ch_tok = observed_usage
            est = False
        else:
            p_tok = max(1, (len(system_prompt) + len(user_prompt)) // 3)
            c_tok = max(0, (content_chars + reasoning_chars) // 3)
            ch_tok = 0
            est = True
        _record_llm_usage(
            stage=stage,
            model_tier=actual_tier,
            model_name=model_name,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cache_hit_tokens=ch_tok,
            duration_ms=dur_ms,
            success=call_ok,
            estimated=est,
            error_brief=err_brief,
            usage_ctx=usage_ctx,
        )


def _feishu_notify(chat_id: str, text: str, mentions: list[tuple[str, str]] | None = None) -> None:
    """Best-effort native Feishu group message with `<at user_id="...">` mentions."""
    try:
        settings = _load_settings()
        app_id = str(settings.get("feishu_app_id") or "").strip()
        app_secret = str(settings.get("feishu_app_secret") or "").strip()
        if not app_id or not app_secret:
            return
        target_chat = (chat_id or "").strip()
        if not target_chat:
            chats = [c.strip() for c in str(settings.get("feishu_allowed_chats") or "").split(",") if c.strip()]
            # Prefer the latest configured group (e.g. external test group) if present
            target_chat = chats[-1] if chats else ""
        if not target_chat:
            return
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        tok_req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(tok_req, timeout=5) as resp:
            token = json.loads(resp.read().decode("utf-8")).get("tenant_access_token")
        if not token:
            return
        mention_prefix = ""
        if mentions:
            seen: set[str] = set()
            tags = []
            for oid, label in mentions:
                oid_s = str(oid or "").strip()
                if oid_s and oid_s.startswith("ou_") and oid_s not in seen:
                    seen.add(oid_s)
                    tags.append(f'<at user_id="{oid_s}">{label or oid_s}</at>')
            if tags:
                mention_prefix = " ".join(tags) + "\n"
        msg_body = {
            "receive_id": target_chat,
            "msg_type": "text",
            "content": json.dumps({"text": mention_prefix + text}, ensure_ascii=False),
        }
        send_req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=json.dumps(msg_body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(send_req, timeout=6):
            pass
    except Exception:
        pass


def _load_person_directory_map() -> dict[int, dict[str, Any]]:
    """Load global GitLab UID -> Feishu open_id directory (best-effort)."""
    try:
        with _db("console") as conn:
            rows = conn.execute(
                "SELECT gitlab_user_id, gitlab_username, display_name, feishu_open_id, email, notes, updated_at "
                "FROM person_directory ORDER BY gitlab_user_id ASC"
            ).fetchall()
        return {int(r["gitlab_user_id"]): dict(r) for r in rows}
    except Exception:
        return {}


def list_person_directory() -> list[dict[str, Any]]:
    return list(_load_person_directory_map().values())


def upsert_person_directory(
    *,
    gitlab_user_id: int,
    gitlab_username: str = "",
    display_name: str = "",
    feishu_open_id: str = "",
    email: str = "",
    notes: str = "",
) -> dict[str, Any]:
    gid = int(gitlab_user_id)
    if gid < 1:
        raise ValueError("GitLab UID 必须为正整数")
    foid = str(feishu_open_id or "").strip()
    if foid and not re.fullmatch(r"ou_[a-zA-Z0-9_-]{3,120}", foid):
        raise ValueError("飞书 Open ID 格式无效（需以 ou_ 开头）")
    uname = str(gitlab_username or "").strip()[:120]
    dname = str(display_name or uname or f"UID:{gid}").strip()[:120]
    with _db("control") as conn:
        row = conn.execute(
            """
            INSERT INTO person_directory (gitlab_user_id, gitlab_username, display_name, feishu_open_id, email, notes, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (gitlab_user_id) DO UPDATE SET
                gitlab_username = CASE WHEN EXCLUDED.gitlab_username <> '' THEN EXCLUDED.gitlab_username ELSE person_directory.gitlab_username END,
                display_name = CASE WHEN EXCLUDED.display_name <> '' THEN EXCLUDED.display_name ELSE person_directory.display_name END,
                feishu_open_id = EXCLUDED.feishu_open_id,
                email = EXCLUDED.email,
                notes = EXCLUDED.notes,
                updated_at = now()
            RETURNING gitlab_user_id, gitlab_username, display_name, feishu_open_id, email, notes, updated_at
            """,
            (gid, uname, dname, foid, str(email or "").strip()[:160], str(notes or "").strip()[:300]),
        ).fetchone()
    return dict(row)


def delete_person_directory(gitlab_user_id: int) -> bool:
    with _db("control") as conn:
        res = conn.execute("DELETE FROM person_directory WHERE gitlab_user_id = %s", (int(gitlab_user_id),))
        return bool(res.rowcount)


def seed_person_directory_from_projects() -> int:
    """Import existing GitLab UID <-> Feishu open_id mappings from registered project modules."""
    existing = _load_person_directory_map()
    count = 0
    for p in _load_registered_projects():
        cfg = p.get("current_config") or {}
        for mod in (cfg.get("modules") or []):
            if not isinstance(mod, dict):
                continue
            for rk in ("owner", "reviewer"):
                person = mod.get(rk) or {}
                if not isinstance(person, dict):
                    continue
                uid = person.get("id")
                if not isinstance(uid, int) or uid < 1:
                    continue
                foid = str(person.get("feishu_open_id") or "").strip()
                uname = str(person.get("username") or "").strip()
                dname = str(person.get("name") or uname).strip()
                cur = existing.get(uid)
                if cur and cur.get("feishu_open_id"):
                    continue
                if not foid and cur:
                    continue
                try:
                    saved = upsert_person_directory(
                        gitlab_user_id=uid,
                        gitlab_username=uname,
                        display_name=dname,
                        feishu_open_id=foid,
                        notes="自动从项目模块分工导入",
                    )
                    existing[uid] = saved
                    count += 1
                except Exception:
                    continue
    return count


def _normalize_app_group_row(raw: dict[str, Any]) -> dict[str, Any]:
    d = dict(raw)
    d["id"] = int(d["id"])
    d["feishu_chat_ids"] = [str(c).strip() for c in (d.get("feishu_chat_ids") or []) if str(c).strip()]
    pids: list[int] = []
    for x in (d.get("project_ids") or []):
        try:
            v = int(x)
            if v >= 1 and v not in pids:
                pids.append(v)
        except (TypeError, ValueError):
            continue
    d["project_ids"] = pids
    d["enabled"] = bool(d.get("enabled", True))
    return d


def _load_all_app_groups() -> list[dict[str, Any]]:
    try:
        with _db("console") as conn:
            rows = conn.execute(
                "SELECT id, code, name, description, feishu_chat_ids, project_ids, enabled, created_at, updated_at "
                "FROM app_groups ORDER BY id ASC"
            ).fetchall()
        return [_normalize_app_group_row(r) for r in rows]
    except Exception:
        return []


def _resolve_app_group_by_chat(chat_id: str) -> dict[str, Any] | None:
    cid = str(chat_id or "").strip()
    if not cid:
        return None
    for g in _load_all_app_groups():
        if g["enabled"] and cid in g["feishu_chat_ids"]:
            return g
    return None


def _resolve_app_group_by_id(group_id: int | None) -> dict[str, Any] | None:
    if not group_id:
        return None
    for g in _load_all_app_groups():
        if g["id"] == int(group_id):
            return g
    return None


def list_app_groups(
    *,
    role: str = "admin",
    gl_user: dict[str, Any] | None = None,
    gl_token: str | None = None,
    qa_app_group_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    groups = _load_all_app_groups()
    if role == "admin":
        return groups
    if role in ("qa", "pm", "operator"):
        if not qa_app_group_ids:
            return [g for g in groups if g["enabled"]]
        allowed = {int(x) for x in qa_app_group_ids}
        return [g for g in groups if g["enabled"] and g["id"] in allowed]
    if role == "member":
        allowed_pids = _user_accessible_project_ids(gl_user, gl_token)
        if allowed_pids is None:
            return [g for g in groups if g["enabled"]]
        return [g for g in groups if g["enabled"] and any(pid in allowed_pids for pid in g["project_ids"])]
    return []


def save_app_group(
    *,
    group_id: int | None = None,
    code: str,
    name: str,
    description: str = "",
    feishu_chat_ids: list[str] | None = None,
    project_ids: list[int] | None = None,
    enabled: bool = True,
    actor_name: str = "admin",
) -> dict[str, Any]:
    norm_code = str(code or "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", norm_code):
        raise ValueError("业务项目代号须为 2-16 位大写字母/数字/下划线/短横线，且以字母开头（如 CRM、FDE）")
    norm_name = str(name or "").strip()[:120]
    if not norm_name:
        raise ValueError("业务项目名称不能为空")
    chats: list[str] = []
    for raw_c in (feishu_chat_ids or []):
        c = str(raw_c or "").strip()
        if not c:
            continue
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]{3,120}", c):
            raise ValueError(f"飞书群 ID `{c}` 格式无效（需以 oc_ 开头）")
        if c not in chats:
            chats.append(c)
    pids: list[int] = []
    for x in (project_ids or []):
        v = int(x)
        if v >= 1 and v not in pids:
            pids.append(v)

    # Enforce 1 Feishu chat -> at most 1 enabled app group to prevent cross-project routing leaks
    if enabled and chats:
        for other in _load_all_app_groups():
            if group_id and other["id"] == int(group_id):
                continue
            if not other["enabled"]:
                continue
            overlap = sorted(set(chats) & set(other["feishu_chat_ids"]))
            if overlap:
                raise ValueError(f"飞书群 {', '.join(overlap)} 已绑定到业务项目「{other['name']} ({other['code']})」，同一群不能同时绑定两个项目")

    with _db("control") as conn:
        if group_id:
            row = conn.execute(
                """
                UPDATE app_groups
                SET code = %s, name = %s, description = %s, feishu_chat_ids = %s,
                    project_ids = %s, enabled = %s, updated_at = now()
                WHERE id = %s
                RETURNING id, code, name, description, feishu_chat_ids, project_ids, enabled, created_at, updated_at
                """,
                (norm_code, norm_name, str(description or "").strip()[:500], Jsonb(chats), Jsonb(pids), bool(enabled), int(group_id)),
            ).fetchone()
            if not row:
                raise ValueError("业务项目不存在")
        else:
            row = conn.execute(
                """
                INSERT INTO app_groups (code, name, description, feishu_chat_ids, project_ids, enabled)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, code, name, description, feishu_chat_ids, project_ids, enabled, created_at, updated_at
                """,
                (norm_code, norm_name, str(description or "").strip()[:500], Jsonb(chats), Jsonb(pids), bool(enabled)),
            ).fetchone()
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'console.app_group.save','ok',%s)",
            (actor_name, pids[0] if pids else 1, Jsonb({"app_group_id": int(row["id"]), "code": norm_code, "project_ids": pids, "feishu_chat_ids": chats})),
        )
    with _QA_CTX_LOCK:
        _QA_CTX_CACHE.clear()
    return _normalize_app_group_row(row)


def delete_app_group(group_id: int) -> bool:
    with _db("control") as conn:
        res = conn.execute("DELETE FROM app_groups WHERE id = %s", (int(group_id),))
    with _QA_CTX_LOCK:
        _QA_CTX_CACHE.clear()
    return bool(res.rowcount)


def ensure_default_app_group() -> dict[str, Any] | None:
    """Idempotently bootstrap default `FDE` workspace + backfill historical requirements & person directory."""
    groups = _load_all_app_groups()
    projects = _load_registered_projects()
    default_group = groups[0] if groups else None
    if not groups and projects:
        settings = _load_settings()
        raw_chats = str(settings.get("feishu_allowed_chats") or "")
        chats = [c.strip() for c in raw_chats.split(",") if c.strip().startswith("oc_")]
        pids = [int(p["id"]) for p in projects]
        default_group = save_app_group(
            code="FDE",
            name="FDE 试点验证项目",
            description="系统初始化自动归组的默认多仓业务项目，可在项目管理中随时编辑名称、仓库或绑定飞书群。",
            feishu_chat_ids=chats,
            project_ids=pids,
            enabled=True,
            actor_name="system-bootstrap",
        )
    if default_group:
        try:
            with _db("control") as conn:
                conn.execute("UPDATE requirements SET app_group_id = %s WHERE app_group_id IS NULL", (int(default_group["id"]),))
        except Exception:
            pass
    try:
        seed_person_directory_from_projects()
    except Exception:
        pass
    return default_group


def _project_people_mentions(project_config: dict[str, Any], role_key: str = "owner") -> list[tuple[str, str]]:
    """Collect (feishu_open_id, username) from project modules, prioritizing global person_directory."""
    pdir = _load_person_directory_map()
    out: list[tuple[str, str]] = []
    for mod in (project_config.get("modules") or []):
        if not isinstance(mod, dict):
            continue
        person = mod.get(role_key) or {}
        if not isinstance(person, dict):
            continue
        uid = person.get("id")
        dir_entry = pdir.get(int(uid)) if isinstance(uid, int) else None
        foid = str((dir_entry or {}).get("feishu_open_id") or person.get("feishu_open_id") or "").strip()
        uname = str((dir_entry or {}).get("gitlab_username") or person.get("username") or person.get("name") or "")
        if foid:
            out.append((foid, uname))
    return out


def _qa_mentions(app_group_id: int | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not product_runtime.enabled():
        return out
    try:
        with _db("console") as conn:
            rows = conn.execute(
                "SELECT display_name, username, feishu_open_id, app_group_ids FROM console_users "
                "WHERE role = 'qa' AND enabled = true AND feishu_open_id <> ''"
            ).fetchall()
        for r in rows:
            gids = [int(x) for x in (r.get("app_group_ids") or []) if str(x).isdigit()]
            if app_group_id and gids and int(app_group_id) not in gids:
                continue
            out.append((str(r["feishu_open_id"]), str(r["display_name"] or r["username"])))
    except Exception:
        pass
    return out


def _load_registered_projects() -> list[dict[str, Any]]:
    with _db("console") as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.gitlab_project_id, p.path, p.label,
                   h.version AS config_version, r.config AS current_config
            FROM projects p
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
            ORDER BY p.id ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def _infer_deploy_order(project: dict[str, Any]) -> int:
    cfg = project.get("current_config") or {}
    if isinstance(cfg.get("deploy_order"), int):
        return int(cfg["deploy_order"])
    hint = f"{project.get('path', '')} {project.get('label', '')}".lower()
    if any(k in hint for k in ("back", "api", "server", "backend", "后端")):
        return 10
    if any(k in hint for k in ("front", "web", "ui", "vue", "react", "前端")):
        return 20
    return 15


def _generate_requirement_code(code_prefix: str = "REQ") -> str:
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y%m%d")
    clean_p = re.sub(r"[^A-Z0-9_-]", "", str(code_prefix or "REQ").strip().upper())[:16] or "REQ"
    prefix = f"{clean_p}-{today}-"
    with _db("console") as conn:
        rows = conn.execute(
            "SELECT code FROM requirements WHERE code LIKE %s ORDER BY code DESC LIMIT 1",
            (prefix + "%",),
        ).fetchall()
    seq = 1
    if rows:
        tail = str(rows[0]["code"]).rsplit("-", 1)[-1]
        if tail.isdigit():
            seq = int(tail) + 1
    return f"{prefix}{seq:03d}"


def _classify_failure_kind(exc: Exception) -> str:
    """Classify failure as transient infra/timeout vs code/contract so infra faults never burn AI rounds."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    infra_markers = (
        "timeout", "timed out", "readtimeout", "urlerror", "connection reset",
        "remotedisconnected", "broken pipe", "http 429", "http 500", "http 502",
        "http 503", "http 504", "sse 流式", "流式传输", "安全上限", "temporary failure",
        "name or service not known",
    )
    if any(m in msg for m in infra_markers):
        return "infra"
    return "code"


def _sync_requirement_candidate(req_id: str) -> dict[str, Any] | None:
    """Create or match an immutable multi-repo integration Candidate (C1/C2...) for current verified SHAs.

    If a new SHA combination appears after QA signed off an earlier candidate, the old QA signoff is
    automatically invalidated (`superseded`) so unverified code can NEVER ride an old QA approval into main.
    """
    with _db("control") as conn:
        req = conn.execute(
            "SELECT id, code, contract_version, active_candidate_id, qa_signed_candidate_id FROM requirements WHERE id = %s",
            (req_id,),
        ).fetchone()
        if not req:
            return None
        subs = conn.execute(
            "SELECT project_id, current_head_sha, status FROM requirement_subtasks WHERE requirement_id = %s ORDER BY deploy_order ASC, project_id ASC",
            (req_id,),
        ).fetchall()
        if not subs or any(not str(s.get("current_head_sha") or "").strip() for s in subs):
            return None

        repo_shas = {str(int(s["project_id"])): str(s["current_head_sha"]).strip() for s in subs}
        c_ver = int(req.get("contract_version") or 1)
        existing = conn.execute(
            "SELECT * FROM requirement_candidates WHERE requirement_id = %s ORDER BY candidate_no DESC",
            (req_id,),
        ).fetchall()

        matched = None
        for cand in existing:
            if (cand.get("repo_shas") or {}) == repo_shas and int(cand.get("contract_version") or 1) == c_ver:
                matched = dict(cand)
                break

        if matched:
            cand_id = str(matched["id"])
            if str(req.get("active_candidate_id") or "") != cand_id:
                conn.execute(
                    "UPDATE requirements SET active_candidate_id = %s, updated_at = now() WHERE id = %s",
                    (cand_id, req_id),
                )
            return matched

        next_no = (int(existing[0]["candidate_no"]) + 1) if existing else 1
        cand_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO requirement_candidates
                (id, requirement_id, candidate_no, repo_shas, contract_version, audit_status, qa_status)
            VALUES (%s, %s, %s, %s, %s, 'pending', 'pending')
            """,
            (cand_id, req_id, next_no, Jsonb(repo_shas), c_ver),
        )
        old_signed_id = str(req.get("qa_signed_candidate_id") or "")
        if old_signed_id and old_signed_id != cand_id:
            conn.execute(
                "UPDATE requirement_candidates SET qa_status = 'superseded', updated_at = now() WHERE id = %s",
                (old_signed_id,),
            )
            conn.execute(
                "UPDATE requirements SET active_candidate_id = %s, qa_signed_candidate_id = NULL, updated_at = now() WHERE id = %s",
                (cand_id, req_id),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,'fde-system',%s,'v2.candidate.superseded','ok',%s)",
                (int(subs[0]["project_id"]), Jsonb({"requirement_id": req_id, "old_signed_candidate_id": old_signed_id, "new_candidate_id": cand_id, "new_candidate_no": next_no})),
            )
        else:
            conn.execute(
                "UPDATE requirements SET active_candidate_id = %s, updated_at = now() WHERE id = %s",
                (cand_id, req_id),
            )
        return {
            "id": cand_id,
            "requirement_id": req_id,
            "candidate_no": next_no,
            "repo_shas": repo_shas,
            "contract_version": c_ver,
            "audit_status": "pending",
            "qa_status": "pending",
            "qa_signoff": {},
        }


def _collect_peer_repo_snapshots(req_id: str, exclude_subtask_id: str) -> list[dict[str, Any]]:
    """Collect read-only implemented diffs from sibling repos (e.g. backend -> frontend handoff)."""
    try:
        with _db("console") as conn:
            peers = conn.execute(
                """
                SELECT s.id, s.project_id, s.branch_name, s.current_head_sha, s.status, s.deploy_order,
                       p.gitlab_project_id, p.label AS project_label, p.path AS project_path,
                       rev.config AS project_config
                FROM requirement_subtasks s
                JOIN projects p ON p.id = s.project_id
                LEFT JOIN project_config_heads h ON h.project_id = p.id
                LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
                WHERE s.requirement_id = %s AND s.id <> %s AND s.current_head_sha <> ''
                ORDER BY s.deploy_order ASC, s.project_id ASC
                """,
                (req_id, exclude_subtask_id),
            ).fetchall()
        out = []
        for p in peers:
            cfg = p.get("project_config") or {}
            default_branch = str(cfg.get("default_branch") or "main")
            diffs, _ = _cached_compare_diff(
                int(p["gitlab_project_id"]),
                default_branch,
                str(p["branch_name"]),
                str(p["current_head_sha"]),
            )
            impl_diffs = [
                d for d in diffs
                if not str(d.get("new_path") or "").startswith("tests/") and not str(d.get("new_path") or "").endswith(".md")
            ]
            if not impl_diffs:
                impl_diffs = diffs[:3]
            out.append({
                "project_id": int(p["project_id"]),
                "project_label": p["project_label"],
                "project_path": p["project_path"],
                "deploy_order": int(p["deploy_order"]),
                "status": p["status"],
                "head_sha": str(p["current_head_sha"])[:12],
                "implemented_diffs": [
                    {
                        "path": str(d.get("new_path") or d.get("old_path") or ""),
                        "diff": str(d.get("diff") or "")[:4000],
                    }
                    for d in impl_diffs[:6]
                ],
            })
        return out
    except Exception:
        return []


def _start_initial_subtasks_dag(req_id: str, actor_name: str) -> tuple[list[str], list[str]]:
    """Launch Wave 1 (lowest deploy_order, e.g. backend=10) first; hold downstream waves (frontend=20) as waiting_upstream."""
    with _db("control") as conn:
        subs = conn.execute(
            "SELECT id, deploy_order, status FROM requirement_subtasks WHERE requirement_id = %s ORDER BY deploy_order ASC, project_id ASC",
            (req_id,),
        ).fetchall()
        if not subs:
            return [], []
        orders = sorted({int(s["deploy_order"]) for s in subs})
        min_order = orders[0]
        use_dag = len(orders) >= 2
        launch_ids: list[str] = []
        waiting_ids: list[str] = []
        for s in subs:
            sid = str(s["id"])
            if use_dag and int(s["deploy_order"]) > min_order:
                waiting_ids.append(sid)
                conn.execute(
                    "UPDATE requirement_subtasks SET status = 'waiting_upstream', last_error = '', last_failure_kind = '', updated_at = now() WHERE id = %s",
                    (sid,),
                )
            else:
                launch_ids.append(sid)
                conn.execute(
                    "UPDATE requirement_subtasks SET status = 'ai_working', last_error = '', last_failure_kind = '', updated_at = now() WHERE id = %s",
                    (sid,),
                )
    for sid in launch_ids:
        launch_subtask_ai_async(sid, trigger_type="initial", actor_name=actor_name, feedback_text="")
    return launch_ids, waiting_ids


def _maybe_launch_downstream_subtasks(req_id: str, actor_name: str) -> list[str]:
    """Unblock and launch waiting_upstream subtasks once all upstream deploy_order waves have verified code."""
    ready_states = ("owner_review", "merged_to_dev", "main_mr_open", "merged_to_main")
    to_launch: list[str] = []
    with _db("control") as conn:
        subs = conn.execute(
            "SELECT id, deploy_order, status, current_head_sha FROM requirement_subtasks WHERE requirement_id = %s ORDER BY deploy_order ASC, project_id ASC",
            (req_id,),
        ).fetchall()
        if not subs:
            return []
        for s in subs:
            if s["status"] != "waiting_upstream":
                continue
            my_order = int(s["deploy_order"])
            upstreams = [u for u in subs if int(u["deploy_order"]) < my_order]
            if upstreams and all(u["status"] in ready_states and str(u.get("current_head_sha") or "").strip() for u in upstreams):
                sid = str(s["id"])
                conn.execute(
                    "UPDATE requirement_subtasks SET status = 'ai_working', last_error = '', last_failure_kind = '', updated_at = now() WHERE id = %s",
                    (sid,),
                )
                to_launch.append(sid)
    for sid in to_launch:
        launch_subtask_ai_async(
            sid,
            trigger_type="initial",
            actor_name=actor_name,
            feedback_text="上游后端仓已落地并通过单测，请严格参照锁定契约与 peer_repos_implemented_snapshot 中的后端真实实现完成前端对齐开发。",
        )
    return to_launch


def _plan_with_llm(
    title: str,
    description: str,
    projects: list[dict[str, Any]],
    selected_project_ids: list[int] | None,
    *,
    cancel_check: Any = None,
) -> dict[str, Any]:
    """Use streaming LLM to split requirement into repo subtasks, strong api_contract, acceptance_criteria & assumptions."""
    skill_library = engineering_assets.load_skill_library()
    req_full_text = f"{title}\n{description}"
    mm_ctx = feishu_multimodal.enrich_context(req_full_text, _load_settings())
    if mm_ctx["ok_docs"]:
        req_full_text = req_full_text + "\n" + "\n".join(d["content"][:3000] for d in mm_ctx["ok_docs"])
    repo_summaries = []
    for p in projects:
        cfg = p.get("current_config") or {}
        raw_files = _gitlab_repo_files(int(p["gitlab_project_id"]), cfg.get("default_branch") or "main", allowed_paths=cfg.get("allowed_paths") or [])
        files, omitted_assets = repo_context.filter_prompt_files(raw_files, hint_text=req_full_text)
        eng_ctx = engineering_assets.assemble_project_context(
            project_cfg=cfg,
            project_label=str(p["label"]),
            project_path=str(p["path"]),
            repo_files=files,
            requirement_text=req_full_text,
            skill_library=skill_library,
        )
        entry: dict[str, Any] = {
            "project_id": int(p["id"]),
            "path": p["path"],
            "label": p["label"],
            "allowed_paths": cfg.get("allowed_paths") or [],
            "files": list(files.keys())[:200],
            "omitted_static_assets_count": len(omitted_assets),
            "repo_map": repo_context.build_repo_map(files, max_chars=8000),
            "snippets": repo_context.select_planner_snippets(files, hint_text=req_full_text, max_files=6, per_file_chars=1200),
        }
        if eng_ctx["engineering_rules"]:
            entry["engineering_rules"] = eng_ctx["engineering_rules"][:2000]
        if eng_ctx["business_rules"]:
            entry["business_rules"] = eng_ctx["business_rules"][:2000]
        if eng_ctx["reusable_catalog"]:
            entry["reusable_methods_catalog"] = eng_ctx["reusable_catalog"][:20]
        if eng_ctx["active_skills"]:
            entry["active_skills"] = [
                {"name": s["name"], "instructions": s["instructions"][:500]}
                for s in eng_ctx["active_skills"][:4]
            ]
        repo_summaries.append(entry)

    if selected_project_ids:
        target_hint = f"用户已显式指定涉及的项目 ID 列表：{selected_project_ids}（请严格围绕这些项目制定方案与契约）。"
    else:
        target_hint = "请根据业务需求与仓库代码，自动判断需要修改哪些项目（单仓或前后端多仓联动）。"

    system_prompt = (
        "你是企业级全栈研发架构师。请将业务需求拆解为跨仓库执行计划，并输出【可执行级强契约（api_contract）】、【验收条件清单（acceptance_criteria）】和【默认假设清单（assumptions）】。\n"
        "核心要求：\n"
        "1. 凡涉及表单/接口字段，必须把每个字段的 name、type、required、min/max、max_length、展示顺序 field_order、错误码与 boundary_cases（精选 6-8 条核心高价值前后端共用边界用例，避免冗长重复）全部明确写死，绝不留模糊口径。\n"
        "2. 若原始需求存在未说明的细节（如字段顺序、最小值 0 还是 1、最大长度等），请你按最佳业务常识统一拍板写入契约，并把这些自动拍板的决策逐条列在 `assumptions` 中，便于负责人初审时一眼核对。\n"
        "3. `acceptance_criteria` 列出 3-5 条清晰、可验证的业务验收条件；除非需求明确要求，不要在 subtask spec 中要求重写 README.md 以节省生成耗时与 Token。\n"
        "4. 【重要安全规范】主干分支已有的任何 `tests/` 测试文件均为只读基线（严禁修改）；在 `subtask spec` 中严禁要求修改现有测试文件，新增回归测试一律要求新建独立文件 `tests/test_auto_<英文功能名>.py`。\n"
        "5. 【精准选仓，禁止挂空仓】若某仓库完全不需要修改业务代码或新增接口（例如纯前端浏览器端下载/排序/筛选/UI 改动，现有后端接口已完全满足），**严禁将该仓库列入 `subtasks`**，也不要为了凑数让无需改动的仓库去写空测试！仅在确实需要前后端联动改动接口/字段时才同时包含多个仓库。\n"
        "6. 【FR-001 工程与业务规范 + 公共方法优先复用】若仓库提供 `engineering_rules`、`business_rules`、`reusable_methods_catalog` 或 `active_skills`，契约设计与 `subtask spec` 必须严格遵守这些规范，并在 `spec` 中明确指明优先复用哪些现有公共方法、禁止重复造轮子。\n"
        "严格输出 JSON 对象，不要包含 Markdown 解释文字：\n"
        "{\n"
        '  "summary": "整体实现方案一句话摘要",\n'
        '  "acceptance_criteria": [\n'
        '    {"id": "AC-1", "category": "functional", "text": "清晰可验证的验收条件"}\n'
        "  ],\n"
        '  "assumptions": [\n'
        '    {"topic": "字段边界/顺序等未明确项", "choice": "统一采用的默认约定", "reason": "简明理由"}\n'
        "  ],\n"
        '  "api_contract": {\n'
        '    "summary": "前后端统一接口与字段约定概要",\n'
        '    "field_order": ["name", "quantity", "unit", "message"],\n'
        '    "endpoints": [{\n'
        '      "method": "POST", "path": "/api/...",\n'
        '      "request_fields": [{"name": "quantity", "type": "integer", "required": true, "min": 1, "max": 1000000, "max_length": null, "example": 1}],\n'
        '      "response_fields": [{"name": "id", "type": "integer"}],\n'
        '      "error_responses": [{"status": 400, "body": {"error": "..."}, "when": "校验失败"}],\n'
        '      "notes": ""\n'
        "    }],\n"
        '    "boundary_cases": [\n'
        '      {"name": "quantity_zero_rejected", "input": {"quantity": 0}, "expect_valid": false, "http_status": 400, "note": "前后端统一拒绝0"}\n'
        "    ],\n"
        '    "shared_conventions": ["字段名、上下限、最大长度、错误码、顺序等两端必须完全一致的约定"]\n'
        "  },\n"
        '  "subtasks": [\n'
        '    {"project_id": 2, "deploy_order": 10, "spec": "该仓库具体修改要点、契约字段落地要求与必须覆盖的边界测试"}\n'
        "  ]\n"
        "}"
    )
    plan_usr_obj: dict[str, Any] = {
        "requirement_title": title,
        "requirement_description": description,
        "instruction": target_hint,
        "registered_projects": repo_summaries,
    }
    if mm_ctx["ok_docs"]:
        plan_usr_obj["feishu_prd_docs"] = [
            {"title": d["title"], "url": d["url"], "content": d["content"]}
            for d in mm_ctx["ok_docs"]
        ]
    if mm_ctx["doc_warnings"]:
        plan_usr_obj["feishu_doc_warnings"] = mm_ctx["doc_warnings"]
    user_prompt = json.dumps(plan_usr_obj, ensure_ascii=False)
    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            plan = _call_llm_json(
                system_prompt,
                user_prompt,
                timeout=210.0,
                stream=True,
                cancel_check=cancel_check,
                model_tier="primary",
                stage="plan_contract",
                images=mm_ctx["image_data_urls"] or None,
            )
            valid_pids = {int(p["id"]) for p in projects}
            raw_subs = plan.get("subtasks") or []
            subs = []
            seen_pids: set[int] = set()
            for item in raw_subs:
                if not isinstance(item, dict):
                    continue
                pid = item.get("project_id")
                if isinstance(pid, int) and pid in valid_pids and pid not in seen_pids:
                    if selected_project_ids and pid not in selected_project_ids:
                        continue
                    seen_pids.add(pid)
                    subs.append({
                        "project_id": pid,
                        "deploy_order": int(item.get("deploy_order") or _infer_deploy_order(next(p for p in projects if int(p["id"]) == pid))),
                        "spec": str(item.get("spec") or f"根据需求「{title}」完成本仓代码修改并补充单元测试。"),
                    })
            if selected_project_ids:
                for pid in selected_project_ids:
                    if pid in valid_pids and pid not in seen_pids:
                        proj = next(p for p in projects if int(p["id"]) == pid)
                        subs.append({
                            "project_id": pid,
                            "deploy_order": _infer_deploy_order(proj),
                            "spec": f"根据需求「{title}」及接口契约完成「{proj['label']}」修改与单元测试。",
                        })
            elif len(subs) >= 2:
                # Filter out no-op repos when the planner explicitly stated no code change is needed
                noop_markers = ("不要求修改", "无需修改", "不需要修改", "不改动代码", "零改动")
                real_subs = [
                    s for s in subs
                    if not any(mk in str(s.get("spec") or "")[:120] for mk in noop_markers)
                ]
                if real_subs:
                    subs = real_subs
            if not subs:
                raise ValueError("empty subtasks from planner")
            contract = plan.get("api_contract") if isinstance(plan.get("api_contract"), dict) else {}
            contract.setdefault("summary", str(plan.get("summary") or title))
            contract.setdefault("endpoints", [])
            contract.setdefault("shared_conventions", [])
            contract.setdefault("boundary_cases", [])
            contract["planning_failed"] = False
            raw_ac = plan.get("acceptance_criteria") if isinstance(plan.get("acceptance_criteria"), list) else []
            ac_list = []
            for idx, item in enumerate(raw_ac[:10], 1):
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    ac_list.append({
                        "id": str(item.get("id") or f"AC-{idx}")[:16],
                        "category": str(item.get("category") or "functional")[:24],
                        "text": str(item.get("text")).strip()[:300],
                    })
                elif isinstance(item, str) and item.strip():
                    ac_list.append({"id": f"AC-{idx}", "category": "functional", "text": item.strip()[:300]})
            raw_assump = plan.get("assumptions") if isinstance(plan.get("assumptions"), list) else []
            assump_list = []
            for item in raw_assump[:8]:
                if isinstance(item, dict) and str(item.get("choice") or "").strip():
                    assump_list.append({
                        "topic": str(item.get("topic") or "默认约定")[:80],
                        "choice": str(item.get("choice")).strip()[:200],
                        "reason": str(item.get("reason") or "")[:240],
                    })
            return {
                "api_contract": contract,
                "acceptance_criteria": ac_list,
                "assumptions": assump_list,
                "subtasks": subs,
                "planning_failed": False,
            }
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, TimeoutError):
                break
            time.sleep(1.5)

    chosen = [p for p in projects if (not selected_project_ids or int(p["id"]) in selected_project_ids)]
    if not chosen:
        chosen = projects[:1]
    is_multi = len(chosen) >= 2
    err_name = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "UnknownError"
    return {
        "api_contract": {
            "summary": f"{title}（跨仓强契约规划失败：{type(last_exc).__name__ if last_exc else 'Error'}，已暂停开工避免前后端盲写）" if is_multi else f"{title}（单仓快速模式）",
            "endpoints": [],
            "shared_conventions": ["保持现有 API 向后兼容，所有变更附带单元测试"],
            "boundary_cases": [],
            "planning_failed": is_multi,
            "planning_error": err_name[:300] if is_multi else "",
        },
        "acceptance_criteria": [
            {"id": "AC-1", "category": "functional", "text": f"完成需求「{title}」核心功能并通过所有单元测试"}
        ],
        "assumptions": [],
        "subtasks": [
            {
                "project_id": int(p["id"]),
                "deploy_order": _infer_deploy_order(p),
                "spec": f"结合需求「{title}」与说明：\n{description}\n完成「{p['label']}」仓库改造并补充自动化单测。",
            }
            for p in chosen
        ],
        "planning_failed": is_multi,
    }


def create_requirement(
    *,
    title: str,
    description: str,
    project_ids: list[int] | None = None,
    app_group_id: int | None = None,
    reporter_name: str = "admin",
    reporter_open_id: str = "",
    source_chat_id: str = "",
) -> dict[str, Any]:
    projects = _load_registered_projects()
    enabled_projects = [p for p in projects if (p.get("current_config") or {}).get("enabled", True)]
    if not enabled_projects:
        enabled_projects = projects
    if not enabled_projects:
        raise ValueError("尚未登记任何 GitLab 代码仓库，请先在「项目管理」中接入仓库")

    app_group = _resolve_app_group_by_id(app_group_id) or (_resolve_app_group_by_chat(source_chat_id) if source_chat_id else None)
    if app_group and app_group.get("project_ids"):
        scoped = [p for p in enabled_projects if int(p["id"]) in set(app_group["project_ids"])]
        if scoped:
            enabled_projects = scoped
        if not source_chat_id and app_group.get("feishu_chat_ids"):
            source_chat_id = str(app_group["feishu_chat_ids"][0])

    req_id = str(uuid4())
    code_prefix = str(app_group["code"]) if app_group else "REQ"
    code = _generate_requirement_code(code_prefix)
    branch_name = f"fde/{code.lower()}"
    settings = _load_settings()
    require_approval = bool(settings.get("require_contract_approval", False))
    max_iters = max(1, min(15, int(settings.get("max_ai_iterations") or 5)))

    _plan_t0 = time.monotonic()
    _plan_started = _iso_now()
    plan = _plan_with_llm(title, description, enabled_projects, project_ids or None)
    _plan_ms = int((time.monotonic() - _plan_t0) * 1000)
    # Never let multi-repo subtasks blindly start coding on a failed/empty contract!
    pause_for_contract = require_approval or bool(plan.get("planning_failed"))
    initial_status = "contract_review" if pause_for_contract else "in_dev"

    subtask_ids: list[str] = []
    proj_map = {int(p["id"]): p for p in enabled_projects}
    with _db("control") as conn:
        conn.execute(
            """
            INSERT INTO requirements
                (id, code, title, description, status, api_contract,
                 acceptance_criteria, assumptions, contract_version,
                 contract_approved_by, contract_approved_at,
                 source_chat_id, reporter_name, reporter_open_id, app_group_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s)
            """,
            (
                req_id,
                code,
                title.strip()[:200],
                description.strip(),
                initial_status,
                Jsonb(plan["api_contract"]),
                Jsonb(plan.get("acceptance_criteria") or []),
                Jsonb(plan.get("assumptions") or []),
                "" if pause_for_contract else "auto-approved",
                None if pause_for_contract else datetime.datetime.now(datetime.timezone.utc),
                source_chat_id,
                reporter_name,
                reporter_open_id,
                int(app_group["id"]) if app_group else None,
            ),
        )
        for sub in plan["subtasks"]:
            sid = str(uuid4())
            subtask_ids.append(sid)
            proj = proj_map[sub["project_id"]]
            cfg = proj.get("current_config") or {}
            default_branch = cfg.get("default_branch") or "main"
            st_b, b_data = _gitlab_api(
                "GET",
                f"/api/v4/projects/{proj['gitlab_project_id']}/repository/branches/{urllib.parse.quote(default_branch, safe='')}",
            )
            base_sha = str((b_data.get("commit") or {}).get("id") or "") if st_b == 200 and isinstance(b_data, dict) else ""
            conn.execute(
                """
                INSERT INTO requirement_subtasks
                    (id, requirement_id, project_id, branch_name, base_main_sha,
                     current_head_sha, execution_owner, iteration_count, max_iterations,
                     subtask_spec, status, deploy_order)
                VALUES (%s, %s, %s, %s, %s, '', 'ai', 0, %s, %s, 'queued', %s)
                """,
                (
                    sid,
                    req_id,
                    sub["project_id"],
                    branch_name,
                    base_sha,
                    max_iters,
                    sub["spec"],
                    sub["deploy_order"],
                ),
            )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.create','ok',%s)",
            (
                reporter_name,
                plan["subtasks"][0]["project_id"],
                Jsonb({"requirement_id": req_id, "code": code, "subtask_count": len(subtask_ids), "pause_for_contract": pause_for_contract, "planning_failed": bool(plan.get("planning_failed"))}),
            ),
        )

    _record_step_timing(
        req_id,
        step_key="plan_contract",
        label="AI 跨仓规划与强契约生成",
        duration_ms=_plan_ms,
        status="failed" if plan.get("planning_failed") else "ok",
        project_id=plan["subtasks"][0]["project_id"],
        detail=f"涉及 {len(plan['subtasks'])} 个仓库" + ("（规划失败已暂停）" if plan.get("planning_failed") else ""),
        started_at=_plan_started,
    )

    if pause_for_contract:
        mentions: list[tuple[str, str]] = []
        for sub in plan["subtasks"]:
            mentions.extend(_project_people_mentions(proj_map[sub["project_id"]].get("current_config") or {}, "owner"))
        reason_tip = (
            "跨仓强契约生成暂时超时，已自动暂停避免前后端盲写，请在看板点击「🔁 重新生成强契约」重试。"
            if plan.get("planning_failed")
            else "当前处于「待确认接口契约」状态，请代码负责人登录 FDE 需求协同看板确认契约后启动 AI 开发。"
        )
        _feishu_notify(
            source_chat_id,
            f"📋 [FDE 需求单 {code}] 跨仓规划通知：{title}\n"
            f"涉及仓库：{', '.join(proj_map[s['project_id']]['label'] for s in plan['subtasks'])}\n"
            f"{reason_tip}",
            mentions=mentions,
        )
    else:
        _start_initial_subtasks_dag(req_id, reporter_name)

    return {"id": req_id, "code": code}


def replan_requirement(req_id: str, *, actor_name: str, auto_start: bool = False) -> dict[str, Any]:
    """Re-run streaming LLM planning to regenerate strong api_contract, acceptance_criteria & assumptions."""
    with _db("console") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        subs = conn.execute("SELECT project_id FROM requirement_subtasks WHERE requirement_id = %s", (req_id,)).fetchall()
    projects = _load_registered_projects()
    pids = [int(s["project_id"]) for s in subs]
    _rp_t0 = time.monotonic()
    _rp_started = _iso_now()
    plan = _plan_with_llm(req["title"], req["description"], projects, pids or None)
    _record_step_timing(
        req_id,
        step_key="plan_contract",
        label="重新生成跨仓强契约",
        duration_ms=int((time.monotonic() - _rp_t0) * 1000),
        status="failed" if plan.get("planning_failed") else "ok",
        project_id=pids[0] if pids else 1,
        detail=f"涉及 {len(plan['subtasks'])} 个仓库",
        started_at=_rp_started,
    )
    if plan.get("planning_failed"):
        err_detail = str(plan["api_contract"].get("planning_error") or "模型暂时超时")
        try:
            with _db("control") as conn:
                cur_contract = dict(req.get("api_contract") or {})
                cur_contract["planning_failed"] = True
                cur_contract["planning_error"] = err_detail[:300]
                conn.execute(
                    "UPDATE requirements SET api_contract = %s, updated_at = now() WHERE id = %s",
                    (Jsonb(cur_contract), req_id),
                )
        except Exception:
            pass
        raise RuntimeError(f"重新生成跨仓强契约失败：{err_detail}，请稍后重试")
    next_ver = int(req.get("contract_version") or 1) + 1
    with _db("control") as conn:
        conn.execute(
            """
            UPDATE requirements
            SET api_contract = %s,
                acceptance_criteria = %s,
                assumptions = %s,
                contract_version = %s,
                updated_at = now()
            WHERE id = %s
            """,
            (
                Jsonb(plan["api_contract"]),
                Jsonb(plan.get("acceptance_criteria") or []),
                Jsonb(plan.get("assumptions") or []),
                next_ver,
                req_id,
            ),
        )
        for sub in plan["subtasks"]:
            conn.execute(
                "UPDATE requirement_subtasks SET subtask_spec = %s, updated_at = now() WHERE requirement_id = %s AND project_id = %s",
                (sub["spec"], req_id, sub["project_id"]),
            )
    if auto_start and req["status"] == "contract_review":
        with _db("control") as conn:
            conn.execute(
                "UPDATE requirements SET status = 'in_dev', contract_approved_by = %s, contract_approved_at = now(), updated_at = now() WHERE id = %s",
                (actor_name, req_id),
            )
        _start_initial_subtasks_dag(req_id, actor_name)
    return {"id": req_id}


_REPLAN_LOCK = threading.Lock()
_REPLAN_INFLIGHT: dict[str, dict[str, Any]] = {}


def get_replan_inflight(req_id: str) -> dict[str, Any] | None:
    """Return active async replan info (backed by durable `v2_worker_jobs` with in-process fallback)."""
    rid = str(req_id)
    q_info = v2_queue.get_active_job("replan_requirement", requirement_id=rid)
    if q_info:
        return q_info
    now_m = time.monotonic()
    with _REPLAN_LOCK:
        info = _REPLAN_INFLIGHT.get(rid)
        if not info:
            return None
        elapsed = max(0, int(now_m - float(info.get("started_mono") or now_m)))
        if elapsed > 600:
            _REPLAN_INFLIGHT.pop(rid, None)
            return None
        return {
            "active": True,
            "started_at": str(info.get("started_at") or ""),
            "elapsed_sec": elapsed,
            "actor_name": str(info.get("actor_name") or ""),
        }


def start_replan_requirement_async(req_id: str, *, actor_name: str, auto_start: bool = False) -> dict[str, Any]:
    """Validate requirement and enqueue durable async replan job (or fallback daemon thread)."""
    rid = str(req_id)
    with _db("console") as conn:
        req = conn.execute("SELECT id, status FROM requirements WHERE id = %s", (rid,)).fetchone()
    if not req:
        raise ValueError("需求单不存在")
    started_iso = _iso_now()
    if v2_queue.durable_queue_enabled():
        jid, existing = v2_queue.enqueue_unique_job(
            "replan_requirement",
            {"req_id": rid, "actor_name": actor_name, "auto_start": bool(auto_start)},
            requirement_id=rid,
            max_attempts=1,
        )
        if existing:
            raise RuntimeError(f"后台正在重新生成跨仓强契约（操作人 {existing.get('actor_name') or '研发'}，已运行 {existing.get('elapsed_sec', 0)}s），请稍候")
        return {"started": True, "job_id": jid, "started_at": started_iso, "durable": True}

    now_m = time.monotonic()
    with _REPLAN_LOCK:
        existing = _REPLAN_INFLIGHT.get(rid)
        if existing and (now_m - float(existing.get("started_mono") or now_m)) <= 600:
            el = max(0, int(now_m - float(existing.get("started_mono") or now_m)))
            raise RuntimeError(f"后台正在重新生成跨仓强契约（操作人 {existing.get('actor_name') or '研发'}，已运行 {el}s），请稍候")
        _REPLAN_INFLIGHT[rid] = {"started_mono": now_m, "started_at": started_iso, "actor_name": actor_name}

    def _runner() -> None:
        try:
            replan_requirement(rid, actor_name=actor_name, auto_start=auto_start)
        except Exception:
            pass
        finally:
            with _REPLAN_LOCK:
                _REPLAN_INFLIGHT.pop(rid, None)

    threading.Thread(target=_runner, name=f"fde-replan-{rid[:8]}", daemon=True).start()
    return {"started": True, "started_at": started_iso, "durable": False}


def extend_subtask_iterations(
    subtask_id: str,
    *,
    actor_name: str,
    extra_rounds: int = 3,
    auto_retry: bool = True,
    feedback_text: str = "",
) -> dict[str, Any]:
    """Grant extra AI iteration rounds to a subtask that hit max_iterations and optionally trigger AI immediately."""
    extra = max(1, min(10, int(extra_rounds or 3)))
    with _db("control") as conn:
        sub = conn.execute("SELECT * FROM requirement_subtasks WHERE id = %s", (subtask_id,)).fetchone()
        if not sub:
            raise ValueError("子任务不存在")
        new_max = min(30, max(int(sub.get("max_iterations") or 5), int(sub.get("iteration_count") or 0)) + extra)
        next_status = "ai_working" if auto_retry else ("owner_review" if sub.get("last_verified_sha") else sub["status"])
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET max_iterations = %s,
                execution_owner = 'ai',
                status = %s,
                last_error = '',
                last_failure_kind = '',
                updated_at = now()
            WHERE id = %s
            """,
            (new_max, next_status, subtask_id),
        )
        req_id = str(sub["requirement_id"])
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.subtask.extend_iterations','ok',%s)",
            (actor_name, int(sub["project_id"]), Jsonb({"subtask_id": subtask_id, "new_max_iterations": new_max, "auto_retry": auto_retry})),
        )
    if auto_retry:
        launch_subtask_ai_async(
            subtask_id,
            trigger_type="owner_reject" if feedback_text.strip() else "initial",
            actor_name=actor_name,
            feedback_text=feedback_text.strip(),
        )
    return {"id": req_id}


def approve_contract_and_start(
    req_id: str,
    *,
    actor_name: str,
    api_contract: dict[str, Any] | None = None,
    subtask_specs: dict[str, str] | None = None,
) -> dict[str, Any]:
    with _db("control") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if req["status"] != "contract_review":
            raise ValueError(f"当前状态为 {req['status']}，仅「待确认契约 (contract_review)」状态可执行确认开工")
        new_contract = api_contract if isinstance(api_contract, dict) else (req.get("api_contract") or {})
        new_contract["planning_failed"] = False
        conn.execute(
            """
            UPDATE requirements
            SET status = 'in_dev', api_contract = %s,
                contract_approved_by = %s, contract_approved_at = now(), updated_at = now()
            WHERE id = %s
            """,
            (Jsonb(new_contract), actor_name, req_id),
        )
        subs = conn.execute("SELECT id FROM requirement_subtasks WHERE requirement_id = %s", (req_id,)).fetchall()
        for r in subs:
            sid = str(r["id"])
            extra_spec = (subtask_specs or {}).get(sid)
            if extra_spec is not None:
                conn.execute(
                    "UPDATE requirement_subtasks SET subtask_spec = %s, updated_at = now() WHERE id = %s",
                    (extra_spec.strip(), sid),
                )
    _start_initial_subtasks_dag(req_id, actor_name)
    return {"id": req_id}


def _sandbox_runtime_info() -> dict[str, Any]:
    """Report actual binaries available inside the isolated sandbox so AI never invokes missing tools like node."""
    bins = {name: bool(shutil.which(name)) for name in ("python3", "node", "npm", "go")}
    note = (
        "当前沙盒仅含 Python3 标准库环境（无 node/npm/浏览器），前端测试严禁调用 subprocess(['node', ...])，请纯用 Python 标准库（unittest / html.parser / re / pathlib）校验 HTML/JS/CSS。"
        if not bins["node"]
        else "当前无网隔离沙盒已内置 python3 与 node（无外网/无未安装第三方 npm 包/无浏览器），前端单测可优先使用 Python 标准库或 node --check / node -e 校验 JS 语法与纯函数逻辑，严禁访问网络或引入未安装的 npm 依赖。"
    )
    return {"available_tools": bins, "note": note}


def _run_supervisor_sandbox_tests(files: dict[str, str], command: list[str], *, timeout_seconds: int = 45) -> tuple[bool, str] | None:
    """FR-002: Dispatch v2 unit tests to the networkless read-only `fde-resident-supervisor` Docker sandbox & verify HMAC receipt."""
    import hmac as _hmac
    import os as _os
    if not product_runtime.enabled():
        return None
    if _os.getenv("FDE_V2_SUPERVISOR_SANDBOX", "1").strip().lower() in ("0", "false", "off", "no"):
        return None
    try:
        from .container_transport import secret as _decode_role_secret
        sup_cfg = product_runtime.read_role("supervisor")
        service_origin = str(sup_cfg.get("service_origin") or "http://fde-resident-supervisor:8000").rstrip("/")
        broker_auth_hex = _decode_role_secret(sup_cfg["broker_auth"]).hex()
        signing_key = _decode_role_secret(sup_cfg["signing_key"])
        host_hdr = urllib.parse.urlsplit(service_origin).netloc
        payload_bytes = json.dumps(
            {"files": files, "command": command, "timeout_seconds": int(timeout_seconds)},
            ensure_ascii=False,
        ).encode("utf-8")
        if len(payload_bytes) > 5 * 1024 * 1024:
            return None
        req = urllib.request.Request(
            f"{service_origin}/v2/sandbox-test",
            data=payload_bytes,
            headers={
                "Host": host_hdr,
                "Content-Type": "application/json",
                "X-FDE-Broker-Auth": broker_auth_hex,
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=max(20, int(timeout_seconds) + 15)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        passed = bool(data.get("passed"))
        out_text = str(data.get("output") or "")
        files_digest = str(data.get("files_digest") or "")
        sig_got = str(data.get("receipt_sig") or "")
        mode = str(data.get("sandbox_mode") or "supervisor")
        out_sha = hashlib.sha256(out_text.encode("utf-8")).hexdigest()
        sig_msg = f"v2-sandbox:{files_digest}:{json.dumps(command, ensure_ascii=False)}:{int(passed)}:{out_sha}".encode("utf-8")
        sig_exp = _hmac.new(signing_key, sig_msg, hashlib.sha256).hexdigest()
        if not sig_got or not _hmac.compare_digest(sig_got, sig_exp):
            return False, "安全拦截：独立无网容器沙盒签名回执校验失败"
        tag = f"[🛡️ FR-002 无网只读容器沙盒已签名验证 · {mode} · sig={sig_got[:12]}]"
        return passed, f"{tag}\n{out_text}"
    except Exception:
        return None


def _run_isolated_tests(files: dict[str, str], command: list[str], *, timeout_seconds: int = 45) -> tuple[bool, str]:
    """Execute project unit tests in networkless read-only supervisor container sandbox (with /tmp fallback)."""
    if not command:
        return True, "未配置测试命令（跳过）"
    sup_res = _run_supervisor_sandbox_tests(files, command, timeout_seconds=timeout_seconds)
    if sup_res is not None:
        return sup_res
    safe_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    with tempfile.TemporaryDirectory(prefix="fde-v2-sandbox-") as tmp:
        root = Path(tmp)
        for rel_path, content in files.items():
            target = (root / rel_path).resolve()
            if not target.is_relative_to(root.resolve()):
                return False, f"非法文件路径: {rel_path}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        try:
            proc = subprocess.run(
                command,
                cwd=str(root),
                env=safe_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(10, min(90, int(timeout_seconds))),
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if not combined:
                return proc.returncode == 0, f"exit_code={proc.returncode}"
            if proc.returncode == 0:
                return True, combined[-2500:]
            # When tests fail, cap overly long single lines (e.g. unittest assertIn dumping a 4KB file)
            # so every FAIL header, traceback file/line, and AssertionError stays intact.
            compacted_lines = [
                (ln[:320] + " ...[truncated]... " + ln[-80:]) if len(ln) > 450 else ln
                for ln in combined.splitlines()
            ]
            compacted = "\n".join(compacted_lines)
            return False, compacted[-6000:]
        except subprocess.TimeoutExpired:
            return False, f"单元测试超时 ({timeout_seconds}s)"
        except Exception as exc:
            return False, f"测试执行异常: {type(exc).__name__}: {exc}"


def _ensure_dev_branch(gpid: int, main_sha: str, pub_token: str) -> str:
    """Ensure `dev` branch exists on GitLab; create from main_sha if missing."""
    st, data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/dev", token=pub_token)
    if st == 200 and isinstance(data, dict) and data.get("name") == "dev":
        return str((data.get("commit") or {}).get("id") or "")
    st2, data2 = _gitlab_api(
        "POST",
        f"/api/v4/projects/{gpid}/repository/branches",
        token=pub_token,
        payload={"branch": "dev", "ref": main_sha},
    )
    if st2 in (200, 201) and isinstance(data2, dict):
        return str((data2.get("commit") or {}).get("id") or main_sha)
    raise RuntimeError(f"仓库 {gpid} 缺少 dev 分支且自动创建失败 (HTTP {st2}): {data2}")


def _ensure_feature_branch(gpid: int, branch_name: str, base_main_sha: str, pub_token: str) -> tuple[str, bool]:
    """Return (current_head_sha, existed). Creates branch from base_main_sha if absent."""
    enc = urllib.parse.quote(branch_name, safe="")
    st, data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc}", token=pub_token)
    if st == 200 and isinstance(data, dict) and (data.get("commit") or {}).get("id"):
        return str(data["commit"]["id"]), True
    st2, data2 = _gitlab_api(
        "POST",
        f"/api/v4/projects/{gpid}/repository/branches",
        token=pub_token,
        payload={"branch": branch_name, "ref": base_main_sha},
    )
    if st2 in (200, 201) and isinstance(data2, dict):
        return str((data2.get("commit") or {}).get("id") or base_main_sha), False
    raise RuntimeError(f"创建功能分支 {branch_name} 失败 (HTTP {st2}): {data2}")


def _ensure_dev_mr(
    *,
    gpid: int,
    branch_name: str,
    req_code: str,
    req_title: str,
    api_contract: dict[str, Any],
    changed_paths: list[str],
    project_cfg: dict[str, Any],
    pub_token: str,
    round_no: int,
    feedback_text: str,
    sandbox_summary: str,
) -> tuple[int, str]:
    """Find an open `fde/req-... -> dev` MR or create one (never deleting source branch!)."""
    enc_src = urllib.parse.quote(branch_name, safe="")
    st, existing = _gitlab_api(
        "GET",
        f"/api/v4/projects/{gpid}/merge_requests?state=opened&source_branch={enc_src}&target_branch=dev",
        token=pub_token,
    )
    mr_iid = None
    mr_url = ""
    if st == 200 and isinstance(existing, list) and existing:
        mr_iid = int(existing[0]["iid"])
        mr_url = str(existing[0].get("web_url") or "")
        # Post incremental update note
        note = (
            f"🤖 **[FDE AI 第 {round_no} 轮增量修复已推送]**\n\n"
            f"- 变更文件：{', '.join(f'`{p}`' for p in changed_paths) or '无'}\n"
            f"- 沙盒单元测试：✅ PASSED\n"
        )
        if feedback_text:
            note += f"- 响应意见：{feedback_text[:600]}\n"
        _gitlab_api(
            "POST",
            f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes",
            token=pub_token,
            payload={"body": note},
        )
    else:
        assignment = resolve_mr_assignment(
            project_cfg.get("modules") or [],
            changed_paths=changed_paths,
            title=req_title,
            description=feedback_text or req_title,
        )
        contract_summary = str((api_contract or {}).get("summary") or "")
        mr_desc = (
            f"### 关联业务需求单：`{req_code}`\n\n"
            f"**需求标题**：{req_title}\n\n"
            f"**接口契约摘要**：{contract_summary}\n\n"
            f"**本轮改动（Round {round_no}）**：{', '.join(f'`{p}`' for p in changed_paths)}\n\n"
            f"**沙盒测试摘要**：\n```\n{sandbox_summary[:800]}\n```\n\n"
            f"> ⚠️ 本 MR 合入 `dev` 联调环境，**已锁定保留源分支 `{branch_name}`**；测试通过后将用干净的 `{branch_name}` 直接向 `main` 提正式发布 MR。\n\n"
            f"{assignment.get('summary_markdown') or ''}"
        )
        payload: dict[str, Any] = {
            "source_branch": branch_name,
            "target_branch": "dev",
            "title": f"[{req_code}] {req_title} (合并至 dev 联调)",
            "description": mr_desc,
            "remove_source_branch": False,
        }
        if assignment.get("assignee_ids"):
            payload["assignee_ids"] = assignment["assignee_ids"]
        if assignment.get("reviewer_ids"):
            payload["reviewer_ids"] = assignment["reviewer_ids"]
        st_c, created = _gitlab_api("POST", f"/api/v4/projects/{gpid}/merge_requests", token=pub_token, payload=payload)
        if st_c not in (200, 201) or not isinstance(created, dict):
            raise RuntimeError(f"创建 dev 联调 MR 失败 (HTTP {st_c}): {created}")
        mr_iid = int(created["iid"])
        mr_url = str(created.get("web_url") or "")
    # Rewrite internal origin to public origin for clickable links
    settings = _load_settings()
    internal = str(settings.get("gitlab_internal_url") or "").rstrip("/")
    public = str(settings.get("gitlab_public_url") or "").rstrip("/")
    if internal and public and mr_url.startswith(internal):
        mr_url = public + mr_url[len(internal):]
    return mr_iid, mr_url


def run_subtask_ai_round(
    subtask_id: str,
    *,
    trigger_type: str = "initial",
    actor_name: str = "system",
    feedback_text: str = "",
) -> dict[str, Any]:
    """Execute one AI coding + sandbox testing + fixed-branch commit round for a subtask."""
    lock = _subtask_lock(subtask_id)
    with lock:
        with _db("console") as conn:
            row = conn.execute(
                """
                SELECT s.*, r.code AS req_code, r.title AS req_title, r.description AS req_description,
                       r.api_contract, r.acceptance_criteria, r.assumptions, r.cross_repo_audit, r.source_chat_id,
                       p.gitlab_project_id, p.path AS project_path, p.label AS project_label,
                       rev.config AS project_config
                FROM requirement_subtasks s
                JOIN requirements r ON r.id = s.requirement_id
                JOIN projects p ON p.id = s.project_id
                LEFT JOIN project_config_heads h ON h.project_id = p.id
                LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
                WHERE s.id = %s
                """,
                (subtask_id,),
            ).fetchone()
        if not row:
            raise ValueError("子任务不存在")
        if row["execution_owner"] == "human":
            raise RuntimeError("当前子任务已由研发人工接管，AI 已自动暂停以避免覆盖人工提交")
        round_no = int(row["iteration_count"] or 0) + 1
        max_iters = int(row["max_iterations"] or 5)
        if round_no > max_iters:
            msg = f"已达到最大 AI 自动迭代轮次上限（{max_iters} 轮），可点击「➕ 追加 3 轮额度并继续」或「🧑‍💻 我来接管修改」"
            keep_status = "owner_review" if str(row.get("last_verified_sha") or "").strip() else "failed"
            with _db("control") as conn:
                conn.execute(
                    "UPDATE requirement_subtasks SET status=%s, last_failure_kind='limit', last_error=%s, updated_at=now() WHERE id=%s",
                    (keep_status, msg, subtask_id),
                )
            raise RuntimeError(msg)

        gpid = int(row["gitlab_project_id"])
        project_cfg = row.get("project_config") or {}
        allowed_paths = list(project_cfg.get("allowed_paths") or [])
        test_command = list(project_cfg.get("command") or project_cfg.get("test_command") or [])
        default_branch = str(project_cfg.get("default_branch") or "main")
        branch_name = str(row["branch_name"])
        broker_projects = _load_broker_tokens()
        pub_entry = broker_projects.get(gpid) or {}
        pub_token = str(pub_entry.get("publication_token") or "")
        try:
            _req_id_str = str(row["requirement_id"])
            _pid_int = int(row["project_id"])
            _repo_lbl = str(row["project_label"])
            if not pub_token:
                raise RuntimeError(f"GitLab 项目 {gpid} 未配置 publication_token，无法向分支 {branch_name} 推送提交")
            # 1. Resolve latest main SHA & ensure dev + fixed feature branch exist
            _t_git0 = time.monotonic()
            _t_git_started = _iso_now()
            st_m, m_data = _gitlab_api(
                "GET", f"/api/v4/projects/{gpid}/repository/branches/{urllib.parse.quote(default_branch, safe='')}", token=pub_token
            )
            if st_m != 200 or not isinstance(m_data, dict):
                raise RuntimeError(f"读取基线分支 {default_branch} 失败 (HTTP {st_m})")
            main_sha = str((m_data.get("commit") or {}).get("id") or "")
            base_main_sha = str(row.get("base_main_sha") or main_sha)
            _ensure_dev_branch(gpid, main_sha, pub_token)
            live_head_sha, branch_existed = _ensure_feature_branch(gpid, branch_name, base_main_sha, pub_token)

            # 2. Read ALL files from live_head_sha (preserving any previous AI or human commits!)
            all_files = _gitlab_repo_files(gpid, live_head_sha, allowed_paths=None, token=pub_token)
            editable_files = _gitlab_repo_files(gpid, live_head_sha, allowed_paths=allowed_paths, token=pub_token)
            # Identify original baseline tests on main (paginated, strictly immutable!)
            main_tree = _gitlab_repo_tree(gpid, base_main_sha, token=pub_token)
            main_test_paths = {
                str(it.get("path") or "")
                for it in main_tree
                if str(it.get("path") or "").startswith("tests/")
            }
            # Slim prompt: keep core source + base main tests; summarize branch auto-tests via AST skeleton!
            auto_test_paths = sorted(p for p in editable_files if p.startswith("tests/test_auto_"))
            auto_test_skeletons = {p: _summarize_test_file_ast(p, editable_files[p]) for p in auto_test_paths}
            prompt_files = {k: v for k, v in editable_files.items() if not k.startswith("tests/test_auto_")}
            # Also track active cross-repo audit issues & sibling implemented diffs (backend -> frontend handoff!)
            cross_audit = row.get("cross_repo_audit") if isinstance(row.get("cross_repo_audit"), dict) else {}
            active_audit_issues = cross_audit.get("issues") if cross_audit.get("status") in ("mismatch", "warning") else []
            peer_snapshots = _collect_peer_repo_snapshots(_req_id_str, subtask_id)
            mm_coder = feishu_multimodal.enrich_context(
                f"{row['req_title']}\n{row['req_description']}\n{row.get('subtask_spec') or ''}\n{feedback_text}",
                _load_settings(),
            )
            eng_ctx = engineering_assets.assemble_project_context(
                project_cfg=project_cfg,
                project_label=_repo_lbl,
                project_path=str(row["project_path"]),
                repo_files=all_files,
                requirement_text=f"{row['req_title']}\n{row['req_description']}\n{row.get('subtask_spec') or ''}",
                skill_library=engineering_assets.load_skill_library(),
            )
            _record_step_timing(
                _req_id_str,
                step_key="subtask_git_fetch",
                label=f"拉取仓库代码与上下文",
                duration_ms=int((time.monotonic() - _t_git0) * 1000),
                project_id=_pid_int,
                repo_label=_repo_lbl,
                round_no=round_no,
                detail=f"{len(editable_files)} 个可编辑文件"
                + (f" · 携带 {len(peer_snapshots)} 个兄弟仓快照" if peer_snapshots else "")
                + (f" · {mm_coder['summary_badge']}" if mm_coder.get("summary_badge") else "")
                + f" · {eng_ctx['summary_badge']}",
                started_at=_t_git_started,
            )

            # 3. Call LLM (FR-004 hybrid Search/Replace partial patch + full-file fallback + incremental self-heal)
            first_test_error = ""
            last_test_error = ""
            last_edit_error = ""
            sandbox_rt = _sandbox_runtime_info()
            final_patch = None
            final_merged_files = None
            test_passed = False
            test_output = ""
            total_edits_applied = 0
            total_full_files = 0
            last_patch_mode = "full_file"
            working_editable_files = dict(editable_files)
            working_all_files = dict(all_files)
            cumulative_touched: list[str] = []
            cumulative_summary = ""
            # Protect main baseline tests strictly, while allowing AI to update its own branch-local tests/test_auto_*.py across rounds
            validation_baseline = {
                k: v.encode("utf-8")
                for k, v in editable_files.items()
                if not (k.startswith("tests/test_auto_") and k not in main_test_paths)
            }
            test_runs = 0
            scout_selected_paths: list[str] | None = None
            extra_requested_paths: list[str] = []
            more_files_reads_used = 0
            _usage_ctx_base = {
                "requirement_id": _req_id_str,
                "requirement_code": str(row.get("req_code") or ""),
                "subtask_id": str(subtask_id),
                "project_id": _pid_int,
            }
            attempt = 0
            while attempt < 4:
                if test_runs >= 2:
                    break
                # Adaptive Context Engine (Aider Repo Map + Claude Code Scout + static asset filter)
                _hint_blob = "\n".join([
                    str(row.get("req_title") or ""),
                    str(row.get("req_description") or ""),
                    str(row.get("subtask_spec") or ""),
                    str(feedback_text or ""),
                    str(last_test_error or ""),
                    str(last_edit_error or ""),
                ])
                filtered_working, omitted_static_assets = repo_context.filter_prompt_files(
                    working_editable_files, hint_text=_hint_blob
                )
                candidate_pool = {
                    k: v for k, v in filtered_working.items()
                    if (not k.startswith("tests/test_auto_")) or (k in cumulative_touched)
                }
                if last_test_error or last_edit_error:
                    err_probe = f"{last_test_error}\n{last_edit_error}"
                    for tp in auto_test_paths:
                        if tp in filtered_working and (tp.rsplit("/", 1)[-1].replace(".py", "") in err_probe or len(auto_test_paths) <= 3):
                            candidate_pool[tp] = filtered_working[tp]
                elif active_audit_issues:
                    for tp in auto_test_paths:
                        if tp in filtered_working and len(filtered_working[tp]) <= 12000:
                            candidate_pool[tp] = filtered_working[tp]

                total_pool_chars = sum(len(v) for v in candidate_pool.values())
                repo_map_other = ""
                if total_pool_chars <= repo_context.SMALL_REPO_DIRECT_CHAR_THRESHOLD:
                    # Small repo direct fast path: zero extra Scout latency!
                    attempt_files = candidate_pool
                else:
                    # Medium/large repo (e.g. VFA 100+ files): run Scout ONCE (fast model) + union mentioned/touched/requested files
                    if scout_selected_paths is None:
                        _t_sc0 = time.monotonic()
                        _t_sc_started = _iso_now()
                        full_repo_map = repo_context.build_repo_map(candidate_pool, max_chars=24000)
                        scout_sys = (
                            "你是代码库侦察专家（Scout）。请根据需求说明、接口契约与全仓符号骨架地图（repo_map），"
                            "精准挑出本轮编写/修改代码与单测必须阅读全文的 5~16 个文件相对路径。\n"
                            "原则：\n"
                            "1. 必选直接要修改的页面/组件/路由/控制器/配置/样式文件；\n"
                            "2. 必选需要参照其导出签名或公共方法的关键依赖文件（如 api/index、store、settings、crud、models、AppProvider、已有基线测试）；\n"
                            "3. 严禁胡乱全选无关模块文件；仅从给定 `available_files` 中选择。\n"
                            '严格输出 JSON：{"selected_files": ["path/a", "path/b"], "reason": "一句话说明选仓思路"}'
                        )
                        scout_usr = json.dumps(
                            {
                                "requirement_title": row["req_title"],
                                "requirement_description": row["req_description"],
                                "subtask_spec": row.get("subtask_spec") or "",
                                "api_contract_summary": (row.get("api_contract") or {}).get("summary") or "",
                                "feedback_from_human": feedback_text,
                                "available_files": sorted(candidate_pool.keys()),
                                "repo_map": full_repo_map,
                            },
                            ensure_ascii=False,
                        )
                        try:
                            sc_res = _call_llm_json(
                                scout_sys,
                                scout_usr,
                                timeout=45.0,
                                stream=True,
                                reasoning_effort="low",
                                cancel_check=lambda: _is_cancelled(_req_id_str, subtask_id),
                                model_tier="fast",
                                stage="code_scout",
                                usage_ctx=_usage_ctx_base,
                            )
                            scout_selected_paths = [
                                str(x).strip()
                                for x in (sc_res.get("selected_files") or [])
                                if isinstance(x, str) and str(x).strip() in candidate_pool
                            ]
                        except CancelledExecutionError:
                            raise
                        except Exception:
                            scout_selected_paths = []
                        _sc_ms = int((time.monotonic() - _t_sc0) * 1000)
                    else:
                        _sc_ms = 0

                    must_include: list[str] = []
                    for p in cumulative_touched + extra_requested_paths + sorted(main_test_paths):
                        if p in candidate_pool and p not in must_include:
                            must_include.append(p)
                    for p in repo_context.extract_mentioned_paths(candidate_pool, _hint_blob):
                        if p not in must_include:
                            must_include.append(p)
                    attempt_files, map_only_paths = repo_context.build_bounded_coder_selection(
                        candidate_pool,
                        scout_paths=scout_selected_paths,
                        must_include_paths=must_include,
                        hint_text=_hint_blob,
                        max_chars=repo_context.MAX_CODER_FULL_CONTEXT_CHARS,
                    )
                    if map_only_paths:
                        repo_map_other = repo_context.build_repo_map(
                            candidate_pool,
                            exclude_paths=set(attempt_files.keys()),
                            max_chars=20000,
                        )
                    if attempt == 0 and _sc_ms > 0:
                        raw_total = max(1, sum(len(v) for v in working_editable_files.values()))
                        kept_total = sum(len(v) for v in attempt_files.values())
                        saved_pct = max(0, int(round((1.0 - kept_total / raw_total) * 100)))
                        _record_step_timing(
                            _req_id_str,
                            step_key="subtask_context_scout",
                            label="大仓骨架侦察与精准选文件",
                            duration_ms=_sc_ms,
                            project_id=_pid_int,
                            repo_label=_repo_lbl,
                            round_no=round_no,
                            detail=f"精选 {len(attempt_files)}/{len(candidate_pool)} 个源码全文 · 过滤 {len(omitted_static_assets)} 个静态资源 · 上下文压缩 {saved_pct}%",
                            started_at=_t_sc_started,
                        )

                is_incremental_fix = bool(last_test_error and cumulative_touched)
                need_more_clause = (
                    "   - **按需追读兜底**：如果 `repo_map_other_files` 中有你必须阅读完整源码才能准确修改的文件（当前未提供全文），"
                    '可返回 `{"summary": "需补充阅读依赖文件", "need_more_files": ["相对路径1", "相对路径2"]}`，系统将立刻补齐原文并再次调用你（每轮最多 1 次）。\n'
                    if (repo_map_other and more_files_reads_used < 1)
                    else ""
                )
                sys_prompt = (
                    "你是 FDE 企业级自动研发工程师。请严格按业务需求、验收条件（acceptance_criteria）、锁定版强契约（api_contract 及 boundary_cases）、"
                    "兄弟仓已落地的真实代码快照（peer_repos_implemented_snapshot，如有）、跨仓对账问题（如有）和当前最新代码生成精准代码补丁。\n"
                    "【强制要求】\n"
                    "1. 若 `peer_repos_implemented_snapshot` 中已有上游/兄弟仓的真实实现，必须与其路由路径、字段名、类型、校验上下限、最大长度、错误码和字段顺序保持 100% 一致，绝不自行另起口径。\n"
                    "2. 必须覆盖 `api_contract.boundary_cases` 中的边界校验，并在 `tests/test_auto_*.py` 中编写对应断言验证；严禁在测试中调用 `sandbox_runtime` 中未安装的工具（如无 node 时禁止用 subprocess 调 node，须纯用 Python 标准库校验）。编写前端 HTML/JS/CSS 的 Python 静态校验测试时，**严禁**把一整行 JS 复合语句原文（如 `self.assertIn(\"if (!this.user || this.parseLoading || ...) return;\", APP)`）写死在 `assertIn` 中导致脆弱误报，应改为检查关键函数定义、HTML 属性、事件绑定或用 `re.search` 校验核心逻辑结构。\n"
                    "3. 只能修改或新增 `scope`（allowed_paths）允许范围内的文件，严禁触碰范围外文件；未改动的文件不要输出。\n"
                    "4. 严禁修改主干 `main` 原有的基础测试文件（`immutable_main_tests`）；若需新增回归测试，文件名必须严格匹配 `tests/test_auto_<小写字母数字下划线>.py`（例如 `tests/test_auto_req_r"
                    + str(round_no)
                    + ".py`）。若 `subtask_spec` 不慎提及修改 `immutable_main_tests` 中的已有测试文件，一律以本规则为准改为新建 `tests/test_auto_req_r"
                    + str(round_no)
                    + ".py`。若本需求前几轮新增的 `existing_branch_auto_tests` 中有与最新口径冲突的旧断言，可同步更新该 `tests/test_auto_*.py` 文件，确保全套单元测试全部通过。\n"
                    "5. **【FR-004 局部补丁输出协议 — 极速省 Token】**：\n"
                    "   - 修改**已有文件**时，**优先使用 `edits` 局部精准替换**（严禁把未改动的几百行原样重写！），每条 `edit` 包含 `path`、`target`（当前文件中**逐字一致且唯一出现**的原始片段，带 2~3 行上下文确保唯一）、`replacement`（替换后的代码片段）；同一文件可写多条顺序 `edits`。\n"
                    "   - **新建文件**（例如新建 `tests/test_auto_*.py`）或局部替换遇到复杂重构/兜底时，放入 `files` 列表输出完整内容。\n"
                    + need_more_clause
                    + "   - 严格返回合法 JSON（注意转义双引号与换行），顶层仅允许 `summary`、`edits`、`files`（或 `need_more_files`）字段：\n"
                    '{"summary": "一句话改动说明", "edits": [{"path": "已有文件相对路径", "target": "原文唯一片段", "replacement": "替换后片段"}], "files": [{"path": "新建文件路径", "content": "完整UTF-8内容"}]}\n'
                    "6. **【FR-001 规范约束与公共方法复用】**：必须严格遵守 `project_engineering_rules`、`project_business_rules` 与 `active_skills` 中的每一条规范；写代码前须先检索 `reusable_methods_catalog`，已有可复用函数/工具必须直接调用或平滑扩展，严禁在同仓重复造轮子！\n"
                    "7. **【根因修复、最小 Diff 与质疑前提纪律】**：\n"
                    "   - 必须从源头修复问题并用最小必要改动完成，严禁靠吞异常/无脑判空掩盖非法状态，严禁顺手修改与本需求无关的代码。\n"
                    "   - 单测必须断言外部可观测行为（改坏业务必挂、整理内部仍过）；若 `trigger_type` 为 `defect_fix`（QA Bug 修复），必须优先在 `tests/test_auto_*.py` 补全能复现该 Bug 场景的回归用例再修复根因。\n"
                    "   - 若 `premise_check_instruction` 存在（连续重试或第 2+ 轮仍卡在同一报错），**禁止沿用旧思路小修小补**，必须先推翻并重新核对隐含前提（如字段结构、调用时机、前后端状态流转）后再出根本修复。\n"
                    "   - `summary` 须简明直白、去掉客套废话，直接写清改了什么以及根因是什么。"
                )
                usr_payload: dict[str, Any] = {
                    "requirement_code": row["req_code"],
                    "requirement_title": row["req_title"],
                    "requirement_description": row["req_description"],
                    "acceptance_criteria": row.get("acceptance_criteria") or [],
                    "assumptions": row.get("assumptions") or [],
                    "api_contract": row.get("api_contract") or {},
                    "repo_label": row["project_label"],
                    "repo_path": row["project_path"],
                    "subtask_spec": row.get("subtask_spec") or "",
                    "round_no": round_no,
                    "trigger_type": trigger_type,
                    "feedback_from_human": feedback_text,
                    "base_sha": live_head_sha,
                    "scope": allowed_paths,
                    "sandbox_runtime": sandbox_rt,
                    "immutable_main_tests": sorted(main_test_paths),
                    "existing_branch_auto_tests": auto_test_paths,
                    "existing_branch_auto_tests_ast_summary": auto_test_skeletons,
                    "files": attempt_files,
                }
                if repo_map_other:
                    usr_payload["repo_map_other_files"] = repo_map_other
                if omitted_static_assets:
                    usr_payload["omitted_static_assets"] = omitted_static_assets[:80]
                if mm_coder["ok_docs"]:
                    usr_payload["feishu_prd_docs"] = [
                        {"title": d["title"], "url": d["url"], "content": d["content"]}
                        for d in mm_coder["ok_docs"]
                    ]
                if eng_ctx["engineering_rules"]:
                    usr_payload["project_engineering_rules"] = eng_ctx["engineering_rules"]
                if eng_ctx["business_rules"]:
                    usr_payload["project_business_rules"] = eng_ctx["business_rules"]
                if eng_ctx["reusable_catalog"]:
                    usr_payload["reusable_methods_catalog"] = eng_ctx["reusable_catalog"]
                if eng_ctx["active_skills"]:
                    usr_payload["active_skills"] = eng_ctx["active_skills"]
                if peer_snapshots:
                    usr_payload["peer_repos_implemented_snapshot"] = peer_snapshots
                if active_audit_issues:
                    usr_payload["cross_repo_audit_summary"] = cross_audit.get("summary") or ""
                    usr_payload["cross_repo_audit_issues"] = active_audit_issues
                if last_edit_error:
                    usr_payload["previous_edit_match_error"] = last_edit_error
                    usr_payload["edit_recovery_instruction"] = (
                        "上一轮局部补丁 target 匹配失败，请核对 `files` 原文修正 `target` 上下文使其唯一匹配；"
                        "若该文件改动分散，可直接将该文件放入 `files` 列表用整文件输出兜底。"
                    )
                if last_test_error:
                    usr_payload["previous_test_failure_to_fix"] = last_test_error
                    if is_incremental_fix:
                        usr_payload["incremental_fix_note"] = (
                            "上一轮你的修改已经应用到当前 `files` 中！请不要重写整份已经正确的代码，"
                            "只需用少量精准 `edits` 补丁修复上面单测报错的具体位置即可。"
                        )
                    if attempt >= 1 or round_no >= 2:
                        usr_payload["premise_check_instruction"] = (
                            "【质疑前提门禁】本任务已经历前序失败仍未通过同一校验，禁止再顺着同一假设打小补丁！"
                            "请先反思前一次修改默认相信的前提哪里错了（如真实数据结构、状态更新顺序、事件绑定位置或边界条件），"
                            "找准真正的根因后再给出一版干净的最小改动。"
                        )
                elif trigger_type == "defect_fix":
                    usr_payload["defect_fix_discipline"] = (
                        "本次为 QA 测试缺陷修复：请先定位产生缺陷的最源头代码（禁止用兜底吞错掩盖），"
                        "同时在 `tests/test_auto_*.py` 中补充能复现该缺陷并验证修复后正确行为的回归测试。"
                    )
                _req_id_for_cancel = str(row["requirement_id"])
                _cancel_fn = lambda: _is_cancelled(_req_id_for_cancel, subtask_id)
                if _is_cancelled(_req_id_for_cancel, subtask_id, check_db=True):
                    raise CancelledExecutionError("任务已被用户取消或暂停")
                _t_llm0 = time.monotonic()
                _t_llm_started = _iso_now()
                llm_obj = _call_llm_json(
                    sys_prompt,
                    json.dumps(usr_payload, ensure_ascii=False),
                    timeout=270.0,
                    stream=True,
                    cancel_check=_cancel_fn,
                    model_tier="primary",
                    stage="code_gen",
                    usage_ctx=_usage_ctx_base,
                    images=mm_coder["image_data_urls"] or None,
                )
                _llm_ms = int((time.monotonic() - _t_llm0) * 1000)

                # Claude-Code-style on-demand follow-up read (at most 1 extra read per round, without burning attempt budget)
                req_more = llm_obj.get("need_more_files")
                if (
                    isinstance(req_more, list)
                    and req_more
                    and more_files_reads_used < 1
                    and not llm_obj.get("edits")
                    and not llm_obj.get("files")
                ):
                    added_more = [
                        str(p).strip() for p in req_more[:8]
                        if isinstance(p, str) and str(p).strip() in working_editable_files and str(p).strip() not in extra_requested_paths
                    ]
                    if added_more:
                        extra_requested_paths.extend(added_more)
                        more_files_reads_used += 1
                        _record_step_timing(
                            _req_id_str,
                            step_key="subtask_context_scout",
                            label="AI 按需追读依赖文件",
                            duration_ms=_llm_ms,
                            project_id=_pid_int,
                            repo_label=_repo_lbl,
                            round_no=round_no,
                            detail=f"补读 {len(added_more)} 个文件：{', '.join(added_more[:4])}",
                            started_at=_t_llm_started,
                        )
                        continue

                attempt += 1
                normalized_out: dict[str, Any] = {
                    "summary": str(llm_obj.get("summary") or cumulative_summary or f"{row['req_code']} Round {round_no}")[:1800],
                }
                raw_files_in = llm_obj.get("files")
                if isinstance(raw_files_in, list) and raw_files_in:
                    normalized_out["files"] = [
                        {"path": f_item["path"].strip(), "content": f_item["content"]}
                        for f_item in raw_files_in
                        if isinstance(f_item, dict) and isinstance(f_item.get("path"), str) and isinstance(f_item.get("content"), str)
                    ]
                raw_edits_in = llm_obj.get("edits")
                if isinstance(raw_edits_in, list) and raw_edits_in:
                    normalized_out["edits"] = raw_edits_in
                if not normalized_out.get("files") and not normalized_out.get("edits"):
                    last_edit_error = "模型未返回任何有效 edits 或 files 改动"
                    _record_step_timing(
                        _req_id_str, step_key="subtask_llm_gen",
                        label=f"AI 编码与补丁生成（第 {attempt + 1} 次）",
                        duration_ms=_llm_ms, status="failed", project_id=_pid_int,
                        repo_label=_repo_lbl, round_no=round_no, detail=last_edit_error, started_at=_t_llm_started,
                    )
                    continue

                try:
                    mat_obj, p_meta = materialize_candidate_files(
                        normalized_out,
                        current_files=working_editable_files,
                        baseline=validation_baseline,
                        allowed_paths=allowed_paths,
                    )
                except EditMatchError as exc:
                    last_edit_error = str(exc)
                    _record_step_timing(
                        _req_id_str, step_key="subtask_llm_gen",
                        label=f"AI 编码与补丁生成（第 {attempt + 1} 次）",
                        duration_ms=_llm_ms, status="failed", project_id=_pid_int,
                        repo_label=_repo_lbl, round_no=round_no, detail=f"局部补丁匹配失败：{last_edit_error[:160]}", started_at=_t_llm_started,
                    )
                    continue

                # Syntax, semantic duplicate-key (Python & JS/Vue), and AST test regression guard before sandbox unittest
                syntax_errors: list[str] = []
                for f_entry in mat_obj["files"]:
                    fp = f_entry["path"]
                    new_content = f_entry["content"]
                    sem_errs = _detect_semantic_merge_duplications(fp, new_content)
                    if sem_errs:
                        syntax_errors.extend(sem_errs)
                    if fp.endswith(".py") and fp in all_files and (fp.startswith("tests/") or "/tests/" in fp or fp.rsplit("/", 1)[-1].startswith("test_")):
                        syntax_errors.extend(_check_test_regression_guard(fp, all_files[fp], new_content))
                if syntax_errors:
                    last_edit_error = "补丁校验未通过（语法/语义重复定义/测试守卫拦截），请修正补丁：\n" + "\n".join(syntax_errors)
                    _record_step_timing(
                        _req_id_str, step_key="subtask_llm_gen",
                        label=f"AI 编码与补丁生成（第 {attempt + 1} 次）",
                        duration_ms=_llm_ms, status="failed", project_id=_pid_int,
                        repo_label=_repo_lbl, round_no=round_no, detail=syntax_errors[0][:160], started_at=_t_llm_started,
                    )
                    continue

                _record_step_timing(
                    _req_id_str, step_key="subtask_llm_gen",
                    label=f"AI {'自愈修复' if is_incremental_fix else '编码'}生成（第 {attempt + 1} 次）",
                    duration_ms=_llm_ms, status="ok", project_id=_pid_int,
                    repo_label=_repo_lbl, round_no=round_no,
                    detail=f"{p_meta.get('patch_mode', 'full_file')} · {int(p_meta.get('edits_count') or 0)} edits + {int(p_meta.get('full_files_count') or 0)} files",
                    started_at=_t_llm_started,
                )

                # Apply materialized attempt files onto working workspace & build cumulative candidate against live_head_sha
                cand_editable = dict(working_editable_files)
                cand_all = dict(working_all_files)
                cand_touched = list(cumulative_touched)
                for f_entry in mat_obj["files"]:
                    fp = f_entry["path"]
                    cand_editable[fp] = f_entry["content"]
                    cand_all[fp] = f_entry["content"]
                    if fp not in cand_touched:
                        cand_touched.append(fp)

                cumulative_candidate = {
                    "summary": mat_obj["summary"],
                    "files": [
                        {"path": fp, "content": cand_all[fp]}
                        for fp in cand_touched
                        if cand_all.get(fp) != all_files.get(fp)
                    ],
                }
                patch = validate_candidate(
                    cumulative_candidate,
                    base_sha=live_head_sha,
                    baseline=validation_baseline,
                    allowed_paths=allowed_paths,
                )
                last_edit_error = ""
                total_edits_applied += int(p_meta.get("edits_count") or 0)
                total_full_files += int(p_meta.get("full_files_count") or 0)
                last_patch_mode = str(p_meta.get("patch_mode") or "full_file")
                cumulative_summary = mat_obj["summary"]

                test_runs += 1
                _t_test0 = time.monotonic()
                _t_test_started = _iso_now()
                ok, out = _run_isolated_tests(cand_all, test_command)
                _record_step_timing(
                    _req_id_str, step_key="subtask_sandbox_test",
                    label=f"隔离沙盒单元测试（第 {test_runs} 次）",
                    duration_ms=int((time.monotonic() - _t_test0) * 1000),
                    status="ok" if ok else "failed",
                    project_id=_pid_int, repo_label=_repo_lbl, round_no=round_no,
                    detail="全部通过" if ok else (out.splitlines()[0][:120] if out else "单测未通过"),
                    started_at=_t_test_started,
                )
                final_patch = patch
                final_merged_files = cand_all
                test_passed = ok
                mode_tag = (
                    f"[FR-004 补丁模式: {last_patch_mode}（累计 {total_edits_applied} 处局部 edits + {total_full_files} 个新建/整文件）]\n"
                    f"[{eng_ctx['summary_badge']}]"
                )
                test_output = f"{mode_tag}\n{out}"
                if ok:
                    break
                # Preserve attempt 1's valid changes so attempt 2 only emits surgical edits to fix failing tests!
                working_editable_files = cand_editable
                working_all_files = cand_all
                cumulative_touched = cand_touched
                if test_runs == 1:
                    first_test_error = out
                last_test_error = out

            if not final_patch or not test_passed:
                err_detail = test_output or last_edit_error or "未生成有效补丁"
                if test_output and last_edit_error:
                    err_detail = f"{test_output}\n\n【末轮局部补丁匹配/校验失败原因】\n{last_edit_error}"
                raise RuntimeError(f"沙盒单元测试未通过：\n{err_detail}")

            if _is_cancelled(str(row["requirement_id"]), subtask_id, check_db=True):
                raise CancelledExecutionError("任务已被用户取消或暂停，已阻止推送至 GitLab")

            # 4. Atomic commit onto fixed branch `fde/req-...` via GitLab Commits API
            _t_commit0 = time.monotonic()
            _t_commit_started = _iso_now()
            actions = []
            changed_paths = []
            for item in final_patch.files:
                act = "update" if item.path in all_files else "create"
                actions.append({"action": act, "file_path": item.path, "content": item.content.decode("utf-8")})
                changed_paths.append(item.path)

            commit_msg = (
                f"feat({row['req_code']}): AI Round {round_no} ({trigger_type})\n\n"
                f"Requirement: {row['req_title']}\n"
                f"Actor: {actor_name}\n"
            )
            if feedback_text:
                commit_msg += f"Feedback: {feedback_text[:300]}\n"
            st_c, commit_resp = _gitlab_api(
                "POST",
                f"/api/v4/projects/{gpid}/repository/commits",
                token=pub_token,
                payload={
                    "branch": branch_name,
                    "commit_message": commit_msg,
                    "actions": actions,
                    "author_name": "FDE AI Worker",
                    "author_email": "fde-ai-worker@fde.local",
                },
            )
            if st_c not in (200, 201) or not isinstance(commit_resp, dict) or not commit_resp.get("id"):
                raise RuntimeError(f"提交代码到分支 {branch_name} 失败 (HTTP {st_c}): {commit_resp}")
            new_head_sha = str(commit_resp["id"])

            # 5. Ensure `fde/req-... -> dev` MR exists (remove_source_branch=false!)
            dev_mr_iid, dev_mr_url = _ensure_dev_mr(
                gpid=gpid,
                branch_name=branch_name,
                req_code=row["req_code"],
                req_title=row["req_title"],
                api_contract=row.get("api_contract") or {},
                changed_paths=changed_paths,
                project_cfg=project_cfg,
                pub_token=pub_token,
                round_no=round_no,
                feedback_text=feedback_text,
                sandbox_summary=test_output,
            )
            _record_step_timing(
                _req_id_str,
                step_key="subtask_git_commit",
                label="推送提交与创建/更新 dev MR",
                duration_ms=int((time.monotonic() - _t_commit0) * 1000),
                project_id=_pid_int,
                repo_label=_repo_lbl,
                round_no=round_no,
                detail=f"Commit {new_head_sha[:8]} · MR !{dev_mr_iid} ({len(changed_paths)} 个文件)",
                started_at=_t_commit_started,
            )

            receipt_digest = hashlib.sha256(
                json.dumps(
                    {
                        "subtask_id": subtask_id,
                        "round_no": round_no,
                        "base_sha": live_head_sha,
                        "head_sha": new_head_sha,
                        "changed_paths": changed_paths,
                        "sandbox_passed": True,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()

            modified_existing_tests = [p for p in changed_paths if p.startswith("tests/") and p in all_files]
            if modified_existing_tests:
                test_output = (
                    f"⚠️ [测试断言变更提示] 本轮修改了前期自动测试文件：{', '.join(modified_existing_tests)}（请代码负责人重点核对测试 Diff）\n\n"
                    + test_output
                )

            with _db("control") as conn:
                conn.execute(
                    """
                    UPDATE requirement_subtasks
                    SET base_main_sha = %s,
                        current_head_sha = %s,
                        last_verified_sha = %s,
                        iteration_count = %s,
                        status = 'owner_review',
                        dev_mr_iid = %s,
                        dev_mr_url = %s,
                        last_error = '',
                        last_failure_kind = '',
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (base_main_sha, new_head_sha, new_head_sha, round_no, dev_mr_iid, dev_mr_url, subtask_id),
                )
                conn.execute(
                    """
                    INSERT INTO requirement_iterations
                        (subtask_id, round_no, trigger_type, actor_name, feedback_text,
                         base_sha, head_sha, changed_paths, sandbox_passed, sandbox_summary, receipt_digest)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, true, %s, %s)
                    """,
                    (
                        subtask_id,
                        round_no,
                        trigger_type,
                        "FDE AI Worker",
                        feedback_text,
                        live_head_sha,
                        new_head_sha,
                        Jsonb(changed_paths),
                        test_output[:2000],
                        receipt_digest,
                    ),
                )
                conn.execute(
                    "UPDATE requirements SET updated_at = now() WHERE id = %s",
                    (str(row["requirement_id"]),),
                )

            req_id_str = str(row["requirement_id"])
            unblocked = _maybe_launch_downstream_subtasks(req_id_str, actor_name)
            _sync_requirement_candidate(req_id_str)
            mentions = _project_people_mentions(project_cfg, "owner")
            downstream_note = "\n⏩ 下游依赖仓库（前端）已自动携带本仓最新实现启动对齐开发！" if unblocked else ""
            _feishu_notify(
                row.get("source_chat_id") or "",
                f"🤖 [FDE {row['req_code']}] 「{row['project_label']}」第 {round_no} 轮代码已完成并通过沙盒单测！\n"
                f"- 分支：`{branch_name}` (Commit `{new_head_sha[:8]}`)\n"
                f"- 联调 MR (!{dev_mr_iid} → dev)：{dev_mr_url}{downstream_note}\n"
                f"请代码负责人前往 FDE 需求协同看板进行初审（通过合入 dev / 驳回重改 / 我来接管修改）。",
                mentions=mentions,
            )
            maybe_trigger_cross_repo_audit_async(req_id_str)
            return {"ok": True, "head_sha": new_head_sha, "round_no": round_no, "dev_mr_iid": dev_mr_iid}

        except CancelledExecutionError as exc:
            return {"ok": False, "cancelled": True, "error": str(exc)}
        except Exception as exc:
            fkind = _classify_failure_kind(exc)
            raw_err = str(exc)[:1000]
            prior_test_note = ""
            if (
                "first_test_error" in locals()
                and first_test_error
                and "test_runs" in locals()
                and test_runs >= 2
                and first_test_error != last_test_error
            ):
                prior_test_note = f"\n\n【首轮沙盒单测报错（触发自愈重跑的真因）】\n{str(first_test_error)[:700]}"
            err_msg = (
                f"⚡ [环境/模型瞬态故障 · 未扣除 AI 迭代额度] {raw_err}{prior_test_note}"
                if fkind == "infra"
                else f"{raw_err}{prior_test_note}"
            )[:1800]
            with _db("control") as conn:
                conn.execute(
                    "UPDATE requirement_subtasks SET status = 'failed', last_failure_kind = %s, last_error = %s, updated_at = now() WHERE id = %s",
                    (fkind, err_msg, subtask_id),
                )
                conn.execute(
                    """
                    INSERT INTO requirement_iterations
                        (subtask_id, round_no, trigger_type, actor_name, feedback_text,
                         base_sha, head_sha, changed_paths, sandbox_passed, sandbox_summary, receipt_digest)
                    VALUES (%s, %s, %s, %s, %s, %s, '', '[]'::jsonb, false, %s, '')
                    """,
                    (subtask_id, round_no if fkind != "infra" else int(row["iteration_count"] or 0), trigger_type, "FDE AI Worker", feedback_text, str(row.get("current_head_sha") or ""), err_msg),
                )
            return {"ok": False, "error": err_msg, "failure_kind": fkind}


def launch_subtask_ai_async(subtask_id: str, *, trigger_type: str, actor_name: str, feedback_text: str) -> None:
    """Enqueue AI round onto durable PostgreSQL v2 worker queue (falling back to local pool if disabled)."""
    _clear_subtask_cancelled(subtask_id)
    if v2_queue.durable_queue_enabled():
        req_id = None
        try:
            with _db("console") as conn:
                r = conn.execute("SELECT requirement_id FROM requirement_subtasks WHERE id = %s", (subtask_id,)).fetchone()
                if r:
                    req_id = str(r["requirement_id"])
        except Exception:
            pass
        v2_queue.enqueue_job(
            "subtask_ai_round",
            {
                "subtask_id": subtask_id,
                "trigger_type": trigger_type,
                "actor_name": actor_name,
                "feedback_text": feedback_text,
            },
            requirement_id=req_id,
            subtask_id=subtask_id,
            max_attempts=2,
        )
        return
    _AI_EXECUTOR.submit(
        run_subtask_ai_round,
        subtask_id,
        trigger_type=trigger_type,
        actor_name=actor_name,
        feedback_text=feedback_text,
    )


def takeover_subtask(subtask_id: str, *, actor_name: str) -> dict[str, Any]:
    with _db("control") as conn:
        sub = conn.execute("SELECT * FROM requirement_subtasks WHERE id = %s", (subtask_id,)).fetchone()
        if not sub:
            raise ValueError("子任务不存在")
        was_working = sub["status"] == "ai_working"
        if was_working:
            _mark_cancelled(subtask_ids=[subtask_id])
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET execution_owner = 'human', takeover_by = %s, status = 'manual_takeover',
                last_failure_kind = '', last_error = %s, updated_at = now()
            WHERE id = %s
            """,
            (actor_name, "已由研发中途暂停 AI 并接管（进行中的 AI 轮次已中止，不会推送代码）" if was_working else "", subtask_id),
        )
        req_id = str(sub["requirement_id"])
    return {"id": req_id, "paused_ai": was_working}


def sync_human_commits(subtask_id: str, *, actor_name: str, note: str = "") -> dict[str, Any]:
    """Fetch latest commits pushed by a developer onto `fde/req-...`, run sandbox unit tests, and unlock review."""
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.*, r.code AS req_code, r.title AS req_title, r.api_contract,
                   p.gitlab_project_id, p.label AS project_label,
                   rev.config AS project_config
            FROM requirement_subtasks s
            JOIN requirements r ON r.id = s.requirement_id
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.id = %s
            """,
            (subtask_id,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")

    gpid = int(row["gitlab_project_id"])
    project_cfg = row.get("project_config") or {}
    test_command = list(project_cfg.get("command") or project_cfg.get("test_command") or [])
    branch_name = str(row["branch_name"])
    pub_token = str((_load_broker_tokens().get(gpid) or {}).get("publication_token") or "")

    enc_b = urllib.parse.quote(branch_name, safe="")
    st, b_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}", token=pub_token or None)
    if st != 200 or not isinstance(b_data, dict):
        raise RuntimeError(f"无法读取 GitLab 分支 {branch_name} (HTTP {st})")
    commit = b_data.get("commit") or {}
    live_sha = str(commit.get("id") or "")
    author = str(commit.get("author_name") or actor_name)
    commit_title = str(commit.get("title") or "")
    if not live_sha:
        raise RuntimeError("未能获取到分支最新提交 SHA")

    all_files = _gitlab_repo_files(gpid, live_sha, allowed_paths=None, token=pub_token or None)
    ok, test_out = _run_isolated_tests(all_files, test_command)

    # Read cumulative changed paths from main..branch
    default_branch = str(project_cfg.get("default_branch") or "main")
    st_cmp, cmp_data = _gitlab_api(
        "GET",
        f"/api/v4/projects/{gpid}/repository/compare?from={urllib.parse.quote(default_branch, safe='')}&to={enc_b}",
        token=pub_token or None,
    )
    changed_paths = []
    if st_cmp == 200 and isinstance(cmp_data, dict):
        changed_paths = [
            str(d.get("new_path") or d.get("old_path"))
            for d in (cmp_data.get("diffs") or [])
            if isinstance(d, dict) and (d.get("new_path") or d.get("old_path"))
        ]

    round_no = int(row["iteration_count"] or 0) + 1
    receipt_digest = hashlib.sha256(
        f"{subtask_id}:{live_sha}:{ok}".encode("utf-8")
    ).hexdigest() if ok else ""

    dev_mr_iid = row.get("dev_mr_iid")
    dev_mr_url = str(row.get("dev_mr_url") or "")
    if ok and pub_token:
        _ensure_dev_branch(gpid, str(row.get("base_main_sha") or live_sha), pub_token)
        dev_mr_iid, dev_mr_url = _ensure_dev_mr(
            gpid=gpid,
            branch_name=branch_name,
            req_code=row["req_code"],
            req_title=row["req_title"],
            api_contract=row.get("api_contract") or {},
            changed_paths=changed_paths,
            project_cfg=project_cfg,
            pub_token=pub_token,
            round_no=round_no,
            feedback_text=f"人工提交同步 ({author}: {commit_title})",
            sandbox_summary=test_out,
        )

    new_status = "owner_review" if ok else "manual_takeover"
    with _db("control") as conn:
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET current_head_sha = %s,
                last_verified_sha = CASE WHEN %s THEN %s ELSE last_verified_sha END,
                status = %s,
                dev_mr_iid = %s,
                dev_mr_url = %s,
                last_error = %s,
                updated_at = now()
            WHERE id = %s
            """,
            (live_sha, ok, live_sha, new_status, dev_mr_iid, dev_mr_url, "" if ok else f"人工提交沙盒单测失败：\n{test_out}", subtask_id),
        )
        conn.execute(
            """
            INSERT INTO requirement_iterations
                (subtask_id, round_no, trigger_type, actor_name, feedback_text,
                 base_sha, head_sha, changed_paths, sandbox_passed, sandbox_summary, receipt_digest)
            VALUES (%s, %s, 'human_push', %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                subtask_id,
                round_no,
                author,
                note or commit_title or "人工本地推送提交",
                str(row.get("current_head_sha") or ""),
                live_sha,
                Jsonb(changed_paths),
                ok,
                test_out[:2000],
                receipt_digest,
            ),
        )
    if ok:
        req_id_str = str(row["requirement_id"])
        _maybe_launch_downstream_subtasks(req_id_str, actor_name)
        _sync_requirement_candidate(req_id_str)
        maybe_trigger_cross_repo_audit_async(req_id_str)
    return {"id": str(row["requirement_id"])}


_SYNC_HUMAN_LOCK = threading.Lock()
_SYNC_HUMAN_INFLIGHT: dict[str, dict[str, Any]] = {}


def get_sync_human_inflight(subtask_id: str) -> dict[str, Any] | None:
    """Return active async human-commit sync info (backed by durable `v2_worker_jobs` with in-process fallback)."""
    sid = str(subtask_id)
    q_info = v2_queue.get_active_job("sync_human_commits", subtask_id=sid)
    if q_info:
        return q_info
    now_m = time.monotonic()
    with _SYNC_HUMAN_LOCK:
        info = _SYNC_HUMAN_INFLIGHT.get(sid)
        if not info:
            return None
        elapsed = max(0, int(now_m - float(info.get("started_mono") or now_m)))
        if elapsed > 300:
            _SYNC_HUMAN_INFLIGHT.pop(sid, None)
            return None
        return {
            "active": True,
            "started_at": str(info.get("started_at") or ""),
            "elapsed_sec": elapsed,
            "actor_name": str(info.get("actor_name") or ""),
        }


def start_sync_human_commits_async(subtask_id: str, *, actor_name: str, note: str = "") -> dict[str, Any]:
    """Validate subtask and enqueue durable async human-commit sync + sandbox verification job."""
    sid = str(subtask_id)
    with _db("console") as conn:
        row = conn.execute("SELECT id, requirement_id FROM requirement_subtasks WHERE id = %s", (sid,)).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    rid = str(row["requirement_id"])
    started_iso = _iso_now()
    if v2_queue.durable_queue_enabled():
        jid, existing = v2_queue.enqueue_unique_job(
            "sync_human_commits",
            {"subtask_id": sid, "actor_name": actor_name, "note": note},
            requirement_id=rid,
            subtask_id=sid,
            max_attempts=1,
        )
        if existing:
            raise RuntimeError(f"后台正在同步该仓人工提交并执行沙盒单测（操作人 {existing.get('actor_name') or '研发'}，已运行 {existing.get('elapsed_sec', 0)}s），请稍候")
        return {"started": True, "job_id": jid, "started_at": started_iso, "durable": True}

    now_m = time.monotonic()
    with _SYNC_HUMAN_LOCK:
        existing = _SYNC_HUMAN_INFLIGHT.get(sid)
        if existing and (now_m - float(existing.get("started_mono") or now_m)) <= 300:
            el = max(0, int(now_m - float(existing.get("started_mono") or now_m)))
            raise RuntimeError(f"后台正在同步该仓人工提交并执行沙盒单测（操作人 {existing.get('actor_name') or '研发'}，已运行 {el}s），请稍候")
        _SYNC_HUMAN_INFLIGHT[sid] = {"started_mono": now_m, "started_at": started_iso, "actor_name": actor_name}

    def _runner() -> None:
        try:
            sync_human_commits(sid, actor_name=actor_name, note=note)
        except Exception as exc:
            try:
                with _db("control") as conn:
                    conn.execute(
                        "UPDATE requirement_subtasks SET last_error = %s, updated_at = now() WHERE id = %s",
                        (f"同步人工提交失败：{exc}"[:2000], sid),
                    )
            except Exception:
                pass
        finally:
            with _SYNC_HUMAN_LOCK:
                _SYNC_HUMAN_INFLIGHT.pop(sid, None)

    threading.Thread(target=_runner, name=f"fde-sync-human-{sid[:8]}", daemon=True).start()
    return {"started": True, "started_at": started_iso, "durable": False}


def handback_to_ai(subtask_id: str, *, actor_name: str, feedback_text: str) -> dict[str, Any]:
    with _db("control") as conn:
        sub = conn.execute("SELECT * FROM requirement_subtasks WHERE id = %s", (subtask_id,)).fetchone()
        if not sub:
            raise ValueError("子任务不存在")
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET execution_owner = 'ai', status = 'ai_working', last_error = '', updated_at = now()
            WHERE id = %s
            """,
            (subtask_id,),
        )
        req_id = str(sub["requirement_id"])
    launch_subtask_ai_async(
        subtask_id,
        trigger_type="owner_reject",
        actor_name=actor_name,
        feedback_text=feedback_text or "人工接管后交回 AI 基于最新分支提交继续完善",
    )
    return {"id": req_id}


def owner_reject_rework(subtask_id: str, *, gl_token: str, gl_user: dict[str, Any], comment: str) -> dict[str, Any]:
    if not comment.strip():
        raise ValueError("驳回给 AI 重改时，请填写具体的修改意见")
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.*, p.gitlab_project_id
            FROM requirement_subtasks s JOIN projects p ON p.id = s.project_id
            WHERE s.id = %s
            """,
            (subtask_id,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    gpid = int(row["gitlab_project_id"])
    # Verify Developer 30+ permission on GitLab
    if not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 30:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Developer (30+) 权限")
    if row.get("dev_mr_iid"):
        _gitlab_api(
            "POST",
            f"/api/v4/projects/{gpid}/merge_requests/{int(row['dev_mr_iid'])}/notes",
            token=gl_token,
            use_bearer=True,
            payload={"body": f"↩️ **[FDE 代码负责人初审驳回 · 触发 AI 自动重改]**\n\n审批人：`@{gl_user['username']}`\n\n修改意见：{comment.strip()}"},
        )
    with _db("control") as conn:
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET execution_owner = 'ai', status = 'ai_working', last_error = '', updated_at = now()
            WHERE id = %s
            """,
            (subtask_id,),
        )
        conn.execute(
            "UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s",
            (str(row["requirement_id"]),),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(%s,%s,%s,'v2.subtask.owner_reject','ok',%s)",
            (int(gl_user["id"]), str(gl_user["username"]), int(row["project_id"]), Jsonb({"subtask_id": subtask_id, "comment": comment[:300]})),
        )
    launch_subtask_ai_async(
        subtask_id,
        trigger_type="owner_reject",
        actor_name=str(gl_user["username"]),
        feedback_text=comment.strip(),
    )
    return {"id": str(row["requirement_id"])}


def _inspect_dev_conflict(
    gpid: int,
    default_branch: str,
    branch_name: str,
    mr_iid: int,
    *,
    token: str | None = None,
    use_bearer: bool = False,
    mr_obj: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Detect dev MR merge conflicts and pinpoint exact overlapping files & unmerged dev commits."""
    mr = mr_obj
    if mr is None:
        st_mr, data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=token, use_bearer=use_bearer)
        if st_mr != 200 or not isinstance(data, dict):
            return None
        mr = data
    if mr.get("state") != "opened":
        return None
    if mr.get("has_conflicts") is not True and mr.get("detailed_merge_status") != "conflict":
        return None

    enc_main = urllib.parse.quote(default_branch, safe="")
    enc_branch = urllib.parse.quote(branch_name, safe="")
    dev_paths: set[str] = set()
    dev_commits: list[str] = []
    st_d, cmp_d = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/compare?from={enc_main}&to=dev", token=token, use_bearer=use_bearer)
    if st_d == 200 and isinstance(cmp_d, dict):
        for d in (cmp_d.get("diffs") or []):
            p = str(d.get("new_path") or d.get("old_path") or "")
            if p:
                dev_paths.add(p)
        for c in (cmp_d.get("commits") or [])[-5:]:
            title = str(c.get("title") or "").strip()
            sha = str(c.get("short_id") or c.get("id") or "")[:8]
            if title:
                dev_commits.append(f"{sha} {title}".strip())

    br_paths: set[str] = set()
    st_b, cmp_b = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/compare?from={enc_main}&to={enc_branch}", token=token, use_bearer=use_bearer)
    if st_b == 200 and isinstance(cmp_b, dict):
        for d in (cmp_b.get("diffs") or []):
            p = str(d.get("new_path") or d.get("old_path") or "")
            if p:
                br_paths.add(p)

    overlapping = sorted(dev_paths & br_paths) or sorted(br_paths)[:6]
    return {
        "has_conflicts": True,
        "mr_iid": int(mr_iid),
        "conflicting_files": overlapping,
        "dev_commits": list(reversed(dev_commits)),
    }


def owner_approve_merge_dev(subtask_id: str, *, gl_token: str, gl_user: dict[str, Any], comment: str = "") -> dict[str, Any]:
    """Code Owner approves and merges `fde/req-... -> dev` keeping source branch intact."""
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.*, r.code AS req_code, r.title AS req_title, r.source_chat_id, r.app_group_id,
                   p.gitlab_project_id, p.label AS project_label, rev.config AS project_config
            FROM requirement_subtasks s
            JOIN requirements r ON r.id = s.requirement_id
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.id = %s
            """,
            (subtask_id,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    gpid = int(row["gitlab_project_id"])
    cfg = row.get("project_config") or {}
    default_branch = str(cfg.get("default_branch") or "main")
    if not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 30:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Developer (30+) 权限")
    mr_iid = row.get("dev_mr_iid")
    if not mr_iid:
        raise RuntimeError("尚未生成指向 dev 的联调 MR")

    # Verify live branch head matches verified SHA (no unsynced human pushes)
    enc_b = urllib.parse.quote(str(row["branch_name"]), safe="")
    st_b, b_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}", token=gl_token, use_bearer=True)
    if st_b == 200 and isinstance(b_data, dict):
        live_sha = str((b_data.get("commit") or {}).get("id") or "")
        if live_sha and row.get("last_verified_sha") and live_sha != row["last_verified_sha"]:
            raise RuntimeError("检测到分支上有尚未复测的新提交，请先点击「同步提交并重跑沙盒测试」后再合入 dev")

    st_mr, mr = _gitlab_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=gl_token, use_bearer=True)
    if st_mr != 200 or not isinstance(mr, dict):
        raise RuntimeError(f"读取 dev 联调 MR !{mr_iid} 失败 (HTTP {st_mr})")
    if mr.get("state") == "opened":
        conflict = _inspect_dev_conflict(
            gpid, default_branch, str(row["branch_name"]), int(mr_iid),
            token=gl_token, use_bearer=True, mr_obj=mr,
        )
        if conflict:
            cfiles = "、".join(conflict.get("conflicting_files") or []) or "未知文件"
            ccommits = "；".join((conflict.get("dev_commits") or [])[:2])
            commit_hint = f"；dev 上存在未上线提交：{ccommits}" if ccommits else ""
            raise RuntimeError(
                f"与测试联调分支 dev 存在代码冲突（冲突文件：{cfiles}{commit_hint}）。"
                f"切勿在 GitLab 把 dev 反向合并回当前分支！请直接点击看板「🤖 AI 在 dev 侧无污染融合」按钮，在保持源分支 100% 干净的前提下完成联调融合。"
            )
        title = str(mr.get("title") or "")
        if mr.get("draft") or re.match(r"^(Draft|WIP):\s*", title, re.I):
            clean = re.sub(r"^(Draft|WIP):\s*", "", title, flags=re.I).strip()
            _gitlab_api("PUT", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=gl_token, use_bearer=True, payload={"title": clean})
        note = f"✅ **[FDE 代码负责人初审通过 · 合入 dev 联调]** 审批人：`@{gl_user['username']}`"
        if comment.strip():
            note += f"\n\n{comment.strip()}"
        _gitlab_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/notes", token=gl_token, use_bearer=True, payload={"body": note})
        # CRITICAL: should_remove_source_branch MUST be False so clean fde/req-... survives for main MR!
        m_st, m_resp = _gitlab_api(
            "PUT",
            f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/merge",
            token=gl_token,
            use_bearer=True,
            payload={"should_remove_source_branch": False},
        )
        if m_st not in (200, 201):
            msg = m_resp.get("message") if isinstance(m_resp, dict) else str(m_resp)
            raise RuntimeError(f"合入 dev 失败 (HTTP {m_st})：{msg}（若为代码冲突请使用「AI 在 dev 侧无污染融合」按钮）")
    elif mr.get("state") != "merged":
        raise RuntimeError(f"MR !{mr_iid} 状态为 {mr.get('state')}，无法合入")

    req_id = str(row["requirement_id"])
    approval_obj = {
        "actor_id": int(gl_user["id"]),
        "actor_name": str(gl_user["username"]),
        "comment": comment.strip(),
        "approved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    all_ready = False
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_subtasks SET status = 'merged_to_dev', owner_approval = %s, updated_at = now() WHERE id = %s",
            (Jsonb(approval_obj), subtask_id),
        )
        subs = conn.execute("SELECT status FROM requirement_subtasks WHERE requirement_id = %s", (req_id,)).fetchall()
        if subs and all(s["status"] in ("merged_to_dev", "main_mr_open", "merged_to_main") for s in subs):
            conn.execute(
                "UPDATE requirements SET status = 'ready_for_test_deploy', updated_at = now() WHERE id = %s",
                (req_id,),
            )
            all_ready = True
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(%s,%s,%s,'v2.subtask.merge_dev','ok',%s)",
            (int(gl_user["id"]), str(gl_user["username"]), int(row["project_id"]), Jsonb({"subtask_id": subtask_id, "dev_mr_iid": mr_iid})),
        )

    if all_ready:
        _feishu_notify(
            row.get("source_chat_id") or "",
            f"🎯 [FDE {row['req_code']}] 全部关联仓库均已初审通过并合入 `dev` 联调分支！\n"
            f"- 需求：{row['req_title']}\n"
            f"请测试人员 / 代码负责人前往 FDE 需求协同看板点击「🚀 部署测试环境」并开展整平台人工测试。",
            mentions=_qa_mentions(row.get("app_group_id")),
        )
    return {"id": req_id}


_JS_VUE_SECTION_KEY_RE = re.compile(
    r"^\s*(computed|methods|watch|props|components|emits|directives|mixins|provide|inject)\s*:\s*\{"
)
_JS_VUE_HOOK_KEY_RE = re.compile(
    r"^\s*(data|setup|beforeCreate|created|beforeMount|mounted|beforeUpdate|updated|beforeUnmount|unmounted|beforeDestroy|destroyed)\s*\("
)
_JS_MEMBER_KEY_RE = re.compile(
    r"^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*(?:\(|:)"
)
_JS_TOP_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
)


def _check_test_regression_guard(path: str, before_text: str, after_text: str) -> list[str]:
    """AST guard preventing AI from deleting tests, adding skips, or stripping assertions to fake green builds."""
    if not path.lower().endswith(".py") or not before_text or not after_text or before_text == after_text:
        return []
    import ast as _ast

    try:
        t_before = _ast.parse(before_text, filename=path)
        t_after = _ast.parse(after_text, filename=path)
    except SyntaxError:
        return []  # SyntaxError is already reported by _detect_semantic_merge_duplications

    def _inspect(tree: _ast.AST) -> tuple[dict[str, int], int, int]:
        tests: dict[str, int] = {}
        skips = 0
        total_asserts = 0

        def _is_skip_dec(dec: _ast.AST) -> bool:
            if isinstance(dec, _ast.Call):
                dec = dec.func
            if isinstance(dec, _ast.Name):
                return dec.id.lower().startswith("skip")
            if isinstance(dec, _ast.Attribute):
                return dec.attr.lower().startswith("skip")
            return False

        def _count_asserts(fn_node: _ast.AST) -> tuple[int, int]:
            a_cnt = 0
            s_cnt = 0
            for sub in _ast.walk(fn_node):
                if isinstance(sub, _ast.Assert):
                    a_cnt += 1
                elif isinstance(sub, _ast.Call):
                    fn = sub.func
                    if isinstance(fn, _ast.Attribute):
                        if fn.attr.startswith("assert"):
                            # Reject trivial assertTrue(True) / assertEqual(1, 1) no-op cheating
                            if fn.attr == "assertTrue" and len(sub.args) == 1 and isinstance(sub.args[0], _ast.Constant) and sub.args[0].value is True:
                                continue
                            a_cnt += 1
                        elif fn.attr == "skipTest":
                            s_cnt += 1
            return a_cnt, s_cnt

        for node in getattr(tree, "body", []):
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                if any(_is_skip_dec(d) for d in node.decorator_list):
                    skips += 1
                ac, sc = _count_asserts(node)
                tests[node.name] = ac
                total_asserts += ac
                skips += sc
            elif isinstance(node, _ast.ClassDef):
                if any(_is_skip_dec(d) for d in node.decorator_list):
                    skips += 1
                for sub in node.body:
                    if isinstance(sub, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and sub.name.startswith("test_"):
                        if any(_is_skip_dec(d) for d in sub.decorator_list):
                            skips += 1
                        ac, sc = _count_asserts(sub)
                        tests[f"{node.name}.{sub.name}"] = ac
                        total_asserts += ac
                        skips += sc
        return tests, skips, total_asserts

    b_tests, b_skips, b_asserts = _inspect(t_before)
    a_tests, a_skips, a_asserts = _inspect(t_after)
    if not b_tests:
        return []
    issues: list[str] = []
    if a_skips > b_skips:
        issues.append(f"{path} 严禁新增 skip / skipTest 跳过测试用例（原跳过 {b_skips} 处，现 {a_skips} 处）")
    missing = sorted(set(b_tests) - set(a_tests))
    if len(a_tests) < len(b_tests):
        preview = ", ".join(missing[:4]) + (" 等" if len(missing) > 4 else "")
        issues.append(f"{path} 严禁删除或减少测试用例（原 {len(b_tests)} 个，现 {len(a_tests)} 个；缺失：{preview}）")
    emptied = [name for name, b_cnt in b_tests.items() if b_cnt > 0 and name in a_tests and a_tests[name] == 0]
    if emptied:
        issues.append(f"{path} 严禁清空测试用例内的断言：{', '.join(emptied[:4])}")
    if b_asserts > 0 and a_asserts < b_asserts:
        issues.append(f"{path} 严禁减少测试文件内的断言总数（原 {b_asserts} 条，现 {a_asserts} 条），允许兼容改写但不可删减校验")
    return issues


def _check_js_syntax_with_node(path: str, src: str, ext: str) -> list[str]:
    """Run real `node --check` syntax verification on JS/MJS/CJS and non-TS Vue <script> blocks when Node is installed."""
    node_bin = shutil.which("node")
    if not node_bin or not src.strip() or ext not in (".js", ".mjs", ".cjs", ".vue"):
        return []
    suffix = ".mjs" if ext == ".mjs" else (".cjs" if ext == ".cjs" else ".js")
    try:
        with tempfile.TemporaryDirectory(prefix="fde-js-chk-") as td:
            f_path = Path(td) / f"check{suffix}"
            f_path.write_text(src, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(f_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if proc.returncode == 0:
                return []
            err = (proc.stderr or proc.stdout or "").strip()
            # Retry as ESM (.mjs) if the file uses ES module import/export without package.json "type":"module"
            if suffix == ".js" and ("outside a module" in err or "Unexpected token 'export'" in err):
                f_mjs = Path(td) / "check.mjs"
                f_mjs.write_text(src, encoding="utf-8")
                proc2 = subprocess.run(
                    [node_bin, "--check", str(f_mjs)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                )
                if proc2.returncode == 0:
                    return []
                err = (proc2.stderr or proc2.stdout or "").strip()
            # Extract concise syntax error lines (skip noisy Node stack trace)
            lines = [ln.strip() for ln in err.splitlines() if ln.strip() and not ln.strip().startswith("at ") and not ln.strip().startswith("Node.js v")]
            brief = " | ".join(lines[:4])[:320] if lines else "JavaScript SyntaxError"
            brief = brief.replace(str(td) + "/", "").replace(str(td) + "\\", "")
            return [f"{path} JS 真实语法错误（node --check）：{brief}"]
    except Exception:
        return []


def _detect_semantic_merge_duplications(path: str, text: str) -> list[str]:
    """Catch silent semantic merge bugs that pass `git merge-file` and syntax checks.

    Examples caught:
    - JS/TS/Vue: duplicate `computed:`, `methods:`, `watch:`, `data()`, `mounted()` blocks
      inside the exact same `{ ... }` object scope (where the second silently overwrites the first).
    - JS/TS/Vue: duplicate member names inside the same `computed:` / `methods:` / `watch:` block,
      or duplicate top-level `function foo(...)` declarations.
    - Python: SyntaxError, duplicate module-level `def`/`class`, or duplicate method names inside
      the same class (excluding `@overload`, `@property`, `@x.setter`, `@x.deleter`).
    """
    issues: list[str] = []
    if not text:
        return issues
    low = path.replace("\\", "/").lower()
    ext = "." + low.rsplit(".", 1)[-1] if "." in low.rsplit("/", 1)[-1] else ""

    if ext == ".py":
        import ast as _ast
        try:
            tree = _ast.parse(text, filename=path)
        except SyntaxError as exc:
            issues.append(f"{path} Python 语法错误（第 {exc.lineno or '?'} 行）：{exc.msg}")
            return issues

        def _is_exempt_decorator(dec: Any) -> bool:
            if isinstance(dec, _ast.Name) and dec.id in ("overload", "property"):
                return True
            if isinstance(dec, _ast.Attribute) and dec.attr in ("overload", "setter", "deleter", "getter"):
                return True
            return False

        seen_top: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                decs = getattr(node, "decorator_list", []) or []
                if any(_is_exempt_decorator(d) for d in decs):
                    continue
                if node.name in seen_top:
                    issues.append(
                        f"{path} 存在重复的顶层定义 `{node.name}`（第 {seen_top[node.name]} 行与第 {node.lineno} 行），后者会覆盖前者"
                    )
                else:
                    seen_top[node.name] = node.lineno
            if isinstance(node, _ast.ClassDef):
                seen_methods: dict[str, int] = {}
                for sub in node.body:
                    if isinstance(sub, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                        decs = getattr(sub, "decorator_list", []) or []
                        if any(_is_exempt_decorator(d) for d in decs):
                            continue
                        if sub.name in seen_methods:
                            issues.append(
                                f"{path} 类 `{node.name}` 内存在重复方法 `{sub.name}`（第 {seen_methods[sub.name]} 行与第 {sub.lineno} 行），后者会覆盖前者"
                            )
                        else:
                            seen_methods[sub.name] = sub.lineno
        return issues

    if ext in (".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".vue"):
        src = text
        line_offset = 0
        vue_is_ts = False
        if ext == ".vue":
            m_script = re.search(r"<script([^>]*)>([\s\S]*?)</script>", text, re.IGNORECASE)
            if not m_script:
                return issues
            script_attrs = m_script.group(1) or ""
            vue_is_ts = bool(re.search(r'\blang\s*=\s*["\'](?:ts|tsx)["\']', script_attrs, re.IGNORECASE))
            line_offset = text[: m_script.start(2)].count("\n")
            src = m_script.group(2)
        if ext in (".js", ".mjs", ".cjs") or (ext == ".vue" and not vue_is_ts):
            issues.extend(_check_js_syntax_with_node(path, src, ext))

        # Scope stack: each entry is {"section": Optional[str], "sections": {key: lineno}, "members": {key: lineno}}
        # Root scope (index 0) represents top-level module scope.
        scopes: list[dict[str, Any]] = [{"section": None, "sections": {}, "members": {}}]
        seen_top_funcs: dict[str, int] = {}
        in_block_comment = False
        in_quote: str | None = None  # "'", '"', or '`'

        for idx, raw_line in enumerate(src.splitlines(), start=1):
            lineno = idx + line_offset
            # Check declarations at the line's starting scope (only when not inside a multi-line comment or template string)
            if not in_block_comment and in_quote is None:
                stripped = raw_line.strip()
                if stripped and not stripped.startswith("//") and not stripped.startswith("/*") and not stripped.startswith("*"):
                    cur_scope = scopes[-1]
                    if len(scopes) == 1:
                        m_fn = _JS_TOP_FUNC_RE.match(raw_line)
                        if m_fn:
                            fn_name = m_fn.group(1)
                            if fn_name in seen_top_funcs:
                                issues.append(
                                    f"{path} 存在重复的顶层函数 `{fn_name}`（第 {seen_top_funcs[fn_name]} 行与第 {lineno} 行），后者会静默覆盖前者"
                                )
                            else:
                                seen_top_funcs[fn_name] = lineno
                    else:
                        m_sec = _JS_VUE_SECTION_KEY_RE.match(raw_line)
                        m_hook = _JS_VUE_HOOK_KEY_RE.match(raw_line) if not m_sec else None
                        if m_sec:
                            sec_key = m_sec.group(1)
                            if sec_key in cur_scope["sections"]:
                                issues.append(
                                    f"{path} 同一对象作用域内存在重复的 `{sec_key}:` 块（第 {cur_scope['sections'][sec_key]} 行与第 {lineno} 行），JS 中后者会静默覆盖前者导致功能失效，必须合并为同一个 `{sec_key}: {{ ... }}` 块"
                                )
                            else:
                                cur_scope["sections"][sec_key] = lineno
                        elif m_hook and cur_scope.get("section") is None:
                            hook_key = m_hook.group(1)
                            if hook_key in cur_scope["sections"]:
                                issues.append(
                                    f"{path} 同一对象作用域内存在重复的生命周期/钩子 `{hook_key}()`（第 {cur_scope['sections'][hook_key]} 行与第 {lineno} 行），JS 中后者会静默覆盖前者，必须合并"
                                )
                            else:
                                cur_scope["sections"][hook_key] = lineno
                        elif cur_scope.get("section") in ("computed", "methods", "watch", "props", "components"):
                            m_mem = _JS_MEMBER_KEY_RE.match(raw_line)
                            if m_mem:
                                mem_name = m_mem.group(1)
                                if mem_name not in ("if", "for", "while", "switch", "catch", "return", "case", "default"):
                                    if mem_name in cur_scope["members"]:
                                        issues.append(
                                            f"{path} 的 `{cur_scope['section']}` 块内存在重复成员 `{mem_name}`（第 {cur_scope['members'][mem_name]} 行与第 {lineno} 行），后者会覆盖前者"
                                        )
                                    else:
                                        cur_scope["members"][mem_name] = lineno

            # Advance brace scope state across raw_line, skipping strings & comments
            pending_section: str | None = None
            if not in_block_comment and in_quote is None:
                m_sec_open = _JS_VUE_SECTION_KEY_RE.match(raw_line)
                if m_sec_open:
                    pending_section = m_sec_open.group(1)
            i = 0
            n = len(raw_line)
            while i < n:
                ch = raw_line[i]
                nxt = raw_line[i + 1] if i + 1 < n else ""
                if in_block_comment:
                    if ch == "*" and nxt == "/":
                        in_block_comment = False
                        i += 2
                        continue
                    i += 1
                    continue
                if in_quote is not None:
                    if ch == "\\":
                        i += 2
                        continue
                    if ch == in_quote:
                        in_quote = None
                    i += 1
                    continue
                if ch == "/" and nxt == "/":
                    break
                if ch == "/" and nxt == "*":
                    in_block_comment = True
                    i += 2
                    continue
                if ch in ("'", '"', "`"):
                    in_quote = ch
                    i += 1
                    continue
                if ch == "{":
                    scopes.append({"section": pending_section, "sections": {}, "members": {}})
                    pending_section = None
                elif ch == "}":
                    if len(scopes) > 1:
                        scopes.pop()
                i += 1
            # Single/double quoted JS strings cannot span lines without backslash
            if in_quote in ("'", '"') and not raw_line.rstrip().endswith("\\"):
                in_quote = None

    return issues


_DEV_MERGE_LOCK = threading.Lock()
_DEV_MERGE_INFLIGHT: dict[str, dict[str, Any]] = {}


def get_dev_merge_inflight(subtask_id: str) -> dict[str, Any] | None:
    """Return active dev-side 3-way merge runtime info (durable `v2_worker_jobs` first, in-memory fallback)."""
    sid = str(subtask_id)
    q_info = v2_queue.get_active_job("dev_conflict_resolve", subtask_id=sid)
    if q_info:
        return q_info
    now_m = time.monotonic()
    with _DEV_MERGE_LOCK:
        info = _DEV_MERGE_INFLIGHT.get(sid)
        if not info:
            return None
        elapsed = max(0, int(now_m - float(info.get("started_mono") or now_m)))
        if elapsed > 600:
            _DEV_MERGE_INFLIGHT.pop(sid, None)
            return None
        return {
            "active": True,
            "started_at": str(info.get("started_at") or ""),
            "elapsed_sec": elapsed,
            "actor_name": str(info.get("actor_name") or ""),
        }


def start_dev_conflict_resolve_async(
    subtask_id: str,
    *,
    gl_token: str,
    gl_user: dict[str, Any],
    comment: str = "",
) -> dict[str, Any]:
    """Validate permissions synchronously, acquire an exclusive durable lock, and dispatch dev 3-way merge to `fde-v2-worker`.

    Never persists raw user OAuth tokens in PostgreSQL; worker uses project publication token with verified actor attribution.
    """
    sid = str(subtask_id)
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.id, s.requirement_id, s.branch_name, s.last_verified_sha, s.status, p.gitlab_project_id
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            WHERE s.id = %s
            """,
            (sid,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    if row["status"] == "merged_to_dev":
        raise RuntimeError("该子仓已完成 dev 融合，请刷新页面")
    gpid = int(row["gitlab_project_id"])
    if not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 30:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Developer (30+) 权限")
    enc_b = urllib.parse.quote(str(row["branch_name"]), safe="")
    st_b, b_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}", token=gl_token, use_bearer=True)
    if st_b == 200 and isinstance(b_data, dict):
        live_sha = str((b_data.get("commit") or {}).get("id") or "")
        if live_sha and row.get("last_verified_sha") and live_sha != row["last_verified_sha"]:
            raise RuntimeError("检测到源分支有尚未复测的新提交，请先点击「同步提交并重跑沙盒测试」后再融合")

    started_iso = _iso_now()
    actor_name = str(gl_user.get("username") or gl_user.get("name") or "owner")
    safe_user = {
        "id": int(gl_user.get("id") or 0),
        "username": str(gl_user.get("username") or "owner"),
        "name": str(gl_user.get("name") or gl_user.get("username") or "owner"),
        "email": str(gl_user.get("email") or ""),
        "is_admin": bool(gl_user.get("is_admin", False)),
    }

    if v2_queue.durable_queue_enabled():
        jid, existing = v2_queue.enqueue_unique_job(
            "dev_conflict_resolve",
            {"subtask_id": sid, "gl_user": safe_user, "actor_name": actor_name, "comment": comment},
            requirement_id=str(row["requirement_id"]),
            subtask_id=sid,
            max_attempts=1,
        )
        if existing:
            raise RuntimeError(
                f"AI 正在后台执行该仓 dev 侧无污染融合（操作人 {existing.get('actor_name') or '研发'}，已运行 {existing.get('elapsed_sec', 0)}s），请等待本轮完成"
            )
        try:
            with _db("control") as conn:
                conn.execute(
                    "UPDATE requirement_subtasks SET last_failure_kind = CASE WHEN last_failure_kind = 'dev_merge' THEN '' ELSE last_failure_kind END, "
                    "last_error = CASE WHEN last_failure_kind = 'dev_merge' THEN '' ELSE last_error END, updated_at = now() WHERE id = %s",
                    (sid,),
                )
        except Exception:
            pass
        return {
            "started": True,
            "job_id": jid,
            "subtask_id": sid,
            "started_at": started_iso,
            "actor_name": actor_name,
            "durable": True,
        }

    now_m = time.monotonic()
    with _DEV_MERGE_LOCK:
        existing = _DEV_MERGE_INFLIGHT.get(sid)
        if existing and (now_m - float(existing.get("started_mono") or now_m)) <= 600:
            el = max(0, int(now_m - float(existing.get("started_mono") or now_m)))
            raise RuntimeError(f"AI 正在后台执行该仓 dev 侧无污染融合（操作人 {existing.get('actor_name') or '研发'}，已运行 {el}s），请等待本轮完成")
        _DEV_MERGE_INFLIGHT[sid] = {
            "req_id": str(row["requirement_id"]),
            "started_mono": now_m,
            "started_at": started_iso,
            "actor_name": actor_name,
        }

    # Clear stale dev_merge error while the new run is active
    try:
        with _db("control") as conn:
            conn.execute(
                "UPDATE requirement_subtasks SET last_failure_kind = CASE WHEN last_failure_kind = 'dev_merge' THEN '' ELSE last_failure_kind END, "
                "last_error = CASE WHEN last_failure_kind = 'dev_merge' THEN '' ELSE last_error END, updated_at = now() WHERE id = %s",
                (sid,),
            )
    except Exception:
        pass

    def _runner() -> None:
        try:
            ai_resolve_dev_conflict_cleanly(sid, gl_token=gl_token, gl_user=dict(gl_user), comment=comment)
        except Exception as exc:
            err_msg = str(exc) or f"AI dev 侧融合异常：{type(exc).__name__}"
            try:
                with _db("control") as conn:
                    conn.execute(
                        "UPDATE requirement_subtasks SET last_failure_kind = 'dev_merge', last_error = %s, updated_at = now() WHERE id = %s",
                        (err_msg[:2000], sid),
                    )
            except Exception:
                pass
        finally:
            with _DEV_MERGE_LOCK:
                _DEV_MERGE_INFLIGHT.pop(sid, None)

    threading.Thread(target=_runner, name=f"fde-dev-merge-{sid[:8]}", daemon=True).start()
    return {
        "started": True,
        "subtask_id": sid,
        "started_at": started_iso,
        "actor_name": actor_name,
        "durable": False,
    }


def ai_resolve_dev_conflict_cleanly(
    subtask_id: str,
    *,
    gl_token: str,
    gl_user: dict[str, Any],
    comment: str = "",
    skip_permission_recheck: bool = False,
) -> dict[str, Any]:
    """Perform a clean forward-only 3-way AI merge onto `dev` WITHOUT ever modifying the clean `fde/req-*` source branch."""
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.*, r.code AS req_code, r.title AS req_title, r.source_chat_id, r.app_group_id,
                   p.gitlab_project_id, p.label AS project_label, p.path AS project_path,
                   rev.config AS project_config
            FROM requirement_subtasks s
            JOIN requirements r ON r.id = s.requirement_id
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.id = %s
            """,
            (subtask_id,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    gpid = int(row["gitlab_project_id"])
    cfg = row.get("project_config") or {}
    default_branch = str(cfg.get("default_branch") or "main")
    branch_name = str(row["branch_name"])
    test_command = list(cfg.get("command") or cfg.get("test_command") or [])

    if not skip_permission_recheck and not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 30:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Developer (30+) 权限")

    _dm_t0 = time.monotonic()
    _dm_started = _iso_now()
    pub_token = str((_load_broker_tokens().get(gpid) or {}).get("publication_token") or "")
    read_tok = pub_token or None
    api_tok = gl_token or pub_token
    api_bearer = bool(gl_token)
    # Verify source branch head matches verified SHA
    enc_b = urllib.parse.quote(branch_name, safe="")
    st_b, b_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}", token=api_tok or None, use_bearer=api_bearer)
    if st_b == 200 and isinstance(b_data, dict):
        live_sha = str((b_data.get("commit") or {}).get("id") or "")
        if live_sha and row.get("last_verified_sha") and live_sha != row["last_verified_sha"]:
            raise RuntimeError("检测到源分支有尚未复测的新提交，请先点击「同步提交并重跑沙盒测试」后再融合")

    main_files = _gitlab_repo_files(gpid, default_branch, token=read_tok)
    dev_files = _gitlab_repo_files(gpid, "dev", token=read_tok)
    branch_files = _gitlab_repo_files(gpid, branch_name, token=read_tok)
    if not dev_files or not branch_files:
        raise RuntimeError("无法读取 GitLab 的 dev 或功能分支完整代码，请稍后重试")

    dev_changed = {p for p in (set(main_files) | set(dev_files)) if dev_files.get(p) != main_files.get(p)}
    branch_changed = {p for p in (set(main_files) | set(branch_files)) if branch_files.get(p) != main_files.get(p)}
    overlapping = sorted(dev_changed & branch_changed)
    non_overlapping = sorted(branch_changed - dev_changed)

    base_merged = dict(dev_files)
    for p in non_overlapping:
        if p in branch_files:
            base_merged[p] = branch_files[p]
        else:
            base_merged.pop(p, None)

    merge_summary = f"正向合入 {len(non_overlapping)} 个无冲突文件"
    merged_dev_files = dict(base_merged)
    last_test_err = ""
    passed = False
    adapted_test_files: list[str] = []
    dev_compat_business_files: list[str] = []

    def _persist_dev_merge_error(err_msg: str) -> None:
        try:
            with _db("control") as conn:
                conn.execute(
                    "UPDATE requirement_subtasks SET last_failure_kind = 'dev_merge', last_error = %s, updated_at = now() WHERE id = %s",
                    (err_msg[:2000], subtask_id),
                )
        except Exception:
            pass

    def _is_test_file_path(path: str) -> bool:
        low = path.replace("\\", "/").lower()
        base = low.rsplit("/", 1)[-1]
        return (
            low.startswith("tests/")
            or low.startswith("test/")
            or "/tests/" in low
            or "/test/" in low
            or base.startswith("test_")
            or "_test." in base
            or ".test." in base
            or ".spec." in base
        )

    def _extract_failing_test_files(test_output: str, repo_map: dict[str, str]) -> list[str]:
        found: list[str] = []
        for fp in sorted(repo_map.keys()):
            if not _is_test_file_path(fp):
                continue
            base = fp.replace("\\", "/").rsplit("/", 1)[-1]
            stem = base.rsplit(".", 1)[0]
            if fp in test_output or base in test_output or (len(stem) >= 6 and stem in test_output):
                found.append(fp)
        return found

    working_files = dict(base_merged)

    def _pick_same_origin_added_test(path: str, dev_txt: str, br_txt: str) -> str | None:
        """For a newly added test file (not in main) present on both dev & branch from the same requirement:
        - If branch added new test symbols not on dev, prefer branch latest (avoids 7KB full-file conflict).
        - If dev already holds the exact same test symbols AND has parallel-compat adjustments (e.g. regex alternation
          `(?:old|new)` or longer adapted assertions), preserve dev's already-adapted copy instead of overwriting it!
        """
        if not _is_test_file_path(path) or path in main_files or not dev_txt or not br_txt:
            return None
        sym_pat = re.compile(r"(?:^|\n)\s*(?:class\s+([A-Za-z_]\w*)|def\s+(test_[A-Za-z0-9_]+)|(?:test|it|describe)\s*\(\s*['\"]([^'\"]+))")
        dev_syms = {m.group(1) or m.group(2) or m.group(3) for m in sym_pat.finditer(dev_txt)}
        br_syms = {m.group(1) or m.group(2) or m.group(3) for m in sym_pat.finditer(br_txt)}
        if not dev_syms or not br_syms:
            return None
        overlap_ratio = len(dev_syms & br_syms) / max(1, min(len(dev_syms), len(br_syms)))
        if overlap_ratio < 0.5:
            return None
        new_in_br = br_syms - dev_syms
        if new_in_br:
            return "branch"
        if dev_syms >= br_syms and len(dev_txt) > len(br_txt):
            # Branch did not add new test cases while dev is longer (typically prior Stage-2 compat adaptation).
            return "dev"
        return None

    # Fast-path: run deterministic `git merge-file` on each overlapping file first (~5ms per file)
    auto_merged_files: list[str] = []
    still_conflicting: list[str] = []
    semantic_warnings: dict[str, list[str]] = {}
    if overlapping and shutil.which("git"):
        with tempfile.TemporaryDirectory(prefix="fde-3way-") as tmp3:
            troot = Path(tmp3)
            for idx, p in enumerate(overlapping):
                dev_txt = dev_files.get(p, "")
                br_txt = branch_files.get(p, "")
                test_pick = _pick_same_origin_added_test(p, dev_txt, br_txt)
                if test_pick == "dev" and not _detect_semantic_merge_duplications(p, dev_txt):
                    working_files[p] = dev_txt
                    auto_merged_files.append(p)
                    continue
                if test_pick == "branch" and not _detect_semantic_merge_duplications(p, br_txt):
                    working_files[p] = br_txt
                    auto_merged_files.append(p)
                    continue
                f_dev = troot / f"dev_{idx}"
                f_base = troot / f"base_{idx}"
                f_inc = troot / f"inc_{idx}"
                f_dev.write_text(dev_txt, encoding="utf-8")
                f_base.write_text(main_files.get(p, ""), encoding="utf-8")
                f_inc.write_text(br_txt, encoding="utf-8")
                proc = subprocess.run(
                    ["git", "merge-file", "-p", str(f_dev), str(f_base), str(f_inc)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
                if proc.returncode == 0 and not any(mk in proc.stdout for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                    sem_issues = _detect_semantic_merge_duplications(p, proc.stdout)
                    if sem_issues:
                        semantic_warnings[p] = sem_issues
                        still_conflicting.append(p)
                    else:
                        working_files[p] = proc.stdout
                        auto_merged_files.append(p)
                else:
                    still_conflicting.append(p)
    else:
        still_conflicting = list(overlapping)

    def _check_semantic_integrity(files_map: dict[str, str], target_paths: list[str]) -> list[str]:
        all_issues: list[str] = []
        for fp in target_paths:
            if fp in files_map:
                all_issues.extend(_detect_semantic_merge_duplications(fp, files_map[fp]))
        return all_issues

    if not still_conflicting:
        if auto_merged_files:
            merge_summary = f"Git 三方算法零冲突自动融合：{', '.join(auto_merged_files)}"
        ok, test_out = _run_isolated_tests(working_files, test_command)
        if ok:
            merged_dev_files = working_files
            passed = True
        else:
            last_test_err = test_out
    else:
        import difflib as _difflib
        sys_prompt_merge = (
            "你是资深 Git 三方合并专家。现在需要将一个干净功能分支的新改动【正向融合到共享联调分支 dev】。\n"
            "严格要求：\n"
            "1. 你会收到每个冲突文件的当前 dev 代码（`dev_current`，已包含其他并行联调需求）以及本次新需求相对 main 的精准变更 diff（`incoming_diff`）。\n"
            "2. **必须完整保留 `dev_current` 中已有的全部并行需求功能 AND 合入 `incoming_diff` 中的全部新需求改动**，严禁丢弃任何一方的功能、字段、按钮或样式。\n"
            "3. **严禁出现重复对象键或重复定义（语义合并红线）**：例如 Vue/JS 中绝不能在同一对象内同时存在两个 `computed:`、`methods:`、`watch:`、`data()` 或 `mounted()` 块（JS 后者会静默覆盖前者导致整个功能失效！），必须把两端的新属性/方法合并进同一个块中；Python 中绝不能出现重复同名函数或类方法。\n"
            "4. **优先使用局部精准替换 `patches`（极速省 Token）**：每条补丁的 `old` 必须是 `dev_current` 中**逐字完全一致、唯一出现**的原始片段，`new` 是融合后的片段；同一文件可写多条顺序补丁。仅当文件极短或改动过于分散时才用 `merged_files` 兜底。\n"
            "5. 不能遗留任何 `<<<<<<<` / `=======` / `>>>>>>>` 冲突标记；严格返回合法 JSON：\n"
            '{"summary": "一句话说明如何融合两端改动", "patches": [{"path": "index.html", "old": "dev原文唯一片段", "new": "融合后片段"}], "merged_files": []}'
        )
        conflict_payload = []
        max_diff_chars = 32000
        for p in still_conflicting:
            base_lines = main_files.get(p, "").splitlines(keepends=True)
            inc_lines = branch_files.get(p, "").splitlines(keepends=True)
            udiff = "".join(_difflib.unified_diff(base_lines, inc_lines, fromfile=f"main/{p}", tofile=f"feature/{p}", n=3))
            raw_incoming = udiff if udiff else branch_files.get(p, "")
            if len(raw_incoming) > max_diff_chars:
                err_msg = (
                    f"冲突文件 {p} 的改动 Diff 体积达 {len(raw_incoming)} 字符（超过安全融合上限 {max_diff_chars}），"
                    "为防止截断丢失代码已中止自动融合，请拆分提交或由负责人手动处理"
                )
                _persist_dev_merge_error(err_msg)
                raise RuntimeError(err_msg)
            item_payload: dict[str, Any] = {
                "path": p,
                "dev_current": dev_files.get(p, ""),
                "incoming_diff": raw_incoming,
            }
            if p in semantic_warnings:
                item_payload["semantic_merge_warnings"] = semantic_warnings[p]
            conflict_payload.append(item_payload)
        usr_obj: dict[str, Any] = {
            "requirement_code": row["req_code"],
            "requirement_title": row["req_title"],
            "auto_merged_files": auto_merged_files,
            "non_overlapping_applied": non_overlapping,
            "conflicting_files": conflict_payload,
        }
        try:
            res = _call_llm_json(
                sys_prompt_merge,
                json.dumps(usr_obj, ensure_ascii=False),
                timeout=180.0,
                stream=True,
                reasoning_effort="low",
                model_tier="primary",
                stage="dev_merge",
                usage_ctx={
                    "requirement_id": str(row.get("requirement_id") or ""),
                    "requirement_code": str(row.get("req_code") or ""),
                    "subtask_id": str(subtask_id),
                    "project_id": int(row["project_id"]),
                },
            )
        except TimeoutError:
            err_msg = "AI 在 dev 侧三方融合超时（模型响应过慢），已中止写入 dev，源分支保持干净未动，请稍后重试"
            _persist_dev_merge_error(err_msg)
            raise RuntimeError(err_msg) from None
        except urllib.error.HTTPError as exc:
            hint = "（账户余额或配额不足，请检查大模型中转站余额）" if exc.code == 402 else (
                "（请求触发限流，请稍后重试）" if exc.code == 429 else ""
            )
            err_msg = f"AI 在 dev 侧三方融合调用模型失败：HTTP {exc.code}{hint}，已中止写入 dev，源分支保持干净未动"
            _persist_dev_merge_error(err_msg)
            raise RuntimeError(err_msg) from None

        cand_files = dict(working_files)
        applied_paths: list[str] = []
        # Apply lightweight Search/Replace patches first
        from .resident_policy import _apply_one_search_replace as _apply_sr
        for patch in (res.get("patches") or []):
            if not isinstance(patch, dict):
                continue
            fp = str(patch.get("path") or "").strip()
            old_s = patch.get("old") if patch.get("old") is not None else patch.get("target")
            new_s = patch.get("new") if patch.get("new") is not None else patch.get("replacement")
            if fp in still_conflicting and isinstance(old_s, str) and old_s and isinstance(new_s, str):
                if any(mk in new_s for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                    err_msg = f"AI 融合补丁中残留冲突标记：{fp}"
                    _persist_dev_merge_error(err_msg)
                    raise RuntimeError(err_msg)
                try:
                    cand_files[fp] = _apply_sr(cand_files.get(fp, ""), old_s, new_s, fp)
                    if fp not in applied_paths:
                        applied_paths.append(fp)
                except EditMatchError as exc:
                    last_test_err = f"三方融合局部补丁匹配失败 ({fp}): {exc}"
        # Also support full-file fallback if returned
        for item in (res.get("merged_files") or []):
            if not isinstance(item, dict):
                continue
            fp = str(item.get("path") or "").strip()
            content = item.get("content")
            if fp in still_conflicting and isinstance(content, str):
                if any(mk in content for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                    err_msg = f"AI 融合结果中残留冲突标记：{fp}"
                    _persist_dev_merge_error(err_msg)
                    raise RuntimeError(err_msg)
                cand_files[fp] = content
                if fp not in applied_paths:
                    applied_paths.append(fp)

        if set(applied_paths) == set(still_conflicting):
            working_files = cand_files
            auto_note = f"（Git 已自动无冲突融合 {', '.join(auto_merged_files)}）" if auto_merged_files else ""
            merge_summary = str(res.get("summary") or f"AI 完成 {', '.join(still_conflicting)} 三方无污染融合") + auto_note
            sem_post = _check_semantic_integrity(working_files, overlapping)
            if sem_post:
                last_test_err = "语义合并检查未通过（存在重复代码块/键或语法错误，必须合并去重）：\n" + "\n".join(sem_post)
            else:
                ok, test_out = _run_isolated_tests(working_files, test_command)
                if ok:
                    merged_dev_files = working_files
                    passed = True
                else:
                    last_test_err = test_out
        else:
            missing = sorted(set(still_conflicting) - set(applied_paths))
            last_test_err = (last_test_err + "\n" if last_test_err else "") + f"首轮融合缺少冲突文件的输出：{', '.join(missing)}"

    # Stage 2: If tests failed due to parallel-requirement assumptions (e.g. HTML/signature changes on dev),
    # use lightweight Search/Replace patches + line-window excerpts + reasoning_effort="none" for sub-15s repair!
    def _compact_test_error(raw_err: str, max_len: int = 3500) -> str:
        """Preserve EVERY failing test's header, traceback line numbers, and assertion summary without letting one long string truncate other failures."""
        if "======================================================================" not in raw_err:
            return raw_err[-max_len:]
        blocks = raw_err.split("======================================================================")
        out_blocks: list[str] = []
        for blk in blocks[1:]:
            compact_lines: list[str] = []
            for ln in blk.strip().splitlines():
                compact_lines.append(ln[:320] + (" ...[truncated]" if len(ln) > 320 else ""))
            out_blocks.append("\n".join(compact_lines[:24]))
        joined = "\n======\n".join(out_blocks)
        return joined[:max_len]

    if not passed:
        from .resident_policy import _apply_one_search_replace as _apply_sr_fix
        pre_stage2_files = dict(working_files)
        repair_attempt_history: list[dict[str, Any]] = []
        for _fix_round in range(3):
            compact_err = _compact_test_error(last_test_err)
            failing_tests = _extract_failing_test_files(last_test_err, working_files)
            editable_paths = sorted(set(overlapping) | set(failing_tests))
            if not editable_paths:
                break

            def _slice_test_excerpt(fp: str, content: str) -> str:
                ls = content.splitlines()
                if len(ls) <= 140 or not _is_test_file_path(fp):
                    return content
                base = fp.replace("\\", "/").rsplit("/", 1)[-1]
                lns = [int(x) for x in re.findall(re.escape(base) + r'["\']?,\s*line\s+(\d+)', last_test_err)]
                ranges: list[tuple[int, int]] = [(1, min(70, len(ls)))]
                for ln in sorted(set(lns)):
                    s, e = max(1, ln - 22), min(len(ls), ln + 22)
                    if s <= ranges[-1][1] + 5:
                        ranges[-1] = (ranges[-1][0], max(ranges[-1][1], e))
                    else:
                        ranges.append((s, e))
                return "\n".join(f"# --- lines {s}..{e} ---\n" + "\n".join(ls[s - 1 : e]) for s, e in ranges)

            context_candidates = sorted(
                p for p in (dev_changed | branch_changed)
                if p not in set(editable_paths) and not p.lower().endswith(".md") and not _is_test_file_path(p)
            )
            dev_context_files = {
                p: working_files[p]
                for p in context_candidates
                if p in working_files and len(working_files[p]) <= 8000
            }
            sys_prompt_fix = (
                "你是资深全栈集成工程师。刚才已经把两个并行需求正向融合到了共享联调分支 `dev`，但隔离沙盒单元测试未通过。\n"
                "现在请你结合报错信息，**仅在 `dev` 侧**用精准局部替换（Search/Replace 补丁）一次性修复**全部报错项**（源分支 `fde/req-*` 不会被修改）：\n"
                "严格要求：\n"
                "1. 你只能修改 `editable_files` 列表中的文件（冲突代码文件 + 报错的测试文件），严禁修改列表外的任何文件。\n"
                "2. **必须同时保留 `dev` 上已有并行需求与本需求的全部功能、字段与校验**，严禁丢弃任何一方功能。\n"
                "3. **严禁来回翻转业务代码（禁止乒乓循环）**：\n"
                "   - 若报错是因为 `dev` 上的并行需求已经把某段模板/实现重构为等价的新写法（例如将内联模板 `共 {{ table.row_count }} 行 · {{ table.column_count }} 列` 重构为计算属性 `{{ tableStatsText }}`），而基于旧 `main` 编写的源码正则测试仍在死匹配旧写法：\n"
                "   - **必须保留 `dev` 上已重构的新写法**（绝不可回退 `index.html`/`app.js` 导致另一并行需求的测试挂掉！），而是仅在 `dev` 侧将报错的旧正则测试改为**同时兼容新旧两种等价写法**（例如使用正则分支 `(?:旧模板写法|新计算属性写法)` 并可附带验证新计算属性实现正确）；\n"
                "   - 若 `previous_repair_attempts` 显示上一轮改动业务代码导致其他原本通过的测试报错，绝对禁止重复反向回退，必须改为让测试兼容双方等价实现；若已经连续失败，**严禁继续沿用上一轮假设打小补丁**，必须重新核对合并后代码的真实结构（如重复定义、初始化顺序、共享状态覆盖）从根源修干净。\n"
                "4. 若报错来自测试文件因并行需求（例如新增表单输入项、函数签名新增可选参数）导致的旧假设冲突：\n"
                "   - 允许在 `dev` 侧调整该测试的定位方式或兼容断言（如按 `name=\"name\"` 精准定位 `<input>` 而非取最后一个 `<input>`、兼容多参数签名）；\n"
                "   - **严禁删除测试用例、严禁新增 skip/skipTest、严禁减少断言总数或放宽核心业务校验**（系统会运行 AST 硬门禁自动拦截）。\n"
                "5. **必须使用局部精确替换格式 `patches`**（不要重写整个大文件！），每条补丁的 `old` 必须是目标文件中**逐字完全一致、唯一出现**的原始片段，`new` 是替换后的片段。\n"
                "6. 严格返回合法 JSON（注意：代码中的双引号必须转义为 `\\\"`，换行符写为 `\\n`，禁止输出未转义引号或额外解释文字）：\n"
                '{"summary": "一句话说明修复内容", "patches": [{"path": "tests/xxx.py", "old": "原文片段", "new": "替换片段"}]}'
            )
            fix_usr_obj: dict[str, Any] = {
                "requirement_code": row["req_code"],
                "requirement_title": row["req_title"],
                "overlapping_files": overlapping,
                "failing_test_files": failing_tests,
                "editable_files": [
                    {"path": p, "current_dev_candidate": _slice_test_excerpt(p, working_files.get(p, ""))}
                    for p in editable_paths
                ],
                "readonly_dev_context_files": dev_context_files,
                "previous_repair_attempts": repair_attempt_history,
                "sandbox_test_error": compact_err,
            }
            # Adaptive "fast first, deep fallback": Round 1 disables long thinking for 10-20s quick fix;
            # Rounds 2-3 re-enable full reasoning with 180s headroom so complex multi-feature conflicts never lose accuracy.
            round_effort = "none" if _fix_round == 0 else "low"
            round_timeout = 120.0 if _fix_round == 0 else 180.0
            try:
                res2 = _call_llm_json(
                    sys_prompt_fix,
                    json.dumps(fix_usr_obj, ensure_ascii=False),
                    timeout=round_timeout,
                    stream=True,
                    reasoning_effort=round_effort,
                    model_tier="primary",
                    stage="dev_merge_fix",
                    usage_ctx={
                        "requirement_id": str(row.get("requirement_id") or ""),
                        "requirement_code": str(row.get("req_code") or ""),
                        "subtask_id": str(subtask_id),
                        "project_id": int(row["project_id"]),
                    },
                )
            except TimeoutError:
                err_msg = "AI 在 dev 侧测试兼容修复阶段超时（模型响应过慢），已中止写入 dev，源分支保持干净未动，请稍后重试"
                _persist_dev_merge_error(err_msg)
                raise RuntimeError(err_msg) from None
            except urllib.error.HTTPError as exc:
                hint = "（账户余额或配额不足，请检查大模型中转站余额）" if exc.code == 402 else (
                    "（请求触发限流，请稍后重试）" if exc.code == 429 else ""
                )
                err_msg = f"AI 在 dev 侧测试兼容修复阶段调用模型失败：HTTP {exc.code}{hint}，已中止写入 dev，源分支保持干净未动"
                _persist_dev_merge_error(err_msg)
                raise RuntimeError(err_msg) from None
            except (ValueError, json.JSONDecodeError) as exc:
                last_test_err = f"{last_test_err}\n[AI 补丁 JSON 解析失败，重试]: {exc}"
                continue

            cand2 = dict(working_files)
            allowed_set = set(editable_paths)
            changed_in_fix: list[str] = []
            patch_errs: list[str] = []
            # Support lightweight fuzzy-tolerant Search/Replace patches first
            for patch in (res2.get("patches") or []):
                if not isinstance(patch, dict):
                    continue
                fp = str(patch.get("path") or "").strip()
                old_s = patch.get("old") if patch.get("old") is not None else patch.get("target")
                new_s = patch.get("new") if patch.get("new") is not None else patch.get("replacement")
                if fp in allowed_set and isinstance(old_s, str) and old_s and isinstance(new_s, str):
                    if any(mk in new_s for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                        err_msg = f"AI 修复补丁中残留冲突标记：{fp}"
                        _persist_dev_merge_error(err_msg)
                        raise RuntimeError(err_msg)
                    try:
                        cand2[fp] = _apply_sr_fix(cand2.get(fp, ""), old_s, new_s, fp)
                        if fp not in changed_in_fix:
                            changed_in_fix.append(fp)
                    except EditMatchError as exc:
                        patch_errs.append(f"{fp}: {exc}")
            # Also accept full-file fallback if returned
            for item in (res2.get("merged_files") or []):
                if not isinstance(item, dict):
                    continue
                fp = str(item.get("path") or "").strip()
                content = item.get("content")
                if fp in allowed_set and isinstance(content, str):
                    if any(mk in content for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                        err_msg = f"AI 修复结果中残留冲突标记：{fp}"
                        _persist_dev_merge_error(err_msg)
                        raise RuntimeError(err_msg)
                    cand2[fp] = content
                    if fp not in changed_in_fix:
                        changed_in_fix.append(fp)
            if not changed_in_fix:
                if patch_errs:
                    last_test_err = f"{last_test_err}\n[上一轮局部补丁未命中，请核对原文后重试]: {'; '.join(patch_errs[:3])}"
                    continue
                break
            sem_post2 = _check_semantic_integrity(cand2, sorted(set(overlapping) | set(changed_in_fix)))
            test_guard_errs: list[str] = []
            for fp in changed_in_fix:
                if _is_test_file_path(fp) and fp in pre_stage2_files:
                    test_guard_errs.extend(_check_test_regression_guard(fp, pre_stage2_files[fp], cand2.get(fp, "")))
            if sem_post2 or test_guard_errs:
                guard_msg = "\n".join(sem_post2 + test_guard_errs)
                repair_attempt_history.append({
                    "round": _fix_round + 1,
                    "summary": str(res2.get("summary") or ""),
                    "changed_files": changed_in_fix,
                    "rejected_by_guard": guard_msg[:600],
                })
                last_test_err = "修复补丁被安全门禁拦截（未写入候选版本，请按要求修正）：\n" + guard_msg
                continue
            working_files = cand2
            for fp in changed_in_fix:
                if fp in failing_tests and fp not in adapted_test_files:
                    adapted_test_files.append(fp)
                elif not _is_test_file_path(fp) and fp not in dev_compat_business_files:
                    dev_compat_business_files.append(fp)
            ok2, test_out2 = _run_isolated_tests(working_files, test_command)
            if ok2:
                merged_dev_files = working_files
                fix_sum = str(res2.get("summary") or "").strip()
                if fix_sum:
                    merge_summary = f"{merge_summary}；{fix_sum}" if merge_summary else fix_sum
                passed = True
                break
            repair_attempt_history.append({
                "round": _fix_round + 1,
                "summary": str(res2.get("summary") or ""),
                "changed_files": changed_in_fix,
                "failed_tests_after": _extract_failing_test_files(test_out2, working_files),
                "error_excerpt": _compact_test_error(test_out2, max_len=900),
            })
            last_test_err = test_out2

    if not passed:
        err_msg = f"AI 在 dev 侧三方融合后沙盒单测未通过，已中止写入 dev（源分支 {branch_name} 保持干净未动）：{_compact_test_error(last_test_err, max_len=1400)}"
        _persist_dev_merge_error(err_msg)
        raise RuntimeError(err_msg)

    # Compute exact GitLab commit actions relative to current `dev`
    actions: list[dict[str, Any]] = []
    for p in sorted(set(dev_files) | set(merged_dev_files)):
        old_v = dev_files.get(p)
        new_v = merged_dev_files.get(p)
        if old_v == new_v:
            continue
        if new_v is None:
            actions.append({"action": "delete", "file_path": p})
        elif old_v is None:
            actions.append({"action": "create", "file_path": p, "content": new_v})
        else:
            actions.append({"action": "update", "file_path": p, "content": new_v})

    new_dev_sha = ""
    if actions:
        commit_msg = (
            f"merge(dev): clean 3-way integration of {row['req_code']} ({branch_name})\n\n"
            f"Approved-By: @{gl_user['username']}\n"
            f"Summary: {merge_summary}\n"
            f"Note: Source branch {branch_name} kept 100% clean from main."
        )
        c_payload = {
            "branch": "dev",
            "commit_message": commit_msg,
            "author_name": str(gl_user.get("name") or gl_user.get("username") or "fde-owner"),
            "author_email": str(gl_user.get("email") or f"{gl_user.get('username') or 'fde'}@fde.local"),
            "actions": actions,
        }
        if gl_token:
            c_st, c_resp = _gitlab_api(
                "POST", f"/api/v4/projects/{gpid}/repository/commits",
                token=gl_token, use_bearer=True, payload=c_payload,
            )
            if c_st not in (200, 201) and pub_token:
                c_st, c_resp = _gitlab_api(
                    "POST", f"/api/v4/projects/{gpid}/repository/commits",
                    token=pub_token, use_bearer=False, payload=c_payload,
                )
        else:
            c_st, c_resp = _gitlab_api(
                "POST", f"/api/v4/projects/{gpid}/repository/commits",
                token=pub_token or None, use_bearer=False, payload=c_payload,
            )
        if c_st not in (200, 201) or not isinstance(c_resp, dict):
            msg = c_resp.get("message") if isinstance(c_resp, dict) else str(c_resp)
            err_msg = f"向 dev 分支提交融合结果失败 (HTTP {c_st})：{msg}"
            _persist_dev_merge_error(err_msg)
            raise RuntimeError(err_msg)
        new_dev_sha = str(c_resp.get("id") or "")

    # Close the conflicting dev MR with a transparent audit comment (source branch stays untouched!)
    mr_iid = row.get("dev_mr_iid")
    if mr_iid:
        note = (
            f"🤖 **[FDE AI 在 dev 侧完成无污染三方融合]**\n\n"
            f"- 审批人：`@{gl_user['username']}`\n"
            f"- 冲突文件：{', '.join(overlapping) if overlapping else '无'}\n"
            + (f"- dev 侧测试兼容适配：{', '.join(adapted_test_files)}（仅限 dev 联调分支）\n" if adapted_test_files else "")
            + f"- 融合摘要：{merge_summary}\n"
            f"- dev 融合提交：`{new_dev_sha[:10] or 'no-op'}`（已通过隔离沙盒全量单测）\n"
            f"- ✅ 源分支 `{branch_name}` 保持 100% 干净未动，绝不向 `main` 夹带其他未上线需求。"
        )
        if comment.strip():
            note += f"\n- 审批备注：{comment.strip()}"
        _gitlab_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/notes", token=api_tok or None, use_bearer=api_bearer, payload={"body": note})
        _gitlab_api("PUT", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=api_tok or None, use_bearer=api_bearer, payload={"state_event": "close"})

    req_id = str(row["requirement_id"])
    approval_obj = {
        "actor_id": int(gl_user["id"]),
        "actor_name": str(gl_user["username"]),
        "comment": comment.strip() or merge_summary,
        "merge_mode": "ai_clean_dev_3way",
        "dev_merge_sha": new_dev_sha,
        "conflicting_files": overlapping,
        "adapted_test_files": adapted_test_files,
        "dev_compat_business_files": dev_compat_business_files,
        "approved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    all_ready = False
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_subtasks SET status = 'merged_to_dev', owner_approval = %s, last_failure_kind = '', last_error = '', updated_at = now() WHERE id = %s",
            (Jsonb(approval_obj), subtask_id),
        )
        subs = conn.execute("SELECT status FROM requirement_subtasks WHERE requirement_id = %s", (req_id,)).fetchall()
        if subs and all(s["status"] in ("merged_to_dev", "main_mr_open", "merged_to_main") for s in subs):
            conn.execute("UPDATE requirements SET status = 'ready_for_test_deploy', updated_at = now() WHERE id = %s", (req_id,))
            all_ready = True
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(%s,%s,%s,'v2.subtask.dev_clean_merge','ok',%s)",
            (
                int(gl_user["id"]),
                str(gl_user["username"]),
                int(row["project_id"]),
                Jsonb({"subtask_id": subtask_id, "dev_mr_iid": mr_iid, "dev_merge_sha": new_dev_sha, "conflicting_files": overlapping}),
            ),
        )

    _record_step_timing(
        req_id,
        step_key="dev_clean_merge",
        label="AI dev 侧无污染三方融合",
        duration_ms=int((time.monotonic() - _dm_t0) * 1000),
        project_id=int(row["project_id"]),
        repo_label=str(row["project_label"]),
        detail=f"冲突文件 {len(overlapping)} 个 · dev 提交 {new_dev_sha[:8] or 'no-op'}",
        started_at=_dm_started,
    )

    if all_ready:
        _feishu_notify(
            row.get("source_chat_id") or "",
            f"🎯 [FDE {row['req_code']}] 全部关联仓库均已初审通过并完成 `dev` 无污染融合（源分支保持干净）！\n"
            f"- 需求：{row['req_title']}\n"
            f"请测试人员 / 代码负责人前往 FDE 需求协同看板点击「🚀 部署测试环境」并开展整平台人工测试。",
            mentions=_qa_mentions(row.get("app_group_id")),
        )
    return {"id": req_id, "dev_merge_sha": new_dev_sha, "summary": merge_summary}


def reset_project_dev_to_main(project_id: int, *, actor_name: str, reason: str = "") -> dict[str, Any]:
    """Admin maintenance tool: cleanly reset a repository's `dev` branch back to `default_branch` (`main`)."""
    with _db("console") as conn:
        proj = conn.execute(
            """
            SELECT p.id, p.gitlab_project_id, p.path, p.label, rev.config AS current_config
            FROM projects p
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE p.id = %s
            """,
            (int(project_id),),
        ).fetchone()
    if not proj:
        raise ValueError("项目不存在")
    gpid = int(proj["gitlab_project_id"])
    cfg = proj.get("current_config") or {}
    default_branch = str(cfg.get("default_branch") or "main")
    pub_token = str((_load_broker_tokens().get(gpid) or {}).get("publication_token") or "")
    if not pub_token:
        raise RuntimeError(f"项目 {proj['label']} 未配置 publication_token，无法重置 dev 分支")

    enc_main = urllib.parse.quote(default_branch, safe="")
    st_m, m_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_main}", token=pub_token)
    if st_m != 200 or not isinstance(m_data, dict):
        raise RuntimeError(f"读取默认分支 {default_branch} 失败 (HTTP {st_m})")
    main_sha = str((m_data.get("commit") or {}).get("id") or "")
    if not main_sha:
        raise RuntimeError(f"无法获取默认分支 {default_branch} 最新提交 SHA")

    mode = "recreated"
    new_sha = main_sha
    # Try fast hard reset via delete + recreate `dev` at main_sha
    st_del, _ = _gitlab_api("DELETE", f"/api/v4/projects/{gpid}/repository/branches/dev", token=pub_token)
    if st_del in (200, 204, 404):
        st_cr, cr_resp = _gitlab_api(
            "POST", f"/api/v4/projects/{gpid}/repository/branches",
            token=pub_token, payload={"branch": "dev", "ref": main_sha},
        )
        if st_cr not in (200, 201):
            raise RuntimeError(f"重建 dev 分支失败 (HTTP {st_cr})：{cr_resp}")
    else:
        # Protected dev branch fallback: commit exact tree diff aligning dev back to main
        mode = "aligned_commit"
        main_files = _gitlab_repo_files(gpid, default_branch, token=pub_token)
        dev_files = _gitlab_repo_files(gpid, "dev", token=pub_token)
        actions: list[dict[str, Any]] = []
        for p in sorted(set(dev_files) | set(main_files)):
            if dev_files.get(p) == main_files.get(p):
                continue
            if p not in main_files:
                actions.append({"action": "delete", "file_path": p})
            elif p not in dev_files:
                actions.append({"action": "create", "file_path": p, "content": main_files[p]})
            else:
                actions.append({"action": "update", "file_path": p, "content": main_files[p]})
        if actions:
            st_c, c_resp = _gitlab_api(
                "POST", f"/api/v4/projects/{gpid}/repository/commits",
                token=pub_token,
                payload={
                    "branch": "dev",
                    "commit_message": f"chore(dev): reset dev to match {default_branch} ({main_sha[:8]})",
                    "actions": actions,
                },
            )
            if st_c not in (200, 201) or not isinstance(c_resp, dict):
                raise RuntimeError(f"对齐 dev 分支失败 (HTTP {st_c})：{c_resp}")
            new_sha = str(c_resp.get("id") or main_sha)

    with _db("control") as conn:
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'console.project.reset_dev','ok',%s)",
            (actor_name, int(project_id), Jsonb({"default_branch": default_branch, "main_sha": main_sha, "dev_sha": new_sha, "mode": mode, "reason": reason.strip()})),
        )
    return {"ok": True, "project_id": int(project_id), "project_label": proj["label"], "main_sha": main_sha, "dev_sha": new_sha, "mode": mode}


def _trigger_jenkins_job(job_name: str, params: dict[str, str]) -> dict[str, Any]:
    settings = _load_settings()
    base = str(settings.get("jenkins_url") or "").strip().rstrip("/")
    j_user = str(settings.get("jenkins_user") or "").strip()
    j_token = str(settings.get("jenkins_api_token") or "").strip()
    if not base or not job_name:
        return {"triggered": False, "mode": "unconfigured", "message": "未配置 Jenkins 测试环境 Job（已记为人工确认部署）"}
    headers = {"User-Agent": "fde-v2-engine/1.0"}
    if j_user and j_token:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{j_user}:{j_token}".encode("utf-8")).decode("ascii")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # Fetch CSRF crumb if enabled
    try:
        crumb_req = urllib.request.Request(base + "/crumbIssuer/api/json", headers=headers, method="GET")
        with opener.open(crumb_req, timeout=5) as cresp:
            cdata = json.loads(cresp.read().decode("utf-8"))
            if cdata.get("crumbRequestField") and cdata.get("crumb"):
                headers[cdata["crumbRequestField"]] = cdata["crumb"]
    except Exception:
        pass
    enc_job = urllib.parse.quote(job_name, safe="/")
    job_url = f"{base}/job/{enc_job}/"
    query = urllib.parse.urlencode(params)
    url = f"{base}/job/{enc_job}/buildWithParameters?{query}" if params else f"{base}/job/{enc_job}/build"
    try:
        req = urllib.request.Request(url, data=b"", headers=headers, method="POST")
        with opener.open(req, timeout=10) as resp:
            return {"triggered": True, "mode": "jenkins", "job": job_name, "job_url": job_url, "http_status": resp.status, "queue_url": resp.headers.get("Location", "")}
    except urllib.error.HTTPError as exc:
        if exc.code == 400 and params:
            # Fallback to non-parameterized build
            try:
                req2 = urllib.request.Request(f"{base}/job/{enc_job}/build", data=b"", headers=headers, method="POST")
                with opener.open(req2, timeout=10) as resp2:
                    return {"triggered": True, "mode": "jenkins", "job": job_name, "job_url": job_url, "http_status": resp2.status, "queue_url": resp2.headers.get("Location", "")}
            except Exception as exc2:
                return {"triggered": False, "mode": "jenkins_error", "job": job_name, "job_url": job_url, "message": str(exc2)}
        if exc.code == 404:
            hint = f"Jenkins 返回 HTTP 404（Job `{job_name}` 不存在，或当前系统设置中的 Jenkins 账号 `{j_user or '匿名'}` 无权查看/构建该 Job）"
        elif exc.code in (401, 403):
            hint = f"Jenkins 返回 HTTP {exc.code}（当前 Jenkins 账号 `{j_user or '匿名'}` 认证失败或缺少 Build 权限）"
        else:
            hint = f"Jenkins 返回 HTTP {exc.code}"
        return {"triggered": False, "mode": "jenkins_error", "job": job_name, "job_url": job_url, "http_status": exc.code, "message": hint}
    except Exception as exc:
        return {"triggered": False, "mode": "jenkins_error", "job": job_name, "job_url": job_url, "message": str(exc)}


_JENKINS_TERMINAL_RESULTS = {"SUCCESS", "FAILURE", "ABORTED", "UNSTABLE"}


def _rewrite_jenkins_origin(raw_url: str, base_url: str) -> str:
    """Normalize a Jenkins-returned queue/build URL to our configured jenkins_url origin."""
    raw = str(raw_url or "").strip()
    base = str(base_url or "").strip().rstrip("/")
    if not raw or not base:
        return raw
    try:
        p_raw = urllib.parse.urlparse(raw)
        p_base = urllib.parse.urlparse(base)
        if not p_raw.scheme:
            return base + ("/" + raw.lstrip("/"))
        return urllib.parse.urlunparse((p_base.scheme, p_base.netloc, p_raw.path, p_raw.params, p_raw.query, ""))
    except Exception:
        return raw


def _parse_iso_epoch_ms(iso_str: str) -> int:
    s = str(iso_str or "").strip()
    if not s:
        return 0
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _probe_jenkins_job_status(job_entry: dict[str, Any], *, deployed_at_iso: str = "") -> dict[str, Any]:
    """Query Jenkins Queue & Build API to resolve real build state (QUEUED/BUILDING/SUCCESS/FAILURE)."""
    out = dict(job_entry or {})
    if not out.get("triggered"):
        return out
    if str(out.get("build_status") or "").upper() in _JENKINS_TERMINAL_RESULTS:
        out["build_state"] = "done"
        return out

    settings = _load_settings()
    base = str(settings.get("jenkins_url") or "").strip().rstrip("/")
    j_user = str(settings.get("jenkins_user") or "").strip()
    j_token = str(settings.get("jenkins_api_token") or "").strip()
    if not base:
        return out

    headers = {"User-Agent": "fde-v2-engine/1.0", "Accept": "application/json"}
    if j_user and j_token:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{j_user}:{j_token}".encode("utf-8")).decode("ascii")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get_json(url: str) -> tuple[int, dict[str, Any] | None]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=4) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except Exception:
            return 0, None

    build_url = str(out.get("build_url") or "").strip()
    queue_url = str(out.get("queue_url") or "").strip()
    job_url = str(out.get("job_url") or "").strip()
    if not job_url and out.get("job"):
        enc_job = urllib.parse.quote(str(out["job"]), safe="/")
        job_url = f"{base}/job/{enc_job}/"

    # Step 1: Resolve queue item -> concrete build URL
    if not build_url and queue_url:
        q_api = _rewrite_jenkins_origin(queue_url, base).rstrip("/") + "/api/json"
        code, qdata = _get_json(q_api)
        if code == 200 and isinstance(qdata, dict):
            out.pop("probe_error", None)
            if qdata.get("cancelled"):
                out["build_status"] = "ABORTED"
                out["build_state"] = "done"
                out["checked_at"] = _iso_now()
                return out
            executable = qdata.get("executable") if isinstance(qdata.get("executable"), dict) else None
            if executable and executable.get("url"):
                build_url = _rewrite_jenkins_origin(str(executable["url"]), base)
                out["build_url"] = build_url
                if executable.get("number") is not None:
                    out["build_number"] = int(executable["number"])
            else:
                out["build_status"] = "QUEUED"
                out["build_state"] = "queued"
                why = str(qdata.get("why") or "").strip()
                if why:
                    out["queue_why"] = why[:200]
                out["checked_at"] = _iso_now()
                return out
        elif code == 0:
            out["probe_error"] = "Jenkins 暂时无法连接"
            out["checked_at"] = _iso_now()
            return out

    # Step 2: Fallback to lastBuild when queue item was evicted (404) or missing
    if not build_url and job_url:
        lb_api = _rewrite_jenkins_origin(job_url, base).rstrip("/") + "/lastBuild/api/json?tree=number,building,result,duration,estimatedDuration,timestamp,url"
        code, bdata = _get_json(lb_api)
        if code == 200 and isinstance(bdata, dict):
            dep_ms = _parse_iso_epoch_ms(deployed_at_iso)
            ts_ms = int(bdata.get("timestamp") or 0)
            # Only bind lastBuild if it started around or after our deploy trigger
            if not dep_ms or (ts_ms and ts_ms >= dep_ms - 60_000):
                out.pop("probe_error", None)
                out["is_last_build_fallback"] = True
                if bdata.get("url"):
                    out["build_url"] = _rewrite_jenkins_origin(str(bdata["url"]), base)
                if bdata.get("number") is not None:
                    out["build_number"] = int(bdata["number"])
                if bdata.get("building"):
                    out["build_status"] = "BUILDING"
                    out["build_state"] = "running"
                elif bdata.get("result"):
                    out["build_status"] = str(bdata["result"]).upper()
                    out["build_state"] = "done"
                if bdata.get("duration"):
                    out["duration_ms"] = int(bdata["duration"])
                out["checked_at"] = _iso_now()
                return out

    # Step 3: Query concrete build URL for live building/result state
    if build_url:
        b_api = _rewrite_jenkins_origin(build_url, base).rstrip("/") + "/api/json?tree=number,building,result,duration,estimatedDuration,timestamp,url"
        code, bdata = _get_json(b_api)
        if code == 200 and isinstance(bdata, dict):
            out.pop("probe_error", None)
            if bdata.get("number") is not None:
                out["build_number"] = int(bdata["number"])
            if bdata.get("url"):
                out["build_url"] = _rewrite_jenkins_origin(str(bdata["url"]), base)
            if bdata.get("building"):
                out["build_status"] = "BUILDING"
                out["build_state"] = "running"
                if bdata.get("estimatedDuration"):
                    out["estimated_duration_ms"] = int(bdata["estimatedDuration"])
            elif bdata.get("result"):
                out["build_status"] = str(bdata["result"]).upper()
                out["build_state"] = "done"
                if bdata.get("duration") is not None:
                    out["duration_ms"] = int(bdata["duration"])
            out["checked_at"] = _iso_now()
        elif code == 0:
            out["probe_error"] = "Jenkins 构建状态查询超时"
            out["checked_at"] = _iso_now()
    return out


def _job_needs_status_poll(job_entry: dict[str, Any], deployed_at_iso: str = "") -> bool:
    if not isinstance(job_entry, dict) or not job_entry.get("triggered"):
        return False
    if str(job_entry.get("build_status") or "").upper() in _JENKINS_TERMINAL_RESULTS:
        return False
    dep_ms = _parse_iso_epoch_ms(deployed_at_iso)
    if dep_ms:
        age_ms = int(time.time() * 1000) - dep_ms
        # Stop auto-polling very old untracked builds (> 45 min)
        if age_ms > 45 * 60 * 1000:
            return False
    return True


def refresh_deploy_build_statuses(
    req_id: str,
    *,
    role: str = "admin",
    qa_app_group_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Probe and persist live Jenkins build states for test & prod deployments of a requirement."""
    with _db("console") as conn:
        req = conn.execute(
            "SELECT id, code, app_group_id, test_deploy_info FROM requirements WHERE id = %s",
            (req_id,),
        ).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if role in ("qa", "pm", "operator") and qa_app_group_ids:
            agid = req.get("app_group_id")
            if not agid or int(agid) not in {int(x) for x in qa_app_group_ids}:
                raise PermissionError("您的账号未归属该业务项目，无权查看该需求单")

    cur_test = dict(req.get("test_deploy_info") or {})
    orig_json = json.dumps(cur_test, ensure_ascii=False, sort_keys=True)
    changed = False

    test_jobs = cur_test.get("jobs")
    if isinstance(test_jobs, list) and test_jobs:
        dep_at = str(cur_test.get("deployed_at") or "")
        new_jobs = [_probe_jenkins_job_status(j, deployed_at_iso=dep_at) for j in test_jobs]
        cur_test["jobs"] = new_jobs

    prod_info = dict(cur_test.get("prod_deploy") or {}) if isinstance(cur_test.get("prod_deploy"), dict) else {}
    prod_jobs = prod_info.get("jobs")
    if isinstance(prod_jobs, list) and prod_jobs:
        p_dep_at = str(prod_info.get("deployed_at") or "")
        prod_info["jobs"] = [_probe_jenkins_job_status(j, deployed_at_iso=p_dep_at) for j in prod_jobs]
        cur_test["prod_deploy"] = prod_info

    new_json = json.dumps(cur_test, ensure_ascii=False, sort_keys=True)
    if new_json != orig_json:
        changed = True
        with _db("control") as conn:
            conn.execute(
                "UPDATE requirements SET test_deploy_info = %s WHERE id = %s",
                (Jsonb(cur_test), req_id),
            )

    has_running_test = any(
        _job_needs_status_poll(j, str(cur_test.get("deployed_at") or ""))
        for j in (cur_test.get("jobs") or [])
    )
    has_running_prod = any(
        _job_needs_status_poll(j, str(prod_info.get("deployed_at") or ""))
        for j in (prod_info.get("jobs") or [])
    )
    return {
        "id": str(req["id"]),
        "code": str(req["code"]),
        "test_deploy_info": cur_test,
        "prod_deploy_info": prod_info,
        "has_running_builds": bool(has_running_test or has_running_prod),
        "updated": changed,
        "checked_at": _iso_now(),
    }


def deploy_test_environment(req_id: str, *, actor_name: str, actor_role: str, jenkins_jobs_override: dict[str, str] | None = None, note: str = "") -> dict[str, Any]:
    with _db("console") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if req["status"] not in ("ready_for_test_deploy", "testing"):
            raise RuntimeError(f"当前需求状态为 {req['status']}，须所有子仓均已合入 dev 后才可部署测试环境")
        subs = conn.execute(
            """
            SELECT s.*, p.label AS project_label, p.path AS project_path, rev.config AS project_config
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC, s.project_id ASC
            """,
            (req_id,),
        ).fetchall()

    _dt_t0 = time.monotonic()
    _dt_started = _iso_now()
    results = []
    preview_urls: list[str] = []
    for sub in subs:
        cfg = sub.get("project_config") or {}
        job_name = (jenkins_jobs_override or {}).get(str(sub["project_id"])) or str(cfg.get("test_jenkins_job") or "").strip()
        p_url = str(cfg.get("test_preview_url") or "").strip()
        if p_url and p_url not in preview_urls:
            preview_urls.append(p_url)
        res = _trigger_jenkins_job(
            job_name,
            {"BRANCH": "dev", "REQ_CODE": str(req["code"]), "SUBTASK_SHA": str(sub.get("current_head_sha") or "")},
        )
        results.append({
            "project_id": int(sub["project_id"]),
            "project_label": sub["project_label"],
            "preview_url": p_url,
            **res,
        })
    _record_step_timing(
        req_id,
        step_key="deploy_test",
        label="触发测试环境 Jenkins 部署",
        duration_ms=int((time.monotonic() - _dt_t0) * 1000),
        status="failed" if any(r.get("mode") == "jenkins_error" for r in results) else "ok",
        project_id=int(subs[0]["project_id"]) if subs else 1,
        detail=f"触发 {sum(1 for r in results if r.get('triggered'))}/{len(results)} 个 Job",
        started_at=_dt_started,
    )

    active_cand = _sync_requirement_candidate(req_id)
    deploy_info = {
        "deployed_by": actor_name,
        "deployed_role": actor_role,
        "deployed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "note": note.strip(),
        "candidate_id": str(active_cand["id"]) if active_cand else "",
        "candidate_no": int(active_cand["candidate_no"]) if active_cand else None,
        "jobs": results,
    }
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirements SET status = 'testing', test_deploy_info = %s, updated_at = now() WHERE id = %s",
            (Jsonb(deploy_info), req_id),
        )
        if active_cand:
            conn.execute(
                "UPDATE requirement_candidates SET qa_status = 'deployed', updated_at = now() WHERE id = %s AND qa_status = 'pending'",
                (str(active_cand["id"]),),
            )
        # Mark defects under fixing as resolved so QA can verify them in test env
        conn.execute(
            "UPDATE requirement_defects SET status = 'resolved', updated_at = now() WHERE requirement_id = %s AND status = 'fixing'",
            (req_id,),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.deploy_test','ok',%s)",
            (actor_name, int(subs[0]["project_id"]) if subs else 1, Jsonb({"requirement_id": req_id, "jobs": results})),
        )

    ok_jobs = [r["job"] for r in results if r.get("triggered")]
    err_jobs = [f"{r['project_label']}({r.get('message') or '失败'})" for r in results if r.get("mode") == "jenkins_error"]
    deploy_note_lines = []
    if ok_jobs:
        deploy_note_lines.append(f"- 已触发 Jenkins Job：{', '.join(ok_jobs)}")
    if err_jobs:
        deploy_note_lines.append(f"- Jenkins 触发异常：{'；'.join(err_jobs)}")
    if preview_urls:
        deploy_note_lines.append(f"- 测试环境地址：{' / '.join(preview_urls)}")
    extra_block = ("\n" + "\n".join(deploy_note_lines)) if deploy_note_lines else ""
    _feishu_notify(
        req.get("source_chat_id") or "",
        f"🚀 [FDE {req['code']}] 测试环境已触发部署，进入「整平台人工测试」阶段！\n"
        f"- 操作人：{actor_name} ({actor_role}){extra_block}\n"
        f"- 若测出问题请在需求看板提交测试 Bug（AI 自动判责修复）；验收无误请点击「✅ 测试通过，申请合入 main」。",
        mentions=_qa_mentions(req.get("app_group_id")),
    )
    return {"id": req_id, "jobs": results}


def deploy_prod_environment(
    req_id: str,
    *,
    actor_name: str,
    actor_role: str,
    gl_token: str | None = None,
    gl_user: dict[str, Any] | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Trigger configured production Jenkins jobs (`prod_jenkins_job`) on `main` for merged subtasks."""
    with _db("console") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        subs = conn.execute(
            """
            SELECT s.*, p.gitlab_project_id, p.label AS project_label, p.path AS project_path, rev.config AS project_config
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC, s.project_id ASC
            """,
            (req_id,),
        ).fetchall()

    merged_subs = [s for s in subs if s["status"] == "merged_to_main"]
    if not subs or not merged_subs:
        raise RuntimeError("尚无已合入 main 的子仓，须完成终审合入 main 后才可发布正式环境")
    if len(merged_subs) < len(subs):
        pending_labels = "、".join(str(s["project_label"]) for s in subs if s["status"] != "merged_to_main")
        raise RuntimeError(
            f"尚有 {len(subs) - len(merged_subs)} 个协同仓未终审合入 main（当前 {len(merged_subs)}/{len(subs)}，待合入：{pending_labels}），须全部仓库合入 main 后才可发布正式环境"
        )

    if actor_role != "admin":
        if not gl_user or not gl_token:
            raise PermissionError("发布正式环境需要管理员或 GitLab Maintainer (40+) 身份认证")
        if not gl_user.get("is_admin"):
            has_maint = False
            for sub in merged_subs:
                lvl = _cached_member_level(int(sub["gitlab_project_id"]), gl_user, gl_token)
                if lvl >= 40:
                    has_maint = True
                    break
            if not has_maint:
                raise PermissionError(f"您的 GitLab 账号 ({gl_user.get('username')}) 缺少 Maintainer (40+) 权限，不可触发正式环境发布")

    _dp_t0 = time.monotonic()
    _dp_started = _iso_now()
    results = []
    preview_urls: list[str] = []
    for sub in merged_subs:
        cfg = sub.get("project_config") or {}
        default_branch = str(cfg.get("default_branch") or "main")
        job_name = str(cfg.get("prod_jenkins_job") or "").strip()
        p_url = str(cfg.get("prod_preview_url") or "").strip()
        if p_url and p_url not in preview_urls:
            preview_urls.append(p_url)
        res = _trigger_jenkins_job(
            job_name,
            {"BRANCH": default_branch, "REQ_CODE": str(req["code"]), "SUBTASK_SHA": str(sub.get("current_head_sha") or "")},
        )
        results.append({
            "project_id": int(sub["project_id"]),
            "project_label": sub["project_label"],
            "preview_url": p_url,
            **res,
        })
    _record_step_timing(
        req_id,
        step_key="deploy_prod",
        label="触发正式环境 Jenkins 发布",
        duration_ms=int((time.monotonic() - _dp_t0) * 1000),
        status="failed" if any(r.get("mode") == "jenkins_error" for r in results) else "ok",
        project_id=int(merged_subs[0]["project_id"]) if merged_subs else 1,
        detail=f"触发 {sum(1 for r in results if r.get('triggered'))}/{len(results)} 个正式 Job",
        started_at=_dp_started,
    )

    prod_deploy_info = {
        "deployed_by": actor_name,
        "deployed_role": actor_role,
        "deployed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "note": note.strip(),
        "jobs": results,
    }
    cur_test_info = dict(req.get("test_deploy_info") or {})
    cur_test_info["prod_deploy"] = prod_deploy_info
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirements SET test_deploy_info = %s, updated_at = now() WHERE id = %s",
            (Jsonb(cur_test_info), req_id),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.deploy_prod','ok',%s)",
            (actor_name, int(merged_subs[0]["project_id"]), Jsonb({"requirement_id": req_id, "jobs": results})),
        )

    ok_jobs = [r["job"] for r in results if r.get("triggered")]
    err_jobs = [f"{r['project_label']}({r.get('message') or '失败'})" for r in results if r.get("mode") == "jenkins_error"]
    lines = []
    if ok_jobs:
        lines.append(f"- 已触发正式环境 Jenkins Job：{', '.join(ok_jobs)}")
    if err_jobs:
        lines.append(f"- Jenkins 触发异常：{'；'.join(err_jobs)}")
    if preview_urls:
        lines.append(f"- 正式环境访问地址：{' / '.join(preview_urls)}")
    extra = ("\n" + "\n".join(lines)) if lines else ""
    _feishu_notify(
        req.get("source_chat_id") or "",
        f"🚀 [FDE {req['code']}] 正式环境（`main`）发布已触发！\n"
        f"- 需求：{req['title']}\n"
        f"- 发布操作人：{actor_name} ({actor_role}){extra}",
    )
    return {"id": req_id, "jobs": results, "preview_urls": preview_urls}


def _triage_bug_subtasks(req: dict[str, Any], subs: list[dict[str, Any]], bug_title: str, bug_desc: str, explicit_subtask_ids: list[str] | None) -> tuple[list[str], str]:
    valid = {str(s["id"]): s for s in subs}
    if explicit_subtask_ids:
        chosen = [sid for sid in explicit_subtask_ids if sid in valid]
        if chosen:
            return chosen, "测试/研发已手动指定修复目标仓库"
    if len(subs) == 1:
        return [str(subs[0]["id"])], "单仓需求自动命中唯一子仓"
    try:
        sys_prompt = (
            "你是资深全栈测试与研发归因专家。根据测试 Bug 描述、前后端接口契约以及各仓库信息，判断应由哪个（或哪些）仓库修复该 Bug。\n"
            "纪律要求：\n"
            "1. 只依据接口契约与各仓库实际职责链条归因，不因页面报错就盲目甩锅前端，也不因无把握就默认全选。\n"
            "2. 归因文案必须直白紧凑（去掉 AI 客套废话，2~3 句说清），明确区分「确认事实（现象/契约/代码职责）」与「推测原因（若尚未证实须标注“推测”）」。\n"
            '严格输出 JSON：{"subtask_ids": ["uuid1"], "reason": "【确认事实】...；【推测归因】..."}'
        )
        mm_bug = feishu_multimodal.enrich_context(f"{bug_title}\n{bug_desc}", _load_settings())
        triage_obj: dict[str, Any] = {
            "requirement_title": req["title"],
            "api_contract": req.get("api_contract") or {},
            "bug_title": bug_title,
            "bug_description": bug_desc,
            "subtasks": [
                {"subtask_id": str(s["id"]), "project_label": s["project_label"], "project_path": s["project_path"], "spec": s["subtask_spec"]}
                for s in subs
            ],
        }
        if mm_bug["ok_docs"]:
            triage_obj["feishu_prd_docs"] = [{"title": d["title"], "content": d["content"][:6000]} for d in mm_bug["ok_docs"]]
        usr_prompt = json.dumps(triage_obj, ensure_ascii=False)
        res = _call_llm_json(
            sys_prompt,
            usr_prompt,
            timeout=45.0,
            model_tier="fast",
            stage="defect_triage",
            usage_ctx={"requirement_id": str(req.get("id") or ""), "requirement_code": str(req.get("code") or "")},
            images=mm_bug["image_data_urls"] or None,
        )
        picked = [str(x) for x in (res.get("subtask_ids") or []) if str(x) in valid]
        if picked:
            return picked, str(res.get("reason") or "AI 自动判责归因")
    except Exception:
        pass
    return list(valid.keys()), "默认路由至全部相关子仓协同排查"


def _dispatch_defects_background(req_id: str, defect_ids: list[str], actor_name: str) -> None:
    """Background batch triage & single-round AI fix for 1 or more QA defects."""
    try:
        with _db("console") as conn:
            req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
            subs = conn.execute(
                """
                SELECT s.*, p.label AS project_label, p.path AS project_path, rev.config AS project_config
                FROM requirement_subtasks s
                JOIN projects p ON p.id = s.project_id
                LEFT JOIN project_config_heads h ON h.project_id = p.id
                LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
                WHERE s.requirement_id = %s
                ORDER BY s.deploy_order ASC
                """,
                (req_id,),
            ).fetchall()
            defects = conn.execute(
                "SELECT * FROM requirement_defects WHERE id = ANY(%s) ORDER BY created_at ASC",
                (defect_ids,),
            ).fetchall()
        if not req or not subs or not defects:
            return
        sub_list = [dict(s) for s in subs]
        sub_map = {str(s["id"]): s for s in sub_list}

        # Group defects by target subtasks (single triage per defect, combined into ONE AI round per subtask!)
        bugs_by_subtask: dict[str, list[dict[str, Any]]] = {}
        for d in defects:
            explicit = d.get("target_subtask_ids") if isinstance(d.get("target_subtask_ids"), list) else []
            picked_ids, reason = _triage_bug_subtasks(req, sub_list, d["title"], d["description"], explicit or None)
            with _db("control") as conn:
                conn.execute(
                    "UPDATE requirement_defects SET target_subtask_ids = %s, triage_reason = %s, status = 'fixing', updated_at = now() WHERE id = %s",
                    (Jsonb(picked_ids), reason, str(d["id"])),
                )
            for sid in picked_ids:
                bugs_by_subtask.setdefault(sid, []).append({**dict(d), "triage_reason": reason})

        if not bugs_by_subtask:
            return

        with _db("control") as conn:
            conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))
            for sid in bugs_by_subtask:
                conn.execute(
                    "UPDATE requirement_subtasks SET execution_owner = 'ai', status = 'ai_working', last_error = '', updated_at = now() WHERE id = %s",
                    (sid,),
                )

        mentions: list[tuple[str, str]] = []
        for sid, bug_items in bugs_by_subtask.items():
            mentions.extend(_project_people_mentions(sub_map[sid].get("project_config") or {}, "owner"))
            lines = [f"本轮打包修复共 {len(bug_items)} 个 QA 测试 Bug（请一次性全部修复并补充回归单测）："]
            for idx, b in enumerate(bug_items, 1):
                lines.append(f"\n### Bug {idx} [{b['severity']}]：{b['title']}\n现象与复现：{b['description']}\n归因说明：{b['triage_reason']}")
            combined_feedback = "\n".join(lines)
            launch_subtask_ai_async(sid, trigger_type="qa_bug", actor_name=actor_name, feedback_text=combined_feedback)

        bug_titles = "；".join(d["title"] for d in defects[:5])
        _feishu_notify(
            req.get("source_chat_id") or "",
            f"🐞 [FDE {req['code']}] 测试人员 `{actor_name}` 已打包提交 {len(defects)} 个测试 Bug 交由 AI 一次性修复：{bug_titles}\n"
            f"- 判责命中仓库：{', '.join(sub_map[sid]['project_label'] for sid in bugs_by_subtask)}\n"
            f"- AI 已在原分支启动单轮批量修复，修完并通过单测后将通知负责人复审合入 `dev`。",
            mentions=mentions,
        )
    except Exception:
        pass


def submit_qa_defect(
    req_id: str,
    *,
    title: str,
    description: str,
    severity: str = "normal",
    reporter_name: str = "qa",
    target_subtask_ids: list[str] | None = None,
    auto_trigger_ai: bool = False,
) -> dict[str, Any]:
    with _db("console") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if req["status"] != "testing":
            raise RuntimeError(
                f"当前状态 ({req['status']}) 不可登记测试 Bug：须先完成合入 dev 并部署测试环境进入测试阶段；初审阶段请直接使用「驳回给 AI 自动重改」"
            )
        # 30-second idempotency guard against accidental double clicks
        dup = conn.execute(
            """
            SELECT id FROM requirement_defects
            WHERE requirement_id = %s AND title = %s AND description = %s
              AND status IN ('open', 'fixing')
              AND created_at > now() - interval '30 seconds'
            LIMIT 1
            """,
            (req_id, title.strip()[:200], description.strip()),
        ).fetchone()
    if dup:
        return {"id": req_id, "dedup": True}

    defect_id = str(uuid4())
    sev = severity if severity in ("blocker", "high", "normal", "low") else "normal"
    with _db("control") as conn:
        conn.execute(
            """
            INSERT INTO requirement_defects
                (id, requirement_id, target_subtask_ids, triage_reason, title, description, severity, status, reporter_name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                defect_id,
                req_id,
                Jsonb(target_subtask_ids or []),
                "AI 正在后台自动判责归因..." if auto_trigger_ai else "待打包提交给 AI 统一判责修复",
                title.strip()[:200],
                description.strip(),
                sev,
                "fixing" if auto_trigger_ai else "open",
                reporter_name,
            ),
        )
        if auto_trigger_ai:
            conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))

    if auto_trigger_ai:
        if v2_queue.durable_queue_enabled():
            v2_queue.enqueue_job(
                "dispatch_defects",
                {"req_id": req_id, "defect_ids": [defect_id], "actor_name": reporter_name},
                requirement_id=req_id,
                max_attempts=2,
            )
        else:
            _AI_EXECUTOR.submit(_dispatch_defects_background, req_id, [defect_id], reporter_name)
    return {"id": req_id, "defect_id": defect_id}


def dispatch_open_defects_to_ai(req_id: str, *, actor_name: str) -> tuple[dict[str, Any], int]:
    """Batch-dispatch all `open` QA defects for a requirement into ONE AI fix round."""
    with _db("console") as conn:
        rows = conn.execute(
            "SELECT id FROM requirement_defects WHERE requirement_id = %s AND status = 'open' ORDER BY created_at ASC",
            (req_id,),
        ).fetchall()
    if not rows:
        raise RuntimeError("当前没有「待打包修复 (open)」状态的测试 Bug")
    defect_ids = [str(r["id"]) for r in rows]
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_defects SET status = 'fixing', triage_reason = 'AI 正在后台批量判责归因...', updated_at = now() WHERE id = ANY(%s)",
            (defect_ids,),
        )
        conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))
    if v2_queue.durable_queue_enabled():
        v2_queue.enqueue_job(
            "dispatch_defects",
            {"req_id": req_id, "defect_ids": defect_ids, "actor_name": actor_name},
            requirement_id=req_id,
            max_attempts=2,
        )
    else:
        _AI_EXECUTOR.submit(_dispatch_defects_background, req_id, defect_ids, actor_name)
    return len(defect_ids)


def delete_qa_defect(req_id: str, defect_id: str) -> dict[str, Any]:
    with _db("control") as conn:
        row = conn.execute(
            "DELETE FROM requirement_defects WHERE id = %s AND requirement_id = %s RETURNING id",
            (defect_id, req_id),
        ).fetchone()
    if not row:
        raise ValueError("缺陷记录不存在")
    return {"id": req_id}


def close_qa_defect(req_id: str, defect_id: str, *, actor_name: str) -> dict[str, Any]:
    with _db("control") as conn:
        row = conn.execute(
            "UPDATE requirement_defects SET status = 'closed', updated_at = now() WHERE id = %s AND requirement_id = %s RETURNING id",
            (defect_id, req_id),
        ).fetchone()
    if not row:
        raise ValueError("缺陷记录不存在")
    return {"id": req_id}


def qa_pass_and_open_main_mrs(req_id: str, *, actor_name: str, actor_role: str, comment: str = "") -> dict[str, Any]:
    """QA signs off whole-platform testing; creates clean `fde/req-... -> main` Release MRs for Maintainers."""
    with _db("console") as conn:
        req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if req["status"] != "testing":
            raise RuntimeError(f"当前状态为 {req['status']}，须先点击「部署测试环境 (dev)」完成部署验证后才可签收申请合入 main")
        deploy_info = req.get("test_deploy_info") or {}
        if not deploy_info.get("deployed_at"):
            raise RuntimeError("尚未触发测试环境部署，请先点击「部署测试环境 (dev)」并在测试环境完成验证后再签收")
        open_bugs = conn.execute(
            "SELECT title, status FROM requirement_defects WHERE requirement_id = %s AND status IN ('open', 'fixing')",
            (req_id,),
        ).fetchall()
        if open_bugs:
            titles = "；".join(b["title"] for b in open_bugs[:5])
            raise RuntimeError(f"尚有 {len(open_bugs)} 个未修复/未关闭的测试 Bug，暂不可申请合入 main：{titles}")
        subs = conn.execute(
            """
            SELECT s.*, p.gitlab_project_id, p.path AS project_path, p.label AS project_label,
                   rev.config AS project_config
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC, s.project_id ASC
            """,
            (req_id,),
        ).fetchall()
        iters_all = conn.execute(
            "SELECT * FROM requirement_iterations WHERE subtask_id = ANY(%s) ORDER BY round_no ASC, id ASC",
            ([str(s["id"]) for s in subs],),
        ).fetchall() if subs else []

    broker_tokens = _load_broker_tokens()
    settings = _load_settings()
    internal = str(settings.get("gitlab_internal_url") or "").rstrip("/")
    public = str(settings.get("gitlab_public_url") or "").rstrip("/")

    active_cand = _sync_requirement_candidate(req_id)
    cand_tag = f"C{active_cand['candidate_no']}" if active_cand else "最新组合"
    batch_items = []
    reviewer_mentions: list[tuple[str, str]] = []
    signoff_obj = {
        "actor_name": actor_name,
        "actor_role": actor_role,
        "comment": comment.strip(),
        "candidate_id": str(active_cand["id"]) if active_cand else "",
        "candidate_no": int(active_cand["candidate_no"]) if active_cand else None,
        "signed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    for sub in subs:
        gpid = int(sub["gitlab_project_id"])
        cfg = sub.get("project_config") or {}
        default_branch = str(cfg.get("default_branch") or "main")
        branch_name = str(sub["branch_name"])
        pub_token = str((broker_tokens.get(gpid) or {}).get("publication_token") or "")
        if not pub_token:
            raise RuntimeError(f"仓库 {sub['project_label']} 未配置 publication_token，无法创建 main 发布 MR")

        enc_src = urllib.parse.quote(branch_name, safe="")
        enc_tgt = urllib.parse.quote(default_branch, safe="")
        st_ex, ex_list = _gitlab_api(
            "GET",
            f"/api/v4/projects/{gpid}/merge_requests?state=opened&source_branch={enc_src}&target_branch={enc_tgt}",
            token=pub_token,
        )
        if st_ex == 200 and isinstance(ex_list, list) and ex_list:
            main_mr_iid = int(ex_list[0]["iid"])
            main_mr_url = str(ex_list[0].get("web_url") or "")
        else:
            sub_iters = [it for it in iters_all if str(it["subtask_id"]) == str(sub["id"])]
            iter_lines = "\n".join(
                f"- Round {it['round_no']} (`{it['trigger_type']}` · {it['actor_name']}): `{str(it['head_sha'])[:8]}` · 单测 {'✅' if it['sandbox_passed'] else '❌'}"
                for it in sub_iters[-8:]
            ) or "- 沙盒验证通过"
            assignment = resolve_mr_assignment(cfg.get("modules") or [], title=req["title"], description=req["description"])
            mr_desc = (
                f"### 🚀 正式发布申请（干净功能分支 → `{default_branch}`）\n\n"
                f"- **需求单号**：`{req['code']}`\n"
                f"- **需求标题**：{req['title']}\n"
                f"- **锁定集成候选版本**：`{cand_tag}`（Commit `{str(sub.get('current_head_sha') or '')[:12]}`）\n"
                f"- **干净源分支**：`{branch_name}`（绝不经过 `dev` 合入 `main`）\n"
                f"- **代码负责人初审**：✅ `{(sub.get('owner_approval') or {}).get('actor_name') or '已通过'}`\n"
                f"- **QA 整平台验收签收**：✅ `{actor_name}` ({comment.strip() or '整平台测试通过，无遗留缺陷'})\n\n"
                f"#### 迭代与人机提交证据链\n{iter_lines}\n"
            )
            payload: dict[str, Any] = {
                "source_branch": branch_name,
                "target_branch": default_branch,
                "title": f"[Release {req['code']}] {req['title']}",
                "description": mr_desc,
                "remove_source_branch": False,
            }
            if assignment.get("reviewer_ids"):
                payload["reviewer_ids"] = assignment["reviewer_ids"]
            if assignment.get("assignee_ids"):
                payload["assignee_ids"] = assignment["assignee_ids"]
            st_c, created = _gitlab_api("POST", f"/api/v4/projects/{gpid}/merge_requests", token=pub_token, payload=payload)
            if st_c not in (200, 201) or not isinstance(created, dict):
                raise RuntimeError(f"为「{sub['project_label']}」创建 main 发布 MR 失败 (HTTP {st_c}): {created}")
            main_mr_iid = int(created["iid"])
            main_mr_url = str(created.get("web_url") or "")

        if internal and public and main_mr_url.startswith(internal):
            main_mr_url = public + main_mr_url[len(internal):]

        with _db("control") as conn:
            conn.execute(
                "UPDATE requirement_subtasks SET main_mr_iid = %s, main_mr_url = %s, status = 'main_mr_open', updated_at = now() WHERE id = %s",
                (main_mr_iid, main_mr_url, str(sub["id"])),
            )
        batch_items.append({
            "subtask_id": str(sub["id"]),
            "project_id": int(sub["project_id"]),
            "project_label": sub["project_label"],
            "deploy_order": int(sub["deploy_order"]),
            "main_mr_iid": main_mr_iid,
            "main_mr_url": main_mr_url,
            "merged": False,
        })
        reviewer_mentions.extend(_project_people_mentions(cfg, "reviewer"))

    batch_id = str(uuid4())
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_defects SET status = 'closed', updated_at = now() WHERE requirement_id = %s AND status = 'resolved'",
            (req_id,),
        )
        conn.execute(
            "UPDATE requirements SET status = 'release_pending', qa_signoff = %s, qa_signed_candidate_id = %s, updated_at = now() WHERE id = %s",
            (Jsonb(signoff_obj), str(active_cand["id"]) if active_cand else None, req_id),
        )
        if active_cand:
            conn.execute(
                "UPDATE requirement_candidates SET qa_status = 'passed', qa_signoff = %s, updated_at = now() WHERE id = %s",
                (Jsonb(signoff_obj), str(active_cand["id"])),
            )
        conn.execute(
            "INSERT INTO release_batches (id, requirement_id, status, ordered_subtasks) VALUES (%s, %s, 'pending_approvals', %s)",
            (batch_id, req_id, Jsonb(batch_items)),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.qa_pass','ok',%s)",
            (actor_name, int(subs[0]["project_id"]) if subs else 1, Jsonb({"requirement_id": req_id, "batch_id": batch_id, "mrs": batch_items})),
        )

    mr_summary = "\n".join(f"- {b['project_label']} (顺位 {b['deploy_order']}): !{b['main_mr_iid']} {b['main_mr_url']}" for b in batch_items)
    _feishu_notify(
        req.get("source_chat_id") or "",
        f"✅ [FDE {req['code']}] 整平台测试验收通过！已自动生成干净分支 → `main` 正式发布 MR：\n"
        f"{mr_summary}\n"
        f"请各仓代码审核人（Maintainer）登录 FDE 需求协同看板完成终审并合入 `main`。",
        mentions=reviewer_mentions,
    )
    return {"id": req_id}


def _precheck_main_merge_simulation(
    *,
    gpid: int,
    default_branch: str,
    base_main_sha: str,
    branch_name: str,
    test_command: list[str],
    token: str | None,
) -> dict[str, Any]:
    """Production main pre-merge safety gate: when `main` has advanced since branch creation,
    simulate a 3-way merge (`live_main + feature_branch`), run semantic/JS syntax checks and
    full networkless sandbox unit tests BEFORE calling GitLab merge.
    """
    enc_main = urllib.parse.quote(default_branch, safe="")
    st_m, m_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_main}", token=token)
    if st_m != 200 or not isinstance(m_data, dict):
        return {"simulated": False, "live_main_sha": ""}
    live_main_sha = str((m_data.get("commit") or {}).get("id") or "")
    if not live_main_sha or not base_main_sha or live_main_sha == base_main_sha:
        return {"simulated": False, "live_main_sha": live_main_sha}

    base_files = _gitlab_repo_files(gpid, base_main_sha, token=token)
    main_files = _gitlab_repo_files(gpid, live_main_sha, token=token)
    branch_files = _gitlab_repo_files(gpid, branch_name, token=token)
    if not main_files or not branch_files:
        raise RuntimeError("合入 main 前模拟检查无法读取主干或源分支代码，已拦截合入，请稍后重试")

    main_changed = {p for p in (set(base_files) | set(main_files)) if main_files.get(p) != base_files.get(p)}
    branch_changed = {p for p in (set(base_files) | set(branch_files)) if branch_files.get(p) != base_files.get(p)}
    overlapping = sorted(main_changed & branch_changed)
    non_overlapping = sorted(branch_changed - main_changed)

    sim_files = dict(main_files)
    for p in non_overlapping:
        if p in branch_files:
            sim_files[p] = branch_files[p]
        else:
            sim_files.pop(p, None)

    conflict_files: list[str] = []
    if overlapping:
        if not shutil.which("git"):
            conflict_files = list(overlapping)
        else:
            with tempfile.TemporaryDirectory(prefix="fde-main-sim-") as tmp3:
                troot = Path(tmp3)
                for idx, p in enumerate(overlapping):
                    f_main = troot / f"main_{idx}"
                    f_base = troot / f"base_{idx}"
                    f_inc = troot / f"inc_{idx}"
                    f_main.write_text(main_files.get(p, ""), encoding="utf-8")
                    f_base.write_text(base_files.get(p, ""), encoding="utf-8")
                    f_inc.write_text(branch_files.get(p, ""), encoding="utf-8")
                    proc = subprocess.run(
                        ["git", "merge-file", "-p", str(f_main), str(f_base), str(f_inc)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                    if proc.returncode == 0 and not any(mk in proc.stdout for mk in ("<<<<<<<", "=======", ">>>>>>>")):
                        sim_files[p] = proc.stdout
                    else:
                        conflict_files.append(p)
    if conflict_files:
        raise RuntimeError(
            f"合入 {default_branch} 前模拟合并发现文本冲突（{default_branch} 已前进至 {live_main_sha[:8]}，冲突文件：{', '.join(conflict_files)}），"
            f"请先基于最新 {default_branch} Rebase 解决冲突并重跑沙盒测试后再合入"
        )

    sem_issues: list[str] = []
    for p in sorted(set(overlapping) | set(non_overlapping)):
        if p in sim_files:
            sem_issues.extend(_detect_semantic_merge_duplications(p, sim_files[p]))
    if sem_issues:
        raise RuntimeError(
            f"合入 {default_branch} 前模拟合并触发语义/语法安全拦截（{default_branch} 已前进至 {live_main_sha[:8]}），"
            f"为防止隐形冲突污染生产主干已阻止合入：\n" + "\n".join(sem_issues[:6])
        )

    ok_sim, out_sim = _run_isolated_tests(sim_files, test_command)
    if not ok_sim:
        raise RuntimeError(
            f"合入 {default_branch} 前模拟合并沙盒全量复测未通过（{default_branch} 已前进至 {live_main_sha[:8]}，"
            f"检测到与已上线需求存在隐形兼容冲突，已拦截合入以保护生产主干）：\n{out_sim[-1200:]}"
        )
    return {
        "simulated": True,
        "live_main_sha": live_main_sha,
        "overlapping": overlapping,
        "test_summary": out_sim[:300],
    }


def maintainer_merge_main(
    subtask_id: str,
    *,
    gl_token: str,
    gl_user: dict[str, Any],
    comment: str = "",
    trigger_prod_jenkins: bool = False,
) -> dict[str, Any]:
    """Maintainer (40+) performs final review and merges clean `fde/req-... -> main`."""
    with _db("console") as conn:
        row = conn.execute(
            """
            SELECT s.*, r.code AS req_code, r.title AS req_title, r.source_chat_id,
                   r.active_candidate_id, r.qa_signed_candidate_id,
                   p.gitlab_project_id, p.label AS project_label, rev.config AS project_config
            FROM requirement_subtasks s
            JOIN requirements r ON r.id = s.requirement_id
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.id = %s
            """,
            (subtask_id,),
        ).fetchone()
        signed_cand = None
        if row and row.get("qa_signed_candidate_id"):
            signed_cand = conn.execute(
                "SELECT * FROM requirement_candidates WHERE id = %s",
                (str(row["qa_signed_candidate_id"]),),
            ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    gpid = int(row["gitlab_project_id"])
    if not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 40:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Maintainer (40+) 权限，不可合入 main")

    # HARD CANDIDATE GATE: Prevent stale QA signoff from merging newly altered unverified code into main!
    if row.get("active_candidate_id"):
        if not row.get("qa_signed_candidate_id") or str(row["qa_signed_candidate_id"]) != str(row["active_candidate_id"]):
            raise RuntimeError("检测到代码已产生新的集成候选版本，原 QA 验收签收已自动失效！请先重新验证新候选版本并由 QA 签收后再合入 main")
        if signed_cand:
            expected_sha = str((signed_cand.get("repo_shas") or {}).get(str(int(row["project_id"]))) or "")
            enc_b = urllib.parse.quote(str(row["branch_name"]), safe="")
            st_live, live_b = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}", token=gl_token, use_bearer=True)
            live_sha = str((live_b.get("commit") or {}).get("id") or "") if st_live == 200 and isinstance(live_b, dict) else ""
            if expected_sha and live_sha and live_sha != expected_sha:
                raise RuntimeError(
                    f"检测到分支 {row['branch_name']} 最新提交 ({live_sha[:8]}) 与 QA 签收的候选版本 C{signed_cand['candidate_no']} ({expected_sha[:8]}) 不一致！"
                    f"为防止未测代码合入 main，已拦截本次合并，请先同步提交复测并重新完成 QA 签收。"
                )

    mr_iid = row.get("main_mr_iid")
    if not mr_iid:
        raise RuntimeError("该子仓尚未生成指向 main 的正式发布 MR，请先完成整平台 QA 验收")

    st_mr, mr = _gitlab_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=gl_token, use_bearer=True)
    if st_mr != 200 or not isinstance(mr, dict):
        raise RuntimeError(f"读取 main 发布 MR !{mr_iid} 失败 (HTTP {st_mr})")
    if mr.get("has_conflicts"):
        raise RuntimeError("检测到 main 分支已前进并与本分支存在合并冲突，请先让代码负责人 Rebase 冲突并重跑沙盒测试后再合入")

    sim_gate_res: dict[str, Any] = {"simulated": False}
    if mr.get("state") == "opened":
        cfg_gate = row.get("project_config") or {}
        def_branch = str(cfg_gate.get("default_branch") or "main")
        t_cmd = list(cfg_gate.get("command") or cfg_gate.get("test_command") or [])
        pub_tok_gate = str((_load_broker_tokens().get(gpid) or {}).get("publication_token") or "") or None
        sim_gate_res = _precheck_main_merge_simulation(
            gpid=gpid,
            default_branch=def_branch,
            base_main_sha=str(row.get("base_main_sha") or ""),
            branch_name=str(row["branch_name"]),
            test_command=t_cmd,
            token=pub_tok_gate,
        )
        note = f"🏁 **[FDE 终审批准并合入 main]** 审核人：`@{gl_user['username']}`"
        if sim_gate_res.get("simulated"):
            note += f"\n\n🛡️ **生产主干合入前安检通过**：已针对前进后的 `{def_branch}` (`{str(sim_gate_res.get('live_main_sha') or '')[:8]}`) 完成模拟三方合并 + 语义/JS语法检查 + 无网隔离沙盒全量单测。"
        if comment.strip():
            note += f"\n\n{comment.strip()}"
        _gitlab_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/notes", token=gl_token, use_bearer=True, payload={"body": note})
        m_st, m_resp = _gitlab_api(
            "PUT",
            f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/merge",
            token=gl_token,
            use_bearer=True,
            payload={"should_remove_source_branch": False},
        )
        if m_st not in (200, 201):
            msg = m_resp.get("message") if isinstance(m_resp, dict) else str(m_resp)
            raise RuntimeError(f"合入 main 失败 (HTTP {m_st}): {msg}")
    elif mr.get("state") != "merged":
        raise RuntimeError(f"main 发布 MR !{mr_iid} 当前状态为 {mr.get('state')}，无法合入")

    jenkins_result = None
    prod_preview_url = ""
    if trigger_prod_jenkins:
        cfg = row.get("project_config") or {}
        prod_job = str(cfg.get("prod_jenkins_job") or "").strip()
        prod_preview_url = str(cfg.get("prod_preview_url") or "").strip()
        if prod_job:
            jenkins_result = _trigger_jenkins_job(
                prod_job,
                {"BRANCH": str(cfg.get("default_branch") or "main"), "REQ_CODE": str(row["req_code"]), "SUBTASK_SHA": str(row.get("current_head_sha") or "")},
            )

    req_id = str(row["requirement_id"])
    all_released = False
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_subtasks SET status = 'merged_to_main', updated_at = now() WHERE id = %s",
            (subtask_id,),
        )
        if jenkins_result is not None:
            r_cur = conn.execute("SELECT test_deploy_info FROM requirements WHERE id = %s", (req_id,)).fetchone()
            t_info = dict((r_cur or {}).get("test_deploy_info") or {})
            p_prev = dict(t_info.get("prod_deploy") or {})
            prev_jobs = [j for j in (p_prev.get("jobs") or []) if int(j.get("project_id") or 0) != int(row["project_id"])]
            prev_jobs.append({
                "project_id": int(row["project_id"]),
                "project_label": row["project_label"],
                "preview_url": prod_preview_url,
                **jenkins_result,
            })
            t_info["prod_deploy"] = {
                "deployed_by": str(gl_user["username"]),
                "deployed_role": "maintainer",
                "deployed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "note": "终审合入 main 时联动触发生产发布",
                "jobs": prev_jobs,
            }
            conn.execute("UPDATE requirements SET test_deploy_info = %s, updated_at = now() WHERE id = %s", (Jsonb(t_info), req_id))
        subs = conn.execute("SELECT status FROM requirement_subtasks WHERE requirement_id = %s", (req_id,)).fetchall()
        if subs and all(s["status"] == "merged_to_main" for s in subs):
            conn.execute("UPDATE requirements SET status = 'released', updated_at = now() WHERE id = %s", (req_id,))
            conn.execute("UPDATE release_batches SET status = 'released', updated_at = now() WHERE requirement_id = %s", (req_id,))
            all_released = True
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(%s,%s,%s,'v2.subtask.merge_main','ok',%s)",
            (
                int(gl_user["id"]),
                str(gl_user["username"]),
                int(row["project_id"]),
                Jsonb({"subtask_id": subtask_id, "main_mr_iid": mr_iid, "prod_jenkins": jenkins_result}),
            ),
        )

    if all_released:
        _feishu_notify(
            row.get("source_chat_id") or "",
            f"🎉 [FDE {row['req_code']}] 全部关联仓库已完成终审并合入 `main` 正式基线！\n"
            f"- 需求：{row['req_title']}\n"
            f"- 最终合入审核人：`@{gl_user['username']}`",
        )
    # FR-001: Best-effort async harvest of newly introduced reusable methods from merged `main`
    try:
        def_branch = str((row.get("project_config") or {}).get("default_branch") or "main")
        if v2_queue.durable_queue_enabled():
            v2_queue.enqueue_job(
                "harvest_methods",
                {
                    "project_id": int(row["project_id"]),
                    "gitlab_project_id": gpid,
                    "default_branch": def_branch,
                    "req_code": str(row["req_code"]),
                    "actor_name": str(gl_user["username"]),
                },
                requirement_id=req_id,
                max_attempts=1,
            )
        else:
            _AI_EXECUTOR.submit(
                _harvest_reusable_methods_on_main,
                int(row["project_id"]),
                gpid,
                def_branch,
                str(row["req_code"]),
                str(gl_user["username"]),
            )
    except Exception:
        pass
    return {"id": req_id}


def _harvest_reusable_methods_on_main(
    project_id: int,
    gitlab_project_id: int,
    default_branch: str,
    req_code: str,
    actor_name: str,
) -> None:
    """FR-001 closed-loop: scan newly merged `main` and harvest newly added reusable methods into project catalog."""
    try:
        with _db("console") as conn:
            proj = conn.execute(
                """
                SELECT h.version AS config_version, r.config AS current_config
                FROM project_config_heads h
                JOIN project_config_revisions r ON r.project_id = h.project_id AND r.version = h.version
                WHERE h.project_id = %s
                """,
                (int(project_id),),
            ).fetchone()
        if not proj:
            return
        cfg = dict(proj.get("current_config") or {})
        allowed_paths = list(cfg.get("allowed_paths") or [])
        files = _gitlab_repo_files(gitlab_project_id, default_branch, allowed_paths=allowed_paths or None)
        scanned = engineering_assets.scan_reusable_catalog(files, source_tag="harvested")
        existing_std = engineering_assets.normalize_project_standards(cfg.get("engineering_standards"))
        merged, added = engineering_assets.merge_reusable_catalogs(existing_std["reusable_catalog"], scanned)
        if added <= 0:
            return
        new_ver = int(proj["config_version"]) + 1
        updated_std = {
            **existing_std,
            "reusable_catalog": merged,
            "updated_at": _iso_now(),
        }
        new_cfg = {**cfg, "engineering_standards": updated_std}
        with _db("control") as conn:
            conn.execute(
                "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                "VALUES(%s,%s,%s,0,%s,%s)",
                (int(project_id), new_ver, Jsonb(new_cfg), actor_name, f"FR-001 合入 {req_code} 后自动沉淀 {added} 个新公共方法"),
            )
            conn.execute(
                "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                (new_ver, int(project_id)),
            )
    except Exception:
        pass


def maintainer_reject_main(subtask_id: str, *, gl_token: str, gl_user: dict[str, Any], comment: str) -> dict[str, Any]:
    if not comment.strip():
        raise ValueError("终审驳回时请填写具体驳回原因")
    with _db("console") as conn:
        row = conn.execute(
            "SELECT s.*, p.gitlab_project_id FROM requirement_subtasks s JOIN projects p ON p.id = s.project_id WHERE s.id = %s",
            (subtask_id,),
        ).fetchone()
    if not row:
        raise ValueError("子任务不存在")
    gpid = int(row["gitlab_project_id"])
    if not gl_user.get("is_admin"):
        m_st, member = _gitlab_api("GET", f"/api/v4/projects/{gpid}/members/all/{gl_user['id']}", token=gl_token, use_bearer=True)
        if m_st != 200 or int((member or {}).get("access_level") or 0) < 40:
            raise PermissionError(f"您的 GitLab 账号 ({gl_user['username']}) 在该项目缺少 Maintainer (40+) 权限")
    if row.get("main_mr_iid"):
        _gitlab_api(
            "POST",
            f"/api/v4/projects/{gpid}/merge_requests/{int(row['main_mr_iid'])}/notes",
            token=gl_token,
            use_bearer=True,
            payload={"body": f"❌ **[FDE Maintainer 终审驳回]** 审核人：`@{gl_user['username']}`\n\n原因：{comment.strip()}"},
        )
        _gitlab_api(
            "PUT",
            f"/api/v4/projects/{gpid}/merge_requests/{int(row['main_mr_iid'])}",
            token=gl_token,
            use_bearer=True,
            payload={"state_event": "close"},
        )
    req_id = str(row["requirement_id"])
    with _db("control") as conn:
        conn.execute(
            "UPDATE requirement_subtasks SET execution_owner = 'ai', status = 'ai_working', main_mr_iid = NULL, main_mr_url = '', last_error = '', updated_at = now() WHERE id = %s",
            (subtask_id,),
        )
        conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))
    launch_subtask_ai_async(
        subtask_id,
        trigger_type="maintainer_reject",
        actor_name=str(gl_user["username"]),
        feedback_text=comment.strip(),
    )
    return {"id": req_id}


def _user_accessible_project_ids(gl_user: dict[str, Any] | None, gl_token: str | None) -> set[int] | None:
    """Return set of local `projects.id` accessible to the GitLab SSO member (30s read-only cache)."""
    if not gl_user or not gl_token:
        return set()
    if gl_user.get("is_admin"):
        return None
    with _db("console") as conn:
        proj_rows = conn.execute("SELECT id, gitlab_project_id FROM projects").fetchall()
    if not proj_rows:
        return set()

    def _check(p):
        lvl = _cached_member_level(int(p["gitlab_project_id"]), gl_user, gl_token)
        return int(p["id"]) if lvl >= 10 else None

    with ThreadPoolExecutor(max_workers=min(6, len(proj_rows))) as ex:
        results = list(ex.map(_check, proj_rows))
    return {pid for pid in results if pid is not None}


def resolve_requirement_id(req_ref: str) -> str:
    """Resolve either a requirement UUID or a readable code (e.g. JTB-20261214-002) to its UUID string."""
    raw = str(req_ref or "").strip()
    if not raw:
        raise ValueError("需求单不存在")
    try:
        return str(UUID(raw))
    except Exception:
        pass
    with _db("console") as conn:
        row = conn.execute(
            "SELECT id FROM requirements WHERE upper(code) = upper(%s) LIMIT 1",
            (raw,),
        ).fetchone()
    if not row:
        raise ValueError(f"未找到需求单 {raw}")
    return str(row["id"])


def list_requirements_page(
    status: str | None = None,
    limit: int = 50,
    *,
    offset: int = 0,
    q: str | None = None,
    hide_cancelled: bool = False,
    app_group_id: int | None = None,
    role: str = "admin",
    gl_user: dict[str, Any] | None = None,
    gl_token: str | None = None,
    qa_app_group_ids: list[int] | None = None,
) -> dict[str, Any]:
    clauses = []
    params: list[Any] = []
    if status:
        clauses.append("r.status = %s")
        params.append(status)
    elif hide_cancelled:
        clauses.append("r.status <> 'cancelled'")
    if app_group_id:
        clauses.append("r.app_group_id = %s")
        params.append(int(app_group_id))
    search_q = str(q or "").strip()
    if search_q:
        like_pat = f"%{search_q}%"
        clauses.append("(r.code ILIKE %s OR r.title ILIKE %s OR coalesce(r.description, '') ILIKE %s OR coalesce(r.reporter_name, '') ILIKE %s)")
        params.extend([like_pat, like_pat, like_pat, like_pat])
    if role in ("qa", "pm", "operator") and qa_app_group_ids:
        clauses.append("r.app_group_id = ANY(%s)")
        params.append([int(x) for x in qa_app_group_ids])
    if role == "member":
        allowed_pids = _user_accessible_project_ids(gl_user, gl_token)
        if allowed_pids is not None:
            if not allowed_pids:
                return {"items": [], "total": 0, "offset": max(0, int(offset)), "limit": int(limit), "has_more": False}
            clauses.append(
                "(EXISTS (SELECT 1 FROM requirement_subtasks s WHERE s.requirement_id = r.id AND s.project_id = ANY(%s)) "
                "OR (r.status = 'planning' AND NOT EXISTS (SELECT 1 FROM requirement_subtasks s WHERE s.requirement_id = r.id)))"
            )
            params.append(list(allowed_pids))
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    safe_limit = max(1, min(200, int(limit)))
    safe_offset = max(0, int(offset))
    with _db("console") as conn:
        total_row = conn.execute(
            f"SELECT count(*) AS cnt FROM requirements r {where_sql}",
            tuple(params),
        ).fetchone()
        total = int((total_row or {}).get("cnt") or 0)
        reqs = conn.execute(
            f"""
            SELECT r.*,
                   ag.code AS app_group_code,
                   ag.name AS app_group_name,
                   (SELECT count(*) FROM requirement_subtasks s WHERE s.requirement_id = r.id) AS subtask_count,
                   (SELECT count(*) FROM requirement_subtasks s WHERE s.requirement_id = r.id AND s.status IN ('merged_to_dev','main_mr_open','merged_to_main')) AS dev_merged_count,
                   (SELECT count(*) FROM requirement_subtasks s WHERE s.requirement_id = r.id AND s.status = 'merged_to_main') AS main_merged_count,
                   (SELECT count(*) FROM requirement_defects d WHERE d.requirement_id = r.id AND d.status IN ('open','fixing')) AS open_defect_count
            FROM requirements r
            LEFT JOIN app_groups ag ON ag.id = r.app_group_id
            {where_sql}
            ORDER BY r.updated_at DESC
            LIMIT %s OFFSET %s
            """,
            tuple(params + [safe_limit, safe_offset]),
        ).fetchall()
    items = [dict(r) for r in reqs]
    return {
        "items": items,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": (safe_offset + len(items)) < total,
    }


def list_requirements(
    status: str | None = None,
    limit: int = 50,
    *,
    offset: int = 0,
    q: str | None = None,
    hide_cancelled: bool = False,
    app_group_id: int | None = None,
    role: str = "admin",
    gl_user: dict[str, Any] | None = None,
    gl_token: str | None = None,
    qa_app_group_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    page = list_requirements_page(
        status=status,
        limit=limit,
        offset=offset,
        q=q,
        hide_cancelled=hide_cancelled,
        app_group_id=app_group_id,
        role=role,
        gl_user=gl_user,
        gl_token=gl_token,
        qa_app_group_ids=qa_app_group_ids,
    )
    return page["items"]


def get_requirement_detail(
    req_id: str,
    *,
    role: str = "admin",
    gl_user: dict[str, Any] | None = None,
    gl_token: str | None = None,
    qa_app_group_ids: list[int] | None = None,
) -> dict[str, Any]:
    with _db("console") as conn:
        req = conn.execute(
            """
            SELECT r.*, ag.code AS app_group_code, ag.name AS app_group_name
            FROM requirements r
            LEFT JOIN app_groups ag ON ag.id = r.app_group_id
            WHERE r.id = %s
            """,
            (req_id,),
        ).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        if role in ("qa", "pm", "operator") and qa_app_group_ids:
            agid = req.get("app_group_id")
            if not agid or int(agid) not in {int(x) for x in qa_app_group_ids}:
                raise PermissionError("您的测试账号未归属该业务项目，无权查看该需求单")
        subs = conn.execute(
            """
            SELECT s.*, p.gitlab_project_id, p.path AS project_path, p.label AS project_label,
                   rev.config AS project_config
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC, s.project_id ASC
            """,
            (req_id,),
        ).fetchall()
        sub_ids = [str(s["id"]) for s in subs]
        iters = conn.execute(
            "SELECT * FROM requirement_iterations WHERE subtask_id = ANY(%s) ORDER BY round_no DESC, id DESC",
            (sub_ids,),
        ).fetchall() if sub_ids else []
        defects = conn.execute(
            "SELECT * FROM requirement_defects WHERE requirement_id = %s ORDER BY created_at DESC",
            (req_id,),
        ).fetchall()
        batches = conn.execute(
            "SELECT * FROM release_batches WHERE requirement_id = %s ORDER BY created_at DESC LIMIT 3",
            (req_id,),
        ).fetchall()
        candidates = conn.execute(
            "SELECT * FROM requirement_candidates WHERE requirement_id = %s ORDER BY candidate_no DESC LIMIT 10",
            (req_id,),
        ).fetchall()
        step_timings, timing_summary = _load_step_timings(conn, req_id)
    try:
        from . import verify_runner
        verification_runs = verify_runner.list_verification_runs(req_id, limit=8)
    except Exception:
        verification_runs = []

    settings = _load_settings()
    gl_public = str(settings.get("gitlab_public_url") or "").rstrip("/")

    iters_by_sub: dict[str, list[dict[str, Any]]] = {}
    for it in iters:
        iters_by_sub.setdefault(str(it["subtask_id"]), []).append(dict(it))

    total_subs = len(subs)
    dev_merged_subs = sum(1 for x in subs if x["status"] in ("merged_to_dev", "main_mr_open", "merged_to_main"))
    main_merged_subs = sum(1 for x in subs if x["status"] == "merged_to_main")

    def _enrich_one(raw_s):
        s = dict(raw_s)
        gpid = int(s["gitlab_project_id"])
        cfg = s.pop("project_config", None) or {}

        # Read-only 30s cached membership check (all write actions still hit GitLab live!)
        user_level = _cached_member_level(gpid, gl_user, gl_token)

        # Strict repository isolation for GitLab SSO members: never expose unauthorized repos or their code!
        if role == "member" and user_level < 10:
            return None

        default_branch = str(cfg.get("default_branch") or "main")
        branch_name = str(s["branch_name"])
        enc_b = urllib.parse.quote(branch_name, safe="")

        live_head = None
        human_drift = None
        diffs: list[dict[str, Any]] = []
        commits: list[dict[str, Any]] = []

        # Independent QA accounts test the integrated platform and do not need raw source code diffs
        if role != "qa":
            st_b, b_data = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/{enc_b}")
            if st_b == 200 and isinstance(b_data, dict):
                c_obj = b_data.get("commit") or {}
                live_head = str(c_obj.get("id") or "")
                if live_head and s.get("current_head_sha") and live_head != s["current_head_sha"]:
                    human_drift = {
                        "live_sha": live_head,
                        "recorded_sha": s["current_head_sha"],
                        "author_name": c_obj.get("author_name") or "",
                        "commit_title": c_obj.get("title") or "",
                        "committed_date": c_obj.get("committed_date") or "",
                    }
                diffs, commits = _cached_compare_diff(gpid, default_branch, branch_name, live_head)

        sub_iters = iters_by_sub.get(str(s["id"]), [])
        latest_summary = str(sub_iters[0].get("sandbox_summary") or "") if sub_iters else ""
        s["modified_existing_tests_alert"] = "[测试断言变更提示]" in latest_summary
        s["live_head_sha"] = live_head or s.get("current_head_sha") or ""
        s["human_drift"] = human_drift
        s["diffs"] = diffs
        s["commits"] = commits
        s["iterations"] = sub_iters
        s["clone_url_http"] = f"{gl_public}/{s['project_path']}.git" if (gl_public and role != "qa") else ""
        s["takeover_commands"] = (
            f"git fetch origin\n"
            f"git checkout -B {branch_name} origin/{branch_name}\n"
            f"# 修改代码并自测后提交推送：\n"
            f"git add . && git commit -m \"fix({req['code']}): 人工调整\" && git push origin {branch_name}"
        ) if role != "qa" else ""
        s["user_permissions"] = {
            "access_level": user_level,
            "can_owner_review": user_level >= 30,
            "can_takeover": user_level >= 30,
            "can_maintainer_merge": user_level >= 40,
        }
        s["test_jenkins_job"] = str(cfg.get("test_jenkins_job") or "")
        s["prod_jenkins_job"] = str(cfg.get("prod_jenkins_job") or "")
        s["test_preview_url"] = str(cfg.get("test_preview_url") or "")
        s["prod_preview_url"] = str(cfg.get("prod_preview_url") or "")
        dev_conflict = None
        if role != "qa" and s.get("status") in ("owner_review", "manual_takeover") and s.get("dev_mr_iid"):
            try:
                dev_conflict = _inspect_dev_conflict(gpid, default_branch, branch_name, int(s["dev_mr_iid"]))
            except Exception:
                dev_conflict = None
        s["dev_conflict"] = dev_conflict
        s["dev_merge_running"] = get_dev_merge_inflight(str(s["id"]))
        s["sync_human_running"] = get_sync_human_inflight(str(s["id"]))
        return s

    if subs:
        with ThreadPoolExecutor(max_workers=min(6, len(subs))) as ex:
            mapped = list(ex.map(_enrich_one, subs))
    else:
        mapped = []
    enriched_subs = [x for x in mapped if x is not None]
    hidden_count = total_subs - len(enriched_subs)

    if role == "member" and total_subs > 0 and not enriched_subs:
        raise PermissionError("您当前登录的 GitLab 账号不是该需求涉及项目的成员，无权查看该需求")

    cand_list = [dict(c) for c in candidates]
    active_cid = str(req.get("active_candidate_id") or "")
    signed_cid = str(req.get("qa_signed_candidate_id") or "")
    active_cand = next((c for c in cand_list if str(c["id"]) == active_cid), cand_list[0] if cand_list else None)
    signed_cand = next((c for c in cand_list if str(c["id"]) == signed_cid), None)

    req_out = dict(req)
    req_out["prod_deploy_info"] = (req_out.get("test_deploy_info") or {}).get("prod_deploy") or {}
    req_out["replan_running"] = get_replan_inflight(req_id)
    return {
        "requirement": req_out,
        "subtasks": enriched_subs,
        "hidden_subtask_summary": {
            "total": total_subs,
            "visible": len(enriched_subs),
            "other_count": hidden_count,
            "dev_merged": dev_merged_subs,
            "main_merged": main_merged_subs,
        },
        "candidates": cand_list,
        "active_candidate": active_cand,
        "qa_signed_candidate": signed_cand,
        "defects": [dict(d) for d in defects],
        "release_batches": [dict(b) for b in batches],
        "step_timings": step_timings,
        "timing_summary": timing_summary,
        "verification_runs": verification_runs,
        "require_contract_approval": bool(settings.get("require_contract_approval", False)),
        "zentao_enabled": bool(settings.get("zentao_enabled", False)),
    }


def get_requirement_light_status(req_id: str) -> dict[str, Any]:
    """Ultra-fast (<15ms, zero GitLab calls) DB-only heartbeat fingerprint for zero-jitter polling."""
    with _db("console") as conn:
        req = conn.execute(
            "SELECT id, code, status, updated_at, cross_repo_audit, active_candidate_id, qa_signed_candidate_id, contract_version FROM requirements WHERE id = %s",
            (req_id,),
        ).fetchone()
        if not req:
            raise ValueError("需求单不存在")
        subs = conn.execute(
            "SELECT id, status, current_head_sha, iteration_count, max_iterations, dev_mr_iid, main_mr_iid, last_failure_kind, last_error, updated_at "
            "FROM requirement_subtasks WHERE requirement_id = %s ORDER BY deploy_order ASC, project_id ASC",
            (req_id,),
        ).fetchall()
        defects = conn.execute(
            "SELECT id, status, left(triage_reason, 80) AS triage_reason, updated_at "
            "FROM requirement_defects WHERE requirement_id = %s ORDER BY created_at DESC",
            (req_id,),
        ).fetchall()
        latest_v = conn.execute(
            "SELECT data->>'run_id' AS run_id, data->>'status' AS status FROM audit_logs "
            "WHERE action = 'v2.verify_run' AND data->>'requirement_id' = %s ORDER BY id DESC LIMIT 1",
            (req_id,),
        ).fetchone()
    audit = req.get("cross_repo_audit") if isinstance(req.get("cross_repo_audit"), dict) else {}
    v_status = str((latest_v or {}).get("status") or "")
    dev_merge_active = [str(s["id"]) for s in subs if get_dev_merge_inflight(str(s["id"]))]
    sync_human_active = [str(s["id"]) for s in subs if get_sync_human_inflight(str(s["id"]))]
    replan_active = bool(get_replan_inflight(req_id))
    fp_obj = {
        "req_status": req["status"],
        "req_updated": str(req["updated_at"]),
        "active_candidate_id": str(req.get("active_candidate_id") or ""),
        "qa_signed_candidate_id": str(req.get("qa_signed_candidate_id") or ""),
        "contract_version": int(req.get("contract_version") or 1),
        "audit_status": audit.get("status") or "",
        "audit_checked": audit.get("checked_at") or "",
        "verify_run_id": str((latest_v or {}).get("run_id") or ""),
        "verify_status": v_status,
        "dev_merge_active": dev_merge_active,
        "sync_human_active": sync_human_active,
        "replan_active": replan_active,
        "subs": [
            (str(s["id"]), s["status"], s["current_head_sha"], s["iteration_count"], s["max_iterations"], s["dev_mr_iid"], s["main_mr_iid"], s["last_failure_kind"], s["last_error"])
            for s in subs
        ],
        "defects": [(str(d["id"]), d["status"], d["triage_reason"]) for d in defects],
    }
    fingerprint = hashlib.sha256(json.dumps(fp_obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]
    has_working = (
        any(s["status"] in ("ai_working", "waiting_upstream") for s in subs)
        or bool(dev_merge_active)
        or bool(sync_human_active)
        or replan_active
        or any(d["status"] == "fixing" and "正在后台" in str(d.get("triage_reason") or "") for d in defects)
        or (audit.get("status") == "running")
        or (v_status == "running")
        or (req["status"] == "planning")
    )
    return {
        "id": str(req["id"]),
        "code": req["code"],
        "status": req["status"],
        "fingerprint": fingerprint,
        "has_working": has_working,
    }


def get_my_todos(
    *,
    role: str = "admin",
    gl_user: dict[str, Any] | None = None,
    gl_token: str | None = None,
    qa_app_group_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Return role-aware actionable todo counts and quick-jump items for the Overview dashboard."""
    with _db("console") as conn:
        reqs = conn.execute(
            "SELECT r.id, r.code, r.title, r.status, r.app_group_id, ag.code AS app_group_code, r.updated_at "
            "FROM requirements r LEFT JOIN app_groups ag ON ag.id = r.app_group_id "
            "WHERE r.status NOT IN ('released', 'cancelled') ORDER BY r.updated_at DESC LIMIT 60"
        ).fetchall()
        if role in ("qa", "pm", "operator") and qa_app_group_ids:
            allowed_g = {int(x) for x in qa_app_group_ids}
            reqs = [r for r in reqs if r.get("app_group_id") and int(r["app_group_id"]) in allowed_g]
        if not reqs:
            return {"counts": {"contract_review": 0, "owner_review": 0, "testing": 0, "main_review": 0, "ai_working": 0}, "items": []}
        req_ids = [str(r["id"]) for r in reqs]
        subs = conn.execute(
            "SELECT s.id, s.requirement_id, s.project_id, s.status, p.gitlab_project_id, p.label AS project_label "
            "FROM requirement_subtasks s JOIN projects p ON p.id = s.project_id WHERE s.requirement_id = ANY(%s)",
            (req_ids,),
        ).fetchall()

    # Preload cached member levels per repo if member
    level_by_pid: dict[int, int] = {}
    if role == "member":
        unique_gpids = {int(s["project_id"]): int(s["gitlab_project_id"]) for s in subs}
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(unique_gpids)))) as ex:
            lvls = list(ex.map(lambda kv: (kv[0], _cached_member_level(kv[1], gl_user, gl_token)), unique_gpids.items()))
        level_by_pid = dict(lvls)

    subs_by_req: dict[str, list[dict[str, Any]]] = {}
    for s in subs:
        subs_by_req.setdefault(str(s["requirement_id"]), []).append(dict(s))

    counts = {"contract_review": 0, "owner_review": 0, "testing": 0, "main_review": 0, "ai_working": 0}
    action_items: list[dict[str, Any]] = []

    for r in reqs:
        rid = str(r["id"])
        r_subs = subs_by_req.get(rid, [])
        if role == "member":
            vis_subs = [s for s in r_subs if level_by_pid.get(int(s["project_id"]), 0) >= 10]
            if r_subs and not vis_subs:
                continue
        else:
            vis_subs = r_subs

        tag = ""
        priority = 9
        if r["status"] == "contract_review" and role != "qa":
            counts["contract_review"] += 1
            tag, priority = "待确认接口契约", 1
        elif role != "qa" and any(s["status"] == "main_mr_open" and (role == "admin" or level_by_pid.get(int(s["project_id"]), 0) >= 40) for s in vis_subs):
            counts["main_review"] += 1
            tag, priority = "待我终审合 main", 1
        elif role != "qa" and any(s["status"] in ("owner_review", "manual_takeover", "failed") and (role == "admin" or level_by_pid.get(int(s["project_id"]), 0) >= 30) for s in vis_subs):
            counts["owner_review"] += 1
            tag, priority = "待我初审合 dev", 2
        elif r["status"] in ("ready_for_test_deploy", "testing"):
            counts["testing"] += 1
            tag, priority = ("待部署测试环境" if r["status"] == "ready_for_test_deploy" else "整平台测试中"), (1 if role == "qa" else 3)
        elif any(s["status"] in ("ai_working", "waiting_upstream") for s in vis_subs) or r["status"] == "planning":
            counts["ai_working"] += 1
            tag, priority = "AI 执行中", 5

        if tag:
            action_items.append({
                "id": rid,
                "code": r["code"],
                "title": r["title"],
                "status": r["status"],
                "action_tag": tag,
                "priority": priority,
                "updated_at": str(r["updated_at"]),
            })

    action_items.sort(key=lambda x: (x["priority"], x["updated_at"]), reverse=False)
    return {"counts": counts, "items": action_items[:8]}


# ======================== Feishu Direct Multi-Repo Intake ========================

def _fast_classify_projects(
    title: str,
    description: str,
    projects: list[dict[str, Any]],
    explicit_project_ids: list[int] | None = None,
) -> tuple[list[int], str]:
    """Fast (<6s) cross-repo classifier for Feishu intake (no GitLab file downloads)."""
    valid_ids = [int(p["id"]) for p in projects]
    if explicit_project_ids:
        chosen = [pid for pid in explicit_project_ids if pid in valid_ids]
        if chosen:
            return chosen, "按指令显式指定的仓库路由"
    if len(projects) <= 1:
        return valid_ids, "当前系统仅启用 1 个仓库"

    # Build compact metadata summary for fast LLM classification
    catalog = []
    for p in projects:
        cfg = p.get("current_config") or {}
        mods = [
            {
                "key": m.get("key"),
                "name": m.get("name"),
                "keywords": m.get("keywords") or [],
                "paths": m.get("path_prefixes") or [],
            }
            for m in (cfg.get("modules") or [])
            if isinstance(m, dict)
        ]
        catalog.append({
            "project_id": int(p["id"]),
            "label": p["label"],
            "path": p["path"],
            "allowed_paths": cfg.get("allowed_paths") or [],
            "modules": mods,
        })

    sys_prompt = (
        "你是多仓库研发路由器。根据业务需求判断需要改动哪些代码仓库（可能是单仓，也可能是前后端多仓同时改动）。\n"
        "判断准则：\n"
        "- 仅涉及纯页面颜色/布局/CSS文案调整 → 仅选前端仓；\n"
        "- 仅涉及后端接口逻辑/存储/服务内部处理且无需界面改动 → 仅选后端仓；\n"
        "- 涉及新增业务字段、新增功能模块、新增查询/列表/提交项、或同时提及页面样式与新增数据字段 → **必须同时选中后端仓和前端仓**！\n"
        '严格输出 JSON：{"project_ids": [2, 1], "reason": "一句话说明为什么涉及这些仓库"}'
    )
    usr_prompt = json.dumps(
        {"title": title, "description": description, "projects": catalog},
        ensure_ascii=False,
    )
    try:
        res = _call_llm_json(sys_prompt, usr_prompt, timeout=8.0, model_tier="fast", stage="feishu_route")
        picked = []
        for x in (res.get("project_ids") or []):
            if isinstance(x, int) and x in valid_ids and x not in picked:
                picked.append(x)
        if picked:
            return picked, str(res.get("reason") or "AI 跨仓语义识别")
    except Exception:
        pass

    # Deterministic heuristic fallback (fast & covers front + back keywords)
    full_text = f"{title}\n{description}".lower()
    front_hints = ("页面", "按钮", "样式", "颜色", "css", "html", "前端", "表单", "输入框", "界面", "展示", "布局")
    back_hints = ("后端", "接口", "api", "字段", "数据", "存储", "保存", "查询", "列表", "统计", "数量", "校验", "服务", "数据库", "server")
    need_front = any(k in full_text for k in front_hints)
    need_back = any(k in full_text for k in back_hints)
    picked = []
    for p in projects:
        hint = f"{p.get('path', '')} {p.get('label', '')}".lower()
        is_back = any(k in hint for k in ("back", "api", "server", "后端"))
        is_front = any(k in hint for k in ("front", "web", "ui", "前端"))
        if (is_back and need_back) or (is_front and need_front):
            picked.append(int(p["id"]))
    if not picked:
        picked = list(valid_ids)
    return picked, "跨仓关键词智能路由（LLM 降级兜底）"


def _aggregate_routing_across_projects(
    projects: list[dict[str, Any]],
    title: str,
    description: str,
    classify_reason: str,
) -> dict[str, Any]:
    """Run module_router on every involved repository and combine owners/reviewers/modules."""
    repo_labels = []
    combined_modules = []
    owners_map: dict[int, dict[str, Any]] = {}
    reviewers_map: dict[int, dict[str, Any]] = {}

    pdir = _load_person_directory_map()

    def _enrich_person(p_obj: dict[str, Any]) -> dict[str, Any]:
        c = dict(p_obj)
        uid = c.get("id")
        if isinstance(uid, int) and uid in pdir:
            d_ent = pdir[uid]
            if d_ent.get("feishu_open_id"):
                c["feishu_open_id"] = str(d_ent["feishu_open_id"])
            if not c.get("username") and d_ent.get("gitlab_username"):
                c["username"] = str(d_ent["gitlab_username"])
        return c

    # Sort backend first (deploy_order ASC) so display order is consistent
    ordered = sorted(projects, key=lambda p: (_infer_deploy_order(p), int(p["id"])))
    for p in ordered:
        cfg = p.get("current_config") or {}
        mods = cfg.get("modules") or []
        repo_labels.append(f"{p['label']} ({p['path']})")
        routed = resolve_mr_assignment(
            mods,
            changed_paths=[],
            title=title,
            description=description,
        )
        for m in (routed.get("matched_modules") or []):
            m_copy = dict(m)
            m_copy["name"] = f"[{p['label']}] {m.get('name') or m.get('key')}"
            reasons = list(m.get("reasons") or [])
            if classify_reason and not reasons:
                reasons.append(classify_reason)
            m_copy["reasons"] = reasons
            combined_modules.append(m_copy)
        for o in (routed.get("owners") or []):
            if isinstance(o, dict) and o.get("id"):
                owners_map[int(o["id"])] = _enrich_person(o)
        for r in (routed.get("reviewers") or []):
            if isinstance(r, dict) and r.get("id"):
                reviewers_map[int(r["id"])] = _enrich_person(r)
        # Fallback to default module owner/reviewer if resolve returned none
        if not (routed.get("owners") or []) and mods:
            dmod = next((x for x in mods if isinstance(x, dict) and x.get("is_default")), mods[0])
            if isinstance(dmod, dict):
                o = dmod.get("owner") or {}
                if o.get("id"):
                    owners_map[int(o["id"])] = _enrich_person(o)
                rv = dmod.get("reviewer") or {}
                if rv.get("id"):
                    reviewers_map[int(rv["id"])] = _enrich_person(rv)

    return {
        "repository": " + ".join(repo_labels),
        "routed_modules": combined_modules,
        "routed_owners": list(owners_map.values()),
        "routed_reviewers": list(reviewers_map.values()),
    }


def _finalize_feishu_requirement_async(
    req_id: str,
    code: str,
    title: str,
    description: str,
    candidate_projects: list[dict[str, Any]],
    reporter_name: str,
    source_chat_id: str,
    explicit_project_ids: list[int] | None = None,
) -> None:
    """Background worker: generate locked api_contract + subtasks and start AI coding (or pause for contract review)."""
    try:
        settings = _load_settings()
        require_approval = bool(settings.get("require_contract_approval", False))
        max_iters = max(1, min(15, int(settings.get("max_ai_iterations") or 5)))
        branch_name = f"fde/{code.lower()}"
        proj_map = {int(p["id"]): p for p in candidate_projects}

        _p_t0 = time.monotonic()
        _p_started = _iso_now()
        plan = _plan_with_llm(
            title,
            description,
            candidate_projects,
            explicit_project_ids or None,
            cancel_check=lambda: _is_cancelled(req_id),
        )
        _p_ms = int((time.monotonic() - _p_t0) * 1000)
        if _is_cancelled(req_id, check_db=True):
            return
        _record_step_timing(
            req_id,
            step_key="plan_contract",
            label="AI 跨仓规划与强契约生成",
            duration_ms=_p_ms,
            status="failed" if plan.get("planning_failed") else "ok",
            project_id=plan["subtasks"][0]["project_id"] if plan.get("subtasks") else int(candidate_projects[0]["id"]),
            detail=f"涉及 {len(plan.get('subtasks') or [])} 个仓库" + ("（规划失败已暂停）" if plan.get("planning_failed") else ""),
            started_at=_p_started,
        )
        pause_for_contract = require_approval or bool(plan.get("planning_failed"))
        next_status = "contract_review" if pause_for_contract else "in_dev"

        subtask_ids: list[str] = []
        with _db("control") as conn:
            conn.execute(
                """
                UPDATE requirements
                SET status = %s,
                    api_contract = %s,
                    acceptance_criteria = %s,
                    assumptions = %s,
                    contract_version = 1,
                    contract_approved_by = %s,
                    contract_approved_at = %s,
                    updated_at = now()
                WHERE id = %s
                """,
                (
                    next_status,
                    Jsonb(plan["api_contract"]),
                    Jsonb(plan.get("acceptance_criteria") or []),
                    Jsonb(plan.get("assumptions") or []),
                    "" if pause_for_contract else "auto-approved",
                    None if pause_for_contract else datetime.datetime.now(datetime.timezone.utc),
                    req_id,
                ),
            )
            for sub in plan["subtasks"]:
                sid = str(uuid4())
                subtask_ids.append(sid)
                proj = proj_map[sub["project_id"]]
                cfg = proj.get("current_config") or {}
                default_branch = cfg.get("default_branch") or "main"
                st_b, b_data = _gitlab_api(
                    "GET",
                    f"/api/v4/projects/{proj['gitlab_project_id']}/repository/branches/{urllib.parse.quote(default_branch, safe='')}",
                )
                base_sha = str((b_data.get("commit") or {}).get("id") or "") if st_b == 200 and isinstance(b_data, dict) else ""
                conn.execute(
                    """
                    INSERT INTO requirement_subtasks
                        (id, requirement_id, project_id, branch_name, base_main_sha,
                         current_head_sha, execution_owner, iteration_count, max_iterations,
                         subtask_spec, status, deploy_order)
                    VALUES (%s, %s, %s, %s, %s, '', 'ai', 0, %s, %s, 'queued', %s)
                    ON CONFLICT (requirement_id, project_id) DO NOTHING
                    """,
                    (
                        sid,
                        req_id,
                        sub["project_id"],
                        branch_name,
                        base_sha,
                        max_iters,
                        sub["spec"],
                        sub["deploy_order"],
                    ),
                )

        if pause_for_contract:
            mentions: list[tuple[str, str]] = []
            for sub in plan["subtasks"]:
                mentions.extend(_project_people_mentions(proj_map[sub["project_id"]].get("current_config") or {}, "owner"))
            tip_line = (
                "跨仓强契约生成暂时超时，已自动暂停避免盲写，请点击看板「🔁 重新生成强契约」重试。"
                if plan.get("planning_failed")
                else "请代码负责人打开 FDE「需求协同看板」核对并点击「确认接口契约并启动 AI 开发」。"
            )
            _feishu_notify(
                source_chat_id,
                f"📜 [FDE {code}] 跨仓规划通知\n"
                f"- 涉及仓库：{', '.join(proj_map[s['project_id']]['label'] for s in plan['subtasks'])}\n"
                f"- 契约摘要：{(plan['api_contract'] or {}).get('summary') or title}\n"
                f"{tip_line}",
                mentions=mentions,
            )
        else:
            _start_initial_subtasks_dag(req_id, reporter_name)
    except CancelledExecutionError:
        return
    except Exception as exc:
        if _is_cancelled(req_id, check_db=True):
            return
        with _db("control") as conn:
            conn.execute(
                "UPDATE requirements SET api_contract = jsonb_set(api_contract, '{plan_error}', to_jsonb(%s::text)), updated_at = now() WHERE id = %s",
                (str(exc)[:500], req_id),
            )


def create_requirement_from_feishu(
    *,
    title: str,
    description: str,
    chat_id: str,
    message_id: str,
    sender_open_id: str,
    reporter_name: str,
    explicit_project_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Fast (<6s) Feishu entry point into v2 Multi-Repo Requirement Engine.

    Returns a receipt compatible with `fde-feishu-bridge`'s `task_intake.go` so the bot
    immediately replies in-group with native `<at>` mentions for ALL matched repos' owners
    and sends 1-on-1 Feishu DMs to every routed owner!
    """
    projects = _load_registered_projects()
    enabled_projects = [p for p in projects if (p.get("current_config") or {}).get("enabled", True)]
    if not enabled_projects:
        enabled_projects = projects
    if not enabled_projects:
        raise ValueError("尚未登记任何已启用的代码仓库")

    # FR-006: Scope repositories strictly to the business App Group bound to this Feishu chat_id
    app_group = _resolve_app_group_by_chat(chat_id)
    if app_group and app_group.get("project_ids"):
        allowed_set = set(app_group["project_ids"])
        scoped_projects = [p for p in enabled_projects if int(p["id"]) in allowed_set]
        if scoped_projects:
            enabled_projects = scoped_projects
    elif app_group and not app_group.get("project_ids"):
        raise ValueError(f"当前飞书群已绑定业务项目「{app_group['name']} ({app_group['code']})」，但尚未给该项目关联任何代码仓库")

    # Idempotency check by Feishu message_id
    if message_id:
        with _db("console") as conn:
            existing = conn.execute(
                "SELECT id, code, title, description FROM requirements WHERE source_message_id = %s LIMIT 1",
                (message_id,),
            ).fetchone()
        if existing:
            with _db("console") as conn:
                sub_rows = conn.execute(
                    "SELECT project_id FROM requirement_subtasks WHERE requirement_id = %s",
                    (str(existing["id"]),),
                ).fetchall()
            sub_pids = [int(r["project_id"]) for r in sub_rows]
            chosen = [p for p in enabled_projects if int(p["id"]) in sub_pids] or enabled_projects
            routing = _aggregate_routing_across_projects(chosen, existing["title"], existing["description"], "重复回执重放")
            return {
                "task_id": str(existing["id"]),
                "requirement_code": existing["code"],
                "mode": "intake-only",
                "execution_started": False,
                "replayed": True,
                "auto_repair": True,
                "routing_stage": "v2-multi-repo-planner",
                "module_key": "multi-repo" if len(chosen) > 1 else "default",
                **routing,
            }

    _fc_t0 = time.monotonic()
    _fc_started = _iso_now()
    picked_ids, classify_reason = _fast_classify_projects(title, description, enabled_projects, explicit_project_ids)
    _fc_ms = int((time.monotonic() - _fc_t0) * 1000)
    chosen_projects = [p for p in enabled_projects if int(p["id"]) in picked_ids]
    routing = _aggregate_routing_across_projects(chosen_projects, title, description, classify_reason)

    req_id = str(uuid4())
    code_prefix = str(app_group["code"]) if app_group else "REQ"
    code = _generate_requirement_code(code_prefix)
    with _db("control") as conn:
        conn.execute(
            """
            INSERT INTO requirements
                (id, code, title, description, status, api_contract,
                 source_chat_id, source_message_id, reporter_name, reporter_open_id, app_group_id)
            VALUES (%s, %s, %s, %s, 'planning', %s, %s, %s, %s, %s, %s)
            """,
            (
                req_id,
                code,
                title.strip()[:200],
                description.strip(),
                Jsonb({"summary": f"AI 正在跨仓生成接口契约（{classify_reason}）...", "endpoints": [], "shared_conventions": []}),
                chat_id,
                message_id,
                reporter_name,
                sender_open_id,
                int(app_group["id"]) if app_group else None,
            ),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.feishu.requirement.create','ok',%s)",
            (
                reporter_name,
                int(chosen_projects[0]["id"]),
                Jsonb({"requirement_id": req_id, "code": code, "project_ids": picked_ids, "reason": classify_reason}),
            ),
        )

    _record_step_timing(
        req_id,
        step_key="feishu_classify",
        label="飞书接单与快速选仓路由",
        duration_ms=_fc_ms,
        project_id=int(chosen_projects[0]["id"]),
        detail=f"{classify_reason}（初筛 {len(chosen_projects)} 仓）",
        started_at=_fc_started,
    )

    # Kick off full contract planning + subtask AI coding asynchronously so Feishu replies in ~2s!
    # Pass all app-group-scoped enabled_projects + only user-explicit project_ids so planner can drop no-op repos cleanly!
    if v2_queue.durable_queue_enabled():
        v2_queue.enqueue_job(
            "plan_feishu_req",
            {
                "req_id": req_id,
                "code": code,
                "title": title,
                "description": description,
                "candidate_projects": enabled_projects,
                "reporter_name": reporter_name,
                "source_chat_id": chat_id,
                "explicit_project_ids": explicit_project_ids or None,
            },
            requirement_id=req_id,
            max_attempts=2,
        )
    else:
        _AI_EXECUTOR.submit(
            _finalize_feishu_requirement_async,
            req_id,
            code,
            title,
            description,
            enabled_projects,
            reporter_name,
            chat_id,
            explicit_project_ids or None,
        )

    return {
        "task_id": req_id,
        "requirement_code": code,
        "mode": "intake-only",
        "execution_started": False,
        "replayed": False,
        "auto_repair": True,
        "routing_stage": "v2-multi-repo-planner",
        "module_key": "multi-repo" if len(chosen_projects) > 1 else (routing["routed_modules"][0].get("key", "default") if routing["routed_modules"] else "default"),
        **routing,
    }


_REQ_STATUS_CN = {
    "draft": "草稿",
    "planning": "AI 跨仓规划中",
    "contract_review": "待确认接口契约",
    "in_dev": "AI 开发 / 负责人初审中",
    "ready_for_test_deploy": "已齐合 dev · 待部署测试",
    "testing": "整平台人工测试中",
    "qa_passed": "QA 已验收通过",
    "release_pending": "待 Maintainer 终审合 main",
    "released": "已合入 main 完成",
    "cancelled": "已取消",
}

_SUBTASK_STATUS_CN = {
    "queued": "等待契约确认",
    "waiting_upstream": "等待后端落地后自动启动",
    "ai_working": "AI 编码与单测中",
    "owner_review": "待负责人初审合 dev",
    "manual_takeover": "人工接管修改中",
    "merged_to_dev": "已合入 dev",
    "main_mr_open": "待终审合 main",
    "merged_to_main": "已合入 main",
    "failed": "执行异常需介入",
    "cancelled": "已取消",
}


def _resolve_requirement_row(conn, req_id_or_code: str) -> dict[str, Any] | None:
    key = str(req_id_or_code or "").strip()
    if not key:
        return None
    try:
        UUID(key)
        row = conn.execute("SELECT * FROM requirements WHERE id = %s", (key,)).fetchone()
        if row:
            return dict(row)
    except ValueError:
        pass
    row = conn.execute("SELECT * FROM requirements WHERE UPPER(code) = UPPER(%s) LIMIT 1", (key,)).fetchone()
    return dict(row) if row else None


def cancel_requirement(
    req_id_or_code: str,
    *,
    actor_name: str,
    actor_role: str = "admin",
    reason: str = "",
    gl_token: str | None = None,
    gl_user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Cancel/abort an in-flight or active requirement, stop running AI rounds, and close unmerged GitLab MRs."""
    if actor_role in ("qa", "pm", "operator"):
        raise PermissionError("当前角色无权取消研发需求单，请联系管理员或项目研发负责人")

    with _db("console") as conn:
        req = _resolve_requirement_row(conn, req_id_or_code)
        if not req:
            raise ValueError(f"未找到需求单：{req_id_or_code}")
        req_id = str(req["id"])
        subs = conn.execute(
            """
            SELECT s.*, p.gitlab_project_id, p.label AS project_label
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC
            """,
            (req_id,),
        ).fetchall()

    if req["status"] == "released":
        raise RuntimeError(f"需求 {req['code']} 已合入 main 完成发布，无法取消")
    if req["status"] == "cancelled":
        return {"id": req_id, "code": req["code"], "status": "cancelled", "closed_mrs": [], "already_cancelled": True}

    if actor_role != "admin" and subs:
        if not gl_user or not gl_token:
            raise PermissionError("取消需求需要管理员或已关联 GitLab 的项目研发成员（Developer 30+）权限")
        if not gl_user.get("is_admin"):
            has_perm = any(_cached_member_level(int(s["gitlab_project_id"]), gl_user, gl_token) >= 30 for s in subs)
            if not has_perm:
                raise PermissionError(f"您的 GitLab 账号 ({gl_user.get('username')}) 在该需求涉及的仓库中缺少 Developer (30+) 权限")

    sub_ids = [str(s["id"]) for s in subs]
    _mark_cancelled(req_id=req_id, subtask_ids=sub_ids)

    cancel_reason = (reason or "").strip() or "人工手动取消作废"
    cancel_note = f"已由 {actor_name} 取消作废：{cancel_reason}"

    with _db("control") as conn:
        conn.execute(
            "UPDATE requirements SET status = 'cancelled', updated_at = now() WHERE id = %s",
            (req_id,),
        )
        conn.execute(
            """
            UPDATE requirement_subtasks
            SET status = 'cancelled', last_failure_kind = '', last_error = %s, updated_at = now()
            WHERE requirement_id = %s AND status <> 'merged_to_main'
            """,
            (cancel_note[:1000], req_id),
        )
        conn.execute(
            "UPDATE release_batches SET status = 'cancelled', updated_at = now() WHERE requirement_id = %s AND status <> 'released'",
            (req_id,),
        )
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.cancel','ok',%s)",
            (
                actor_name,
                int(subs[0]["project_id"]) if subs else 1,
                Jsonb({"requirement_id": req_id, "code": req["code"], "reason": cancel_reason}),
            ),
        )

    # Best-effort close still-open dev / main MRs in GitLab
    broker_tokens = _load_broker_tokens()
    closed_mrs: list[str] = []
    for s in subs:
        gpid = int(s["gitlab_project_id"])
        pub_tok = str((broker_tokens.get(gpid) or {}).get("publication_token") or "")
        if not pub_tok:
            continue
        for field_name, label in (("dev_mr_iid", "dev"), ("main_mr_iid", "main")):
            mr_iid = s.get(field_name)
            if not mr_iid:
                continue
            try:
                st_g, mr_obj = _gitlab_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}", token=pub_tok)
                if st_g == 200 and isinstance(mr_obj, dict) and mr_obj.get("state") == "opened":
                    _gitlab_api(
                        "POST",
                        f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}/notes",
                        token=pub_tok,
                        payload={"body": f"🛑 **[FDE 需求已取消作废]** 操作人：`{actor_name}`\n\n原因：{cancel_reason}\n系统已自动关闭本未合入 MR。"},
                    )
                    _gitlab_api(
                        "PUT",
                        f"/api/v4/projects/{gpid}/merge_requests/{int(mr_iid)}",
                        token=pub_tok,
                        payload={"state_event": "close"},
                    )
                    closed_mrs.append(f"{s['project_label']} !{mr_iid} ({label})")
            except Exception:
                pass

    closed_line = f"\n- 已自动关闭未合入 MR：{', '.join(closed_mrs)}" if closed_mrs else ""
    _feishu_notify(
        req.get("source_chat_id") or "",
        f"🛑 [FDE {req['code']}] 需求单已取消作废！\n"
        f"- 需求：{req['title']}\n"
        f"- 操作人：{actor_name}\n"
        f"- 取消原因：{cancel_reason}{closed_line}",
    )
    return {"id": req_id, "code": req["code"], "status": "cancelled", "closed_mrs": closed_mrs}


def get_requirement_status_summary(req_id: str) -> dict[str, Any] | None:
    with _db("console") as conn:
        req = _resolve_requirement_row(conn, req_id)
        if not req:
            return None
        subs = conn.execute(
            "SELECT p.label, s.status, s.branch_name, s.dev_mr_iid, s.main_mr_iid "
            "FROM requirement_subtasks s JOIN projects p ON p.id = s.project_id "
            "WHERE s.requirement_id = %s ORDER BY s.deploy_order ASC",
            (str(req["id"]),),
        ).fetchall()
    req_cn = _REQ_STATUS_CN.get(str(req["status"]), str(req["status"]))
    sub_parts = [
        f"{s['label']}: {_SUBTASK_STATUS_CN.get(str(s['status']), str(s['status']))}"
        for s in subs
    ]
    sub_tail = f"（{' | '.join(sub_parts)}）" if sub_parts else ""
    return {
        "task_id": str(req["id"]),
        "requirement_code": str(req["code"]),
        "status": f"{req['code']} · {req_cn}{sub_tail}",
        "mode": "read-only-status",
        "result": {
            "code": req["code"],
            "title": req["title"],
            "status": req["status"],
            "status_cn": req_cn,
            "subtasks": [
                {**dict(s), "status_cn": _SUBTASK_STATUS_CN.get(str(s["status"]), str(s["status"]))}
                for s in subs
            ],
        },
    }


# ======================== Feishu Read-Only Project Q&A ========================

_QA_CTX_LOCK = threading.Lock()
_QA_CTX_CACHE: dict[str, tuple[float, str]] = {}


def _build_readonly_qa_context(chat_id: str = "") -> str:
    """Build a bounded read-only snapshot scoped strictly to the chat's bound App Group (code + modules + recent reqs)."""
    app_group = _resolve_app_group_by_chat(chat_id) if chat_id else None
    cache_key = f"group:{app_group['id']}" if app_group else "all"
    now = time.monotonic()
    with _QA_CTX_LOCK:
        cached = _QA_CTX_CACHE.get(cache_key)
        if cached and cached[1] and (now - cached[0]) < 45.0:
            return cached[1]

    projects = _load_registered_projects()
    enabled = [p for p in projects if (p.get("current_config") or {}).get("enabled", True)] or projects
    if app_group and app_group.get("project_ids"):
        scoped = [p for p in enabled if int(p["id"]) in set(app_group["project_ids"])]
        if scoped:
            enabled = scoped

    sections: list[str] = []
    if app_group:
        sections.append(f"## 当前飞书群归属业务项目：{app_group['name']}（代号 {app_group['code']}）\n{app_group.get('description') or ''}")
    # 1. Projects metadata + latest code snapshot (prefer dev branch since test env runs dev, fallback to main)
    total_code_budget = 42000
    used_code = 0
    proj_lines: list[str] = []
    for p in enabled:
        cfg = p.get("current_config") or {}
        gpid = int(p["gitlab_project_id"])
        default_branch = str(cfg.get("default_branch") or "main")
        mods_desc = []
        for m in (cfg.get("modules") or []):
            if not isinstance(m, dict):
                continue
            own = (m.get("owner") or {}).get("username") or (m.get("owner") or {}).get("name") or ""
            rev = (m.get("reviewer") or {}).get("username") or (m.get("reviewer") or {}).get("name") or ""
            mods_desc.append(f"{m.get('name') or m.get('key')}({','.join(m.get('path_prefixes') or [])}: 负责人={own}, 审核人={rev})")
        proj_lines.append(
            f"### 仓库：{p['label']} (`{p['path']}`, GitLab#{gpid})\n"
            f"- 默认分支：`{default_branch}` | 测试命令：`{' '.join(cfg.get('command') or cfg.get('test_command') or [])}`\n"
            f"- 测试环境 Jenkins Job：`{cfg.get('test_jenkins_job') or '未配置'}` | 测试预览地址：`{cfg.get('test_preview_url') or '未配置'}`\n"
            f"- 模块分工：{'；'.join(mods_desc) if mods_desc else '默认模块'}"
        )
        # Prefer dev branch (reflects latest deployed test code), fallback to default_branch
        chosen_ref = default_branch
        files: dict[str, str] = {}
        try:
            st_dev, _ = _gitlab_api("GET", f"/api/v4/projects/{gpid}/repository/branches/dev")
            if st_dev == 200:
                chosen_ref = "dev"
            files = _gitlab_repo_files(gpid, chosen_ref, allowed_paths=None)
        except Exception:
            files = {}
        if files and used_code < total_code_budget:
            filtered_qa_files, _ = repo_context.filter_prompt_files(files)
            qa_repo_map = repo_context.build_repo_map(filtered_qa_files, max_chars=4500)
            file_blocks: list[str] = []
            if qa_repo_map and used_code + len(qa_repo_map) + 80 <= total_code_budget:
                map_block = f"#### 仓库符号骨架地图 `{p['path']}` ({chosen_ref})\n```\n{qa_repo_map}\n```"
                file_blocks.append(map_block)
                used_code += len(map_block)
            # Prioritize main source/config files before tests
            ordered_paths = sorted(
                filtered_qa_files.keys(),
                key=lambda fp: (1 if fp.lower().startswith("tests/") or "test_" in fp.lower() else 0, len(fp), fp),
            )
            for fp in ordered_paths:
                if used_code >= total_code_budget:
                    break
                content = str(filtered_qa_files[fp] or "")
                if len(content) > 4000:
                    content = content[:4000] + "\n...<已截断>"
                block = f"#### 文件 `{p['path']}` ({chosen_ref}) : `{fp}`\n```\n{content}\n```"
                if used_code + len(block) > total_code_budget:
                    continue
                file_blocks.append(block)
                used_code += len(block)
            if file_blocks:
                proj_lines.append("\n".join(file_blocks))
    sections.append("## 一、已接入代码仓库与最新代码（只读快照）\n" + ("\n\n".join(proj_lines) if proj_lines else "暂无已接入仓库"))

    # 2. Recent requirements, subtasks, deploy info & defects (scoped to this app_group if bound)
    req_lines: list[str] = []
    try:
        with _db("console") as conn:
            if app_group:
                reqs = conn.execute(
                    "SELECT id, code, title, status, api_contract, test_deploy_info, updated_at "
                    "FROM requirements WHERE app_group_id = %s ORDER BY updated_at DESC LIMIT 8",
                    (int(app_group["id"]),),
                ).fetchall()
            else:
                reqs = conn.execute(
                    "SELECT id, code, title, status, api_contract, test_deploy_info, updated_at "
                    "FROM requirements ORDER BY updated_at DESC LIMIT 8"
                ).fetchall()
            for r in reqs:
                subs = conn.execute(
                    "SELECT p.label, s.status, s.branch_name, s.dev_mr_iid, s.main_mr_iid, s.last_error "
                    "FROM requirement_subtasks s JOIN projects p ON p.id = s.project_id "
                    "WHERE s.requirement_id = %s ORDER BY s.deploy_order ASC",
                    (str(r["id"]),),
                ).fetchall()
                defects = conn.execute(
                    "SELECT title, status, severity FROM requirement_defects "
                    "WHERE requirement_id = %s ORDER BY created_at DESC LIMIT 5",
                    (str(r["id"]),),
                ).fetchall()
                rcn = _REQ_STATUS_CN.get(str(r["status"]), str(r["status"]))
                sub_s = "；".join(
                    f"{s['label']}={_SUBTASK_STATUS_CN.get(str(s['status']), s['status'])}(分支 {s['branch_name']})"
                    + (f"[异常:{str(s['last_error'])[:80]}]" if s.get("last_error") else "")
                    for s in subs
                )
                dep = r.get("test_deploy_info") if isinstance(r.get("test_deploy_info"), dict) else {}
                dep_s = f"最近部署: {dep.get('deployed_by') or ''}" if dep.get("deployed_at") else "未部署测试"
                def_s = "；".join(f"[{d['status']}] {d['title']}" for d in defects) if defects else "无"
                req_lines.append(
                    f"- {r['code']}（{rcn}）：{r['title']}\n"
                    f"  子仓：{sub_s or '无'} | {dep_s} | 缺陷：{def_s}"
                )
    except Exception:
        pass
    sections.append("## 二、近期需求单与测试状态\n" + ("\n".join(req_lines) if req_lines else "暂无需求记录"))

    ctx_text = "\n\n".join(sections)
    with _QA_CTX_LOCK:
        _QA_CTX_CACHE[cache_key] = (now, ctx_text)
    return ctx_text


def answer_project_question_readonly(
    question: str,
    *,
    chat_id: str = "",
    sender_name: str = "",
) -> dict[str, Any]:
    """Strictly read-only Feishu project Q&A: inspects code & requirement state, NEVER edits code or creates tasks."""
    q = (question or "").strip()
    if not q:
        return {
            "mode": "read-only-qa",
            "answer": "你好！直接 @我 提问项目代码、接口、报错排查、模块负责人或需求进度即可（只读解答，不改代码）。\n如需让 AI 改代码，请发送「FDE 创建缺陷 FDE-AUTO <需求描述>」。",
        }
    context_snapshot = _build_readonly_qa_context(chat_id=chat_id)
    sys_prompt = (
        "你是 FDE 企业研发协同平台的【只读项目研发助手】，正在飞书项目群里直接回答成员提问。\n"
        "必须严格遵守以下 5 条铁律：\n"
        "1. 【严格只读】你绝对不会修改代码、创建分支、提交 MR 或创建任务单；也绝不要声称自己已经修改了代码或创建了任务。\n"
        "2. 【基于真实代码与状态】回答必须严格依据下方提供的真实代码仓库快照、模块分工、测试环境配置和需求单状态；"
        "当用户排查页面/接口报错或询问字段规则时，直接精准指出具体文件名、配置项、代码逻辑和根因，禁止猜测或编造不存在的文件。\n"
        "3. 【范围约束】只解答与当前接入项目代码、报错排查、测试环境、模块负责人、需求进度及 FDE 平台使用相关的问题；"
        "若提问与项目和研发完全无关（如天气、闲聊、写诗等），请简短礼貌地说明你仅解答本项目研发与运维相关问题。\n"
        "4. 【飞书群可读性】回答简洁直击重点，适合飞书群纯文本阅读（不要输出复杂 Markdown 表格，可用要点列表和短行内代码），尽量控制在 500 字以内。\n"
        "5. 【改代码引导】如果用户的问题涉及代码缺陷或需要改动代码，请在回答最后另起一行附上：\n"
        "💡 以上为只读分析，未修改代码。如需 AI 实际修改，请 @我 发送「FDE 创建缺陷 FDE-AUTO <需求或修复说明>」或在 FDE 需求看板登记测试 Bug。"
    )
    mm_qa = feishu_multimodal.enrich_context(q, _load_settings())
    doc_section = ""
    if mm_qa["ok_docs"]:
        doc_section = "\n\n========== 关联飞书云文档正文 ==========\n" + "\n\n".join(
            f"### {d['title']} ({d['url']})\n{d['content'][:8000]}" for d in mm_qa["ok_docs"]
        )
    elif mm_qa["doc_warnings"]:
        doc_section = "\n\n[飞书文档读取提示] " + "；".join(mm_qa["doc_warnings"])
    usr_prompt = (
        f"提问人：{sender_name or '群成员'}\n"
        f"群提问内容：\n{q}{doc_section}\n\n"
        f"========== 当前项目只读上下文 ==========\n"
        f"{context_snapshot}"
    )
    answer = _call_llm_text(
        sys_prompt,
        usr_prompt,
        timeout=50.0,
        reasoning_effort="low",
        model_tier="fast",
        stage="feishu_qa",
        images=mm_qa["image_data_urls"] or None,
    )
    return {"mode": "read-only-qa", "answer": answer}


# ======================== Cross-Repo Diff Reconciliation Audit ========================

_REQ_AUDIT_LOCKS_GUARD = threading.Lock()
_REQ_AUDIT_LOCKS: dict[str, threading.Lock] = {}


def _req_audit_lock(req_id: str) -> threading.Lock:
    with _REQ_AUDIT_LOCKS_GUARD:
        lock = _REQ_AUDIT_LOCKS.get(req_id)
        if lock is None:
            lock = threading.Lock()
            _REQ_AUDIT_LOCKS[req_id] = lock
        return lock


def run_cross_repo_audit(
    req_id: str,
    *,
    auto_rework: bool = False,
    force: bool = False,
    actor_name: str = "FDE 跨仓对账审查器",
) -> dict[str, Any]:
    """Compare cumulative diffs across all repos of a requirement against api_contract & each other."""
    lock = _req_audit_lock(req_id)
    with lock:
        with _db("console") as conn:
            req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
            if not req:
                raise ValueError("需求单不存在")
            subs = conn.execute(
                """
                SELECT s.*, p.gitlab_project_id, p.path AS project_path, p.label AS project_label,
                       rev.config AS project_config
                FROM requirement_subtasks s
                JOIN projects p ON p.id = s.project_id
                LEFT JOIN project_config_heads h ON h.project_id = p.id
                LEFT JOIN project_config_revisions rev ON rev.project_id = p.id AND rev.version = h.version
                WHERE s.requirement_id = %s
                ORDER BY s.deploy_order ASC, s.project_id ASC
                """,
                (req_id,),
            ).fetchall()

        if len(subs) < 2:
            result = {
                "status": "skipped",
                "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "summary": "单仓需求无需跨仓交叉对账",
                "issues": [],
                "checked_shas": {},
                "auto_reworked": False,
                "auto_rework_count": 0,
            }
            with _db("control") as conn:
                conn.execute("UPDATE requirements SET cross_repo_audit = %s WHERE id = %s", (Jsonb(result), req_id))
            return result

        current_shas = {str(s["project_id"]): str(s.get("current_head_sha") or "") for s in subs}
        prev_audit = req.get("cross_repo_audit") if isinstance(req.get("cross_repo_audit"), dict) else {}
        prev_rework_count = int(prev_audit.get("auto_rework_count") or 0)
        if not force and prev_audit.get("checked_shas") == current_shas and prev_audit.get("status") in ("passed", "warning", "mismatch"):
            return prev_audit
        if any(not sha for sha in current_shas.values()):
            raise RuntimeError("尚有子仓未生成有效代码提交，暂不可执行跨仓对账")

        running_state = {
            **prev_audit,
            "status": "running",
            "summary": "AI 正在交叉比对前后端代码 Diff 与接口契约（URL/字段名/类型/取值范围/错误码）...",
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        with _db("control") as conn:
            conn.execute("UPDATE requirements SET cross_repo_audit = %s WHERE id = %s", (Jsonb(running_state), req_id))

        # Gather cumulative source diffs (main..fde/req-...) + FR-002 millisecond static route pre-check
        repo_diffs = []
        static_repo_inputs = []
        for s in subs:
            gpid = int(s["gitlab_project_id"])
            cfg = s.get("project_config") or {}
            default_branch = str(cfg.get("default_branch") or "main")
            enc_b = urllib.parse.quote(str(s["branch_name"]), safe="")
            st_cmp, cmp_data = _gitlab_api(
                "GET",
                f"/api/v4/projects/{gpid}/repository/compare?from={urllib.parse.quote(default_branch, safe='')}&to={enc_b}",
            )
            file_diffs = []
            if st_cmp == 200 and isinstance(cmp_data, dict):
                raw_diffs = [d for d in (cmp_data.get("diffs") or []) if isinstance(d, dict)]
                # Put implementation files before tests/README so the LLM always sees full API/form diffs
                raw_diffs.sort(key=lambda d: (1 if str(d.get("new_path") or "").startswith("tests/") or str(d.get("new_path") or "").endswith(".md") else 0))
                for d in raw_diffs[:10]:
                    file_diffs.append({
                        "path": str(d.get("new_path") or d.get("old_path") or ""),
                        "diff": str(d.get("diff") or "")[:5000],
                    })
            try:
                head_files = _gitlab_repo_files(gpid, str(s.get("current_head_sha") or s["branch_name"]), allowed_paths=cfg.get("allowed_paths") or None)
            except Exception:
                head_files = {}
            static_repo_inputs.append({
                "project_id": int(s["project_id"]),
                "project_label": s["project_label"],
                "project_path": s["project_path"],
                "files": head_files,
            })
            std_aud = engineering_assets.normalize_project_standards(cfg.get("engineering_standards"))
            rd_entry: dict[str, Any] = {
                "project_id": int(s["project_id"]),
                "project_label": s["project_label"],
                "project_path": s["project_path"],
                "subtask_status": s["status"],
                "head_sha": str(s.get("current_head_sha") or "")[:12],
                "diffs": file_diffs,
            }
            if std_aud["business_rules"]:
                rd_entry["business_rules"] = std_aud["business_rules"][:1500]
            if std_aud["engineering_rules"]:
                rd_entry["engineering_rules"] = std_aud["engineering_rules"][:1500]
            repo_diffs.append(rd_entry)

        sys_prompt = (
            "你是资深全栈架构审查专家。请对同一业务需求下的后端与前端代码 Diff 做严格的【跨仓一致性交叉对账】。\n"
            "重点核查以下 6 项，不要遗漏细节，也不要捕风捉影：\n"
            "1. api_path：前端请求的 URL 路径、HTTP 方法与后端路由是否完全一致；\n"
            "2. field_name：请求体与响应体 JSON 字段名拼写/大小写是否完全一致；\n"
            "3. data_type：字段数据类型（如整数 int vs 字符串 string、数组 vs 对象）前后端是否一致；\n"
            "4. value_range：取值范围、必填/选填、边界校验（例如前端 min=1 仅允许正整数 vs 后端允许 >=0，或最大长度不一致）；\n"
            "5. error_code：HTTP 状态码与错误响应字段解析是否兼容；\n"
            "6. field_order：需求明确要求的字段顺序、新增字段语义是否在前后端一致落地。\n\n"
            "严重级别定义：\n"
            "- blocker：会导致联调失败、接口报错、边界校验矛盾（例如前端允许的值后端拒绝或反之）、字段名/类型不匹配；\n"
            "- warning：不影响主流程联调，但存在注释/默认值/轻微口径差异，建议提醒负责人确认。\n\n"
            "额外审查要求（帮助研发 10 秒判断风险，去掉 AI 客套废话）：\n"
            "- `safety_fact`：用 1 句大白话说清“本次多仓改动之所以大概率安全的 1 个核心依据”（例如未改动既有路由/鉴权/老字段，且新增逻辑隔离在独立接口中）；若存在阻塞不一致则说明核心缺口。\n"
            "- `blast_radius_notes`：列出最多 3 条“最容易波及、建议研发初审重点盯一眼的跨边界影响面”（例如既有页面按钮联动、老数据缺省值兼容、异步竞态/重复提交）；没有则输出空数组 `[]`。\n\n"
            "严格输出 JSON 对象，格式如下：\n"
            "{\n"
            '  "status": "passed" | "warning" | "mismatch",\n'
            '  "summary": "一句简明直白的对账结论（去套话）",\n'
            '  "safety_fact": "本次改动之所以安全的核心依据（或核心阻塞缺口）",\n'
            '  "blast_radius_notes": ["研发初审建议重点核对的跨边界影响点（最多3条）"],\n'
            '  "issues": [\n'
            '    {\n'
            '      "severity": "blocker" | "warning",\n'
            '      "category": "api_path" | "field_name" | "data_type" | "value_range" | "error_code" | "field_order" | "other",\n'
            '      "title": "问题简述",\n'
            '      "detail": "具体说明后端和前端各自是怎么写的、哪里不一致",\n'
            '      "suggested_project_id": 2,\n'
            '      "suggested_fix": "给出具体可执行的统一对齐修改方案"\n'
            '    }\n'
            '  ]\n'
            "}\n"
            "注：若存在至少 1 个 blocker，status 必须为 mismatch；仅含 warning 时 status 为 warning；完全一致时 issues 为空且 status 为 passed。"
        )
        static_precheck = static_contract_checker.run_static_cross_repo_precheck(
            repo_files_list=static_repo_inputs,
            api_contract=req.get("api_contract") or {},
        )
        usr_prompt = json.dumps(
            {
                "requirement_code": req["code"],
                "requirement_title": req["title"],
                "requirement_description": req["description"],
                "api_contract": req.get("api_contract") or {},
                "static_route_precheck": static_precheck,
                "repositories": repo_diffs,
            },
            ensure_ascii=False,
        )

        _aud_t0 = time.monotonic()
        _aud_started = _iso_now()
        try:
            llm_res = _call_llm_json(
                sys_prompt,
                usr_prompt,
                timeout=120.0,
                model_tier="primary",
                stage="cross_repo_audit",
                usage_ctx={"requirement_id": str(req.get("id") or ""), "requirement_code": str(req.get("code") or "")},
            )
            raw_issues = llm_res.get("issues") if isinstance(llm_res.get("issues"), list) else []
            valid_pids = {int(s["project_id"]) for s in subs}
            issues = []
            for item in raw_issues[:15]:
                if not isinstance(item, dict):
                    continue
                sev = "blocker" if str(item.get("severity") or "").lower() == "blocker" else "warning"
                spid = item.get("suggested_project_id")
                issues.append({
                    "severity": sev,
                    "category": str(item.get("category") or "other")[:32],
                    "title": str(item.get("title") or "跨仓口径不一致")[:160],
                    "detail": str(item.get("detail") or "")[:1000],
                    "suggested_project_id": int(spid) if isinstance(spid, int) and spid in valid_pids else None,
                    "suggested_fix": str(item.get("suggested_fix") or "")[:600],
                })
            # Merge deterministic static route pre-check blockers if LLM missed them
            existing_titles = {i["title"] for i in issues}
            for sf in (static_precheck.get("findings") or []):
                if sf["severity"] == "blocker" and sf["title"] not in existing_titles:
                    issues.insert(0, sf)
            has_blocker = any(i["severity"] == "blocker" for i in issues)
            has_warning = any(i["severity"] == "warning" for i in issues)
            final_status = "mismatch" if has_blocker else ("warning" if has_warning else "passed")
            summary = str(llm_res.get("summary") or (
                "前后端接口契约与代码 Diff 完全一致" if final_status == "passed"
                else f"检测到 {sum(1 for i in issues if i['severity']=='blocker')} 处严重不一致、{sum(1 for i in issues if i['severity']=='warning')} 处口径提醒"
            ))[:400]
            safety_fact = str(llm_res.get("safety_fact") or "").strip()[:320]
            raw_blast = llm_res.get("blast_radius_notes") if isinstance(llm_res.get("blast_radius_notes"), list) else []
            blast_radius_notes = [str(x).strip()[:240] for x in raw_blast if str(x or "").strip()][:3]
            _record_step_timing(
                req_id,
                step_key="cross_repo_audit",
                label="跨仓 Diff 交叉对账",
                duration_ms=int((time.monotonic() - _aud_t0) * 1000),
                status="ok",
                project_id=int(subs[0]["project_id"]),
                detail=f"结论：{final_status}（{len(issues)} 项提醒）",
                started_at=_aud_started,
            )
        except Exception as exc:
            _record_step_timing(
                req_id,
                step_key="cross_repo_audit",
                label="跨仓 Diff 交叉对账",
                duration_ms=int((time.monotonic() - _aud_t0) * 1000),
                status="failed",
                project_id=int(subs[0]["project_id"]),
                detail=f"{type(exc).__name__}: {str(exc)[:120]}",
                started_at=_aud_started,
            )
            err_result = {
                "status": "warning",
                "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "checked_shas": current_shas,
                "summary": f"自动跨仓对账暂未完成（{type(exc).__name__}），可稍后手动点击重新对账",
                "issues": [],
                "auto_reworked": False,
                "auto_rework_count": prev_rework_count,
            }
            with _db("control") as conn:
                conn.execute("UPDATE requirements SET cross_repo_audit = %s WHERE id = %s", (Jsonb(err_result), req_id))
            return err_result

        # Optional bounded auto-rework on blocker mismatches (max 2 auto rounds per requirement!)
        auto_reworked = False
        reworked_sub_labels = []
        sub_by_pid = {int(s["project_id"]): s for s in subs}
        blocker_issues = [i for i in issues if i["severity"] == "blocker"]
        can_auto_rework = auto_rework and bool(blocker_issues) and (prev_rework_count < 2 or force)
        if can_auto_rework:
            issues_by_pid: dict[int, list[dict[str, Any]]] = {}
            for iss in blocker_issues:
                pid = iss.get("suggested_project_id")
                if pid not in sub_by_pid:
                    # Default to backend (lowest deploy_order) if unspecified
                    pid = int(subs[0]["project_id"])
                issues_by_pid.setdefault(pid, []).append(iss)

            eligible_pids = []
            for pid in issues_by_pid:
                sub = sub_by_pid[pid]
                allowed_states = ("owner_review", "merged_to_dev") if force else ("owner_review",)
                if sub["status"] in allowed_states and sub["execution_owner"] == "ai":
                    eligible_pids.append(pid)

            if eligible_pids:
                auto_reworked = True
                prev_rework_count += 1
                with _db("control") as conn:
                    conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))
                    for pid in eligible_pids:
                        sub = sub_by_pid[pid]
                        conn.execute(
                            "UPDATE requirement_subtasks SET status = 'ai_working', last_error = '', updated_at = now() WHERE id = %s",
                            (str(sub["id"]),),
                        )
                for pid in eligible_pids:
                    sub = sub_by_pid[pid]
                    reworked_sub_labels.append(sub["project_label"])
                    lines = ["[FDE 跨仓 Diff 交叉对账自动打回对齐] 检测到前后端代码存在以下不一致，请按建议立即统一对齐并确保单元测试通过："]
                    for idx, iss in enumerate(issues_by_pid[pid], 1):
                        lines.append(f"\n{idx}. 【{iss['category']}】{iss['title']}\n差异详情：{iss['detail']}\n统一修改建议：{iss['suggested_fix']}")
                    launch_subtask_ai_async(
                        str(sub["id"]),
                        trigger_type="owner_reject",
                        actor_name=actor_name,
                        feedback_text="\n".join(lines),
                    )

        audit_result = {
            "status": final_status,
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "checked_shas": current_shas,
            "summary": summary,
            "safety_fact": safety_fact,
            "blast_radius_notes": blast_radius_notes,
            "issues": issues,
            "auto_reworked": auto_reworked,
            "reworked_repos": reworked_sub_labels,
            "auto_rework_count": prev_rework_count,
        }
        with _db("control") as conn:
            conn.execute(
                "UPDATE requirements SET cross_repo_audit = %s, updated_at = now() WHERE id = %s",
                (Jsonb(audit_result), req_id),
            )
            conn.execute(
                "UPDATE requirement_candidates SET audit_status = %s, updated_at = now() "
                "WHERE id = (SELECT active_candidate_id FROM requirements WHERE id = %s)",
                (final_status, req_id),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.requirement.cross_repo_audit','ok',%s)",
                (actor_name, int(subs[0]["project_id"]), Jsonb({"requirement_id": req_id, "status": final_status, "issue_count": len(issues), "auto_reworked": auto_reworked})),
            )

        if final_status in ("mismatch", "warning"):
            mentions: list[tuple[str, str]] = []
            for s in subs:
                mentions.extend(_project_people_mentions(s.get("project_config") or {}, "owner"))
            icon = "🚨" if final_status == "mismatch" else "⚠️"
            issue_lines = "\n".join(f"- [{i['severity']}] {i['title']}：{i['suggested_fix']}" for i in issues[:4])
            tail = (
                f"\n🤖 已自动打回 {', '.join(reworked_sub_labels)} 触发 AI 对齐修复！"
                if auto_reworked
                else "\n请在需求协同看板查看详情，确认对齐或点击「一键按对账建议自动修复」。"
            )
            _feishu_notify(
                req.get("source_chat_id") or "",
                f"{icon} [FDE {req['code']}] 前后端 Diff 自动交叉对账提醒：{summary}\n{issue_lines}{tail}",
                mentions=mentions,
            )
        return audit_result


def maybe_trigger_cross_repo_audit_async(req_id: str) -> None:
    """Trigger automatic cross-repo diff reconciliation once all subtasks have passed their own unit tests."""
    try:
        with _db("console") as conn:
            req = conn.execute("SELECT cross_repo_audit FROM requirements WHERE id = %s", (req_id,)).fetchone()
            subs = conn.execute(
                "SELECT project_id, status, current_head_sha FROM requirement_subtasks WHERE requirement_id = %s",
                (req_id,),
            ).fetchall()
        if not req or len(subs) < 2:
            return
        if any(s["status"] in ("queued", "waiting_upstream", "ai_working", "failed", "cancelled") or not s.get("current_head_sha") for s in subs):
            return
        current_shas = {str(s["project_id"]): str(s["current_head_sha"]) for s in subs}
        prev = req.get("cross_repo_audit") if isinstance(req.get("cross_repo_audit"), dict) else {}
        if prev.get("checked_shas") == current_shas and prev.get("status") in ("passed", "warning", "mismatch"):
            return
        settings = _load_settings()
        auto_rework = bool(settings.get("auto_rework_on_cross_repo_mismatch", False))
        if v2_queue.durable_queue_enabled():
            v2_queue.enqueue_job(
                "cross_repo_audit",
                {"req_id": req_id, "auto_rework": auto_rework, "force": False},
                requirement_id=req_id,
                max_attempts=2,
            )
        else:
            _AI_EXECUTOR.submit(run_cross_repo_audit, req_id, auto_rework=auto_rework, force=False)
    except Exception:
        pass
