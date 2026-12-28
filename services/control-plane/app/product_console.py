"""Full-Web Product Console API for FDE (Feishu-Driven Engineering).

Provides a unified, browser-operated management plane covering:
1. Multi-project overview, task board, execution timeline, and live GitLab MR/diff inspection
2. Visual New Project Registration & SSH Key Isolation Wizard (preflight + apply)
3. One-click CI/CD & Release Pipeline operations (Merged Review, Readiness, Jenkins Build, Approval Queue, Release)
4. Feishu AI Natural Language Context & P7 Knowledge Base synchronization and preview
5. One-click P8 Operations Patrol, Encrypted Backup status/trigger, and Audit Log Explorer
"""

from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Literal
import urllib.error
import urllib.parse
import urllib.request
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from . import product_runtime


BASE_DIR = Path(__file__).resolve().parent
P3_ROOT = BASE_DIR.parent
WORK_ROOT = P3_ROOT.parent
PROJECT_ROOT = WORK_ROOT.parent
OUTPUTS_DIR = PROJECT_ROOT / "outputs"
PLATFORM_DIR = Path(os.getenv("FDE_PLATFORM_DIR", r"D:\back27\fde-vmware-pilot\platform"))
PWSH_BIN = os.getenv(
    "FDE_PWSH_BIN",
    r"C:\Users\pwl\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe",
)
PYTHON_BIN = sys.executable

router = APIRouter(prefix="/api/product", tags=["product-console"])


def _load_broker_token() -> str:
    if product_runtime.enabled():
        return _load_system_settings()["gitlab_read_token"]
    broker_file = PLATFORM_DIR / "resident-portable" / "broker.json"
    if broker_file.is_file():
        try:
            data = json.loads(broker_file.read_text(encoding="utf-8"))
            return data.get("gitlab_token", "")
        except Exception:
            pass
    return os.getenv("FDE_GITLAB_TOKEN", "")


def _gitlab_get(path: str, timeout: float = 6.0):
    token = _load_broker_token()
    if product_runtime.enabled():
        import httpx
        base = _load_system_settings()["gitlab_internal_url"]
        with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            response = client.get(base + path, headers={"PRIVATE-TOKEN": token})
            response.raise_for_status()
            return response.json()
    base = os.getenv("FDE_GITLAB_ORIGIN", "http://127.0.0.1:8081").rstrip("/")
    req = urllib.request.Request(
        base + path,
        headers={"PRIVATE-TOKEN": token, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_probe(url: str, timeout: float = 3.0, *, host=None) -> dict:
    try:
        headers = {"User-Agent": "fde-product-console/1.0"}
        if host:
            headers["Host"] = host
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
            parsed = None
            try:
                parsed = json.loads(body)
            except Exception:
                pass
            return {"ok": resp.status == 200, "status": resp.status, "json": parsed}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "json": None}
    except Exception as exc:
        return {"ok": False, "status": 0, "error": type(exc).__name__, "json": None}


def _product_db(role):
    from psycopg import connect
    from psycopg.rows import dict_row

    cfg = product_runtime.read_role(role)
    return connect(host=cfg["db_host"], dbname=cfg["db_name"], user=cfg["db_user"],
                   password=cfg["db_password"], connect_timeout=4, row_factory=dict_row)


def _db_query(sql: str, params: tuple = ()) -> list[dict]:
    """Query P3 PostgreSQL database either via app pool or docker exec fallback."""
    if product_runtime.enabled():
        with _product_db("console") as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            return conn.execute(sql, params).fetchall()
    try:
        from . import main as api_main
        pool = getattr(api_main.app.state, "pool", None)
        if pool is not None:
            with pool.connection() as conn:
                rows = conn.execute(sql, params).fetchall()
                return [dict(r) for r in rows]
    except Exception:
        pass

    # Fallback: query fde-p3-preview-db directly via docker exec python/psql so standalone console works seamlessly
    py_script = (
        "import json, psycopg; from psycopg.rows import dict_row; "
        "conn = psycopg.connect('dbname=fde_control user=postgres', row_factory=dict_row); "
        f"rows = conn.execute({sql!r}, {params!r}).fetchall(); "
        "print(json.dumps(rows, default=str))"
    )
    proc = subprocess.run(
        ["docker", "exec", "fde-p3-preview-db", "psql", "-U", "postgres", "-d", "fde_control", "-t", "-A", "-c",
         f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({sql}) t;"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return json.loads(proc.stdout.strip())
    return []


def _managed_overview():
    settings = _load_system_settings()
    checks = [
        ("fde-api", "P3 控制平面", "http://fde-api:8000/health", None),
        ("fde-feishu-intake", "飞书签名收件", "http://fde-feishu-intake:8000/health", None),
        ("fde-resident-gateway", "任务准入网关", "http://fde-resident-gateway:8000/health", "127.0.0.1:18094"),
        ("fde-resident-supervisor", "独立测试与签名", "http://fde-resident-supervisor:8000/health", None),
        ("fde-resident-broker", "GitLab 草稿发布", "http://fde-resident-broker:8000/health", None),
        ("fde-v2-worker", "v2 持久化 Worker (FR-002)", "http://fde-v2-worker:8001/health", None),
        ("fde-p7-knowledge", "P7 知识库", "http://fde-p7-knowledge:18107/health", "localhost"),
        ("gitlab", "GitLab", settings["gitlab_internal_url"] + "/users/sign_in", None),
        ("jenkins", "Jenkins", settings["jenkins_url"] + "/login", None),
    ]

    def service(item):
        name, label, url, host = item
        result = _http_probe(url, host=host)
        return {"container": name, "label": label, "url": url, "healthy": result["ok"],
                "state": "running" if result["ok"] else "unavailable",
                "health": "healthy" if result["ok"] else "unknown", "restarts": 0,
                "details": result["json"]}

    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        services = list(pool.map(service, checks))
    try:
        worker = product_runtime.read_json(Path("/var/lib/fde-worker/status.json"))
        worker_recent = datetime.datetime.now().timestamp() - worker["at"] < 60
    except (OSError, KeyError, ValueError, TypeError):
        worker, worker_recent = {}, False
    services.append({"container": "fde-resident-worker", "label": "Resident Worker",
                     "state": worker.get("status", "unavailable"), "health": "healthy" if worker_recent else "unknown",
                     "healthy": worker_recent, "restarts": 0, "url": None})
    return {
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "services": services, "healthy_count": sum(item["healthy"] for item in services), "total_count": len(services),
        "environments": {"vue_preview": {}, "sample_api": {}, "feishu_vm_relay": {},
                         "gitlab": settings["gitlab_public_url"], "jenkins": settings["jenkins_url"]},
        "backups": {},
        "managed_product": True,
    }


@router.get("/overview")
def product_overview():
    """Return full system status, container health, environment endpoints, and backup freshness."""
    if product_runtime.enabled():
        return _managed_overview()
    containers_to_check = [
        ("fde-p3-preview-api", "P3 控制平面 API", "http://127.0.0.1:18090/health"),
        ("fde-p3-preview-db", "P3 核心数据库 (PostgreSQL 17)", None),
        ("fde-feishu-intake", "飞书事件收件与签名网关", "http://127.0.0.1:18092/health"),
        ("fde-resident-portable-gateway-1", "Resident 任务准入网关", None),
        ("fde-resident-portable-worker-1", "Resident AI 修复执行器 (Worker)", None),
        ("fde-resident-portable-supervisor-1", "Resident 独立容器测试与签名监督器", None),
        ("fde-resident-portable-broker-1", "Resident GitLab Draft MR 发布代理", None),
        ("fde-p7-staging-knowledge-1", "P7 权限级产品知识问答服务", "http://127.0.0.1:18107/health"),
        ("fde-static-p4-vue-preview", "Vue 测试预览环境 (vue-preview)", "http://127.0.0.1:18082/version"),
        ("fde-pilot-sample", "Sample API 测试环境", "http://127.0.0.1:18080/version"),
        ("gitlab", "GitLab CE 代码与 MR 平台", "http://127.0.0.1:8081/users/sign_in"),
        ("jenkins", "Jenkins 2.541 CI/CD 与发布审批中心", "http://127.0.0.1:8080/login"),
    ]

    fmt = "{{.Name}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.RestartCount}}"
    cmd = ["docker", "inspect", "--format", fmt] + [c[0] for c in containers_to_check]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    inspected = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().lstrip("/").split("|")
        if len(parts) == 4:
            inspected[parts[0]] = {
                "state": parts[1],
                "health": parts[2],
                "restarts": int(parts[3]) if parts[3].isdigit() else 0,
            }

    services = []
    for cid, label, url in containers_to_check:
        info = inspected.get(cid, {"state": "unknown", "health": "unknown", "restarts": 0})
        healthy = info["state"] == "running" and info["health"] in ("healthy", "none")
        services.append({
            "container": cid,
            "label": label,
            "state": info["state"],
            "health": info["health"],
            "restarts": info["restarts"],
            "healthy": healthy,
            "url": url,
        })

    vue_ver = _http_probe(os.getenv("FDE_LEGACY_VUE_PREVIEW_URL", "http://127.0.0.1:18082/version"))
    sample_ver = _http_probe(os.getenv("FDE_LEGACY_SAMPLE_API_URL", "http://127.0.0.1:18080/version"))
    relay_health_url = os.getenv("FDE_LEGACY_FEISHU_RELAY_URL", "http://127.0.0.1:18092/health")
    feishu_relay = _http_probe(relay_health_url)

    p3_backup = {}
    p3_backup_path = PLATFORM_DIR / "p3" / "last-success.json"
    if p3_backup_path.is_file():
        try:
            p3_backup = json.loads(p3_backup_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    plat_backup = {}
    plat_backup_path = PLATFORM_DIR.parent / "platform-last-success.json"
    if plat_backup_path.is_file():
        try:
            plat_backup = json.loads(plat_backup_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    p7_backup = {}
    p7_ev_path = OUTPUTS_DIR / "p8-p7-live-staging-backup-2026-11-30.json"
    if not p7_ev_path.is_file():
        p7_ev_path = OUTPUTS_DIR / "p8-p7-live-staging-backup-2026-11-27.json"
    if p7_ev_path.is_file():
        try:
            p7_backup = json.loads(p7_ev_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "observed_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
        "services": services,
        "healthy_count": sum(1 for s in services if s["healthy"]),
        "total_count": len(services),
        "environments": {
            "vue_preview": {
                "url": "http://127.0.0.1:18082/vue-next-admin-preview/",
                "version_info": vue_ver.get("json"),
                "online": vue_ver.get("ok", False),
            },
            "sample_api": {
                "url": "http://127.0.0.1:18080",
                "version_info": sample_ver.get("json"),
                "online": sample_ver.get("ok", False),
            },
            "feishu_vm_relay": {
                "url": relay_health_url,
                "health_info": feishu_relay.get("json"),
                "online": feishu_relay.get("ok", False),
            },
            "gitlab": os.getenv("FDE_GITLAB_PUBLIC_URL", "http://127.0.0.1:18081"),
            "jenkins": os.getenv("FDE_JENKINS_URL", "http://127.0.0.1:8080"),
        },
        "backups": {
            "p3": p3_backup,
            "platform": plat_backup,
            "p7": {
                "backup_name": p7_backup.get("backup_name"),
                "observed_at": p7_backup.get("observed_at"),
                "status": p7_backup.get("status"),
                "encrypted_sha256": p7_backup.get("encrypted_sha256"),
            },
        },
    }


@router.get("/projects")
def product_projects():
    """Return all registered projects in P3 with their latest config revision and live GitLab branch status."""
    projects = _db_query(
        """
        SELECT p.id, p.gitlab_project_id, p.path, p.label,
               h.version AS config_version,
               r.config AS current_config,
               r.actor_name AS updated_by,
               r.reason AS update_reason,
               r.created_at AS updated_at
        FROM projects p
        LEFT JOIN project_config_heads h ON h.project_id = p.id
        LEFT JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        ORDER BY p.id
        """
    )
    for proj in projects:
        gpid = proj.get("gitlab_project_id")
        cfg = proj.get("current_config") or {}
        branch = cfg.get("default_branch") or ("master" if gpid == 4 else "main")
        proj["default_branch"] = branch
        try:
            b_info = _gitlab_get(f"/api/v4/projects/{gpid}/repository/branches/{urllib.parse.quote(branch, safe='')}")
            proj["gitlab_head_sha"] = b_info.get("commit", {}).get("id")
            proj["gitlab_head_title"] = b_info.get("commit", {}).get("title")
            proj["gitlab_head_date"] = b_info.get("commit", {}).get("committed_date")
        except Exception:
            proj["gitlab_head_sha"] = None
    return {"projects": projects}


@router.get("/tasks")
def product_tasks(project_id: int | None = Query(default=None)):
    """Return tasks across all projects (or filtered by project_id) with linked execution & external action info."""
    where_clause = f"WHERE t.project_id = {int(project_id)}" if project_id is not None else ""
    rows = _db_query(
        f"""
        SELECT t.id, t.project_id, p.path AS project_path, p.label AS project_label,
               t.creator_id, t.creator_name, t.title, t.description, t.state,
               t.source, t.base_sha, t.version, t.execution_id, t.created_at, t.updated_at,
               t.policy
        FROM tasks t
        JOIN projects p ON p.id = t.project_id
        {where_clause}
        ORDER BY t.created_at DESC
        LIMIT 100
        """
    )
    actions = _db_query(
        """
        SELECT id AS request_id, task_id, execution_id, project_id, kind AS action_kind, phase AS state,
               result->>'branch' AS source_branch, result->>'target' AS target_branch,
               base_sha, head_sha, patch_digest, (result->>'iid')::integer AS mr_iid,
               result->>'url' AS mr_url, created_at, updated_at
        FROM external_actions
        ORDER BY created_at DESC
        """
    )
    links = _db_query(
        """
        SELECT l.parent_id AS intake_task_id, l.task_id, t.project_id, l.created_at
        FROM intake_execution_links l JOIN tasks t ON t.id=l.task_id
        """
    )
    return {
        "tasks": rows,
        "external_actions": actions,
        "intake_links": links,
    }


@router.get("/tasks/{task_id}/detail")
def product_task_detail(task_id: UUID, request: Request):
    """Return full task timeline, executions, external actions, and live GitLab MR & commit diff."""
    tid = str(task_id)
    tasks = _db_query(
        f"""
        SELECT t.*, p.path AS project_path, p.label AS project_label, p.gitlab_project_id
        FROM tasks t
        JOIN projects p ON p.id = t.project_id
        WHERE t.id = '{tid}'
        """
    )
    if not tasks:
        raise HTTPException(404, "任务不存在")
    task = tasks[0]

    # Check if this is a parent intake task linked to an execution child task
    links = _db_query(
        f"SELECT *, parent_id AS intake_task_id FROM intake_execution_links WHERE parent_id = '{tid}' OR task_id = '{tid}'"
    )
    related_ids = {tid}
    for lnk in links:
        related_ids.add(str(lnk["intake_task_id"]))
        related_ids.add(str(lnk["task_id"]))
    id_list_sql = ",".join(f"'{x}'" for x in related_ids)

    events = _db_query(f"SELECT * FROM task_events WHERE task_id IN ({id_list_sql}) ORDER BY created_at, id")
    executions = _db_query(f"SELECT * FROM executions WHERE task_id IN ({id_list_sql}) ORDER BY started_at")
    actions = _db_query(f"""SELECT *, (result->>'iid')::integer AS mr_iid, result->>'url' AS mr_url
        FROM external_actions WHERE task_id IN ({id_list_sql}) ORDER BY created_at""")

    gitlab_mr = None
    gitlab_diffs = []
    gitlab_notes = []
    gpid = task.get("gitlab_project_id")
    if actions and gpid:
        act = actions[0]
        mr_iid = act.get("mr_iid")
        head_sha = act.get("head_sha")
        if mr_iid:
            try:
                gitlab_mr = _gitlab_get(f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}")
            except Exception:
                pass
            try:
                raw_notes = _gitlab_get(f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes?per_page=20&sort=desc")
                if isinstance(raw_notes, list):
                    gitlab_notes = [
                        {
                            "id": n.get("id"),
                            "author": (n.get("author") or {}).get("username") or (n.get("author") or {}).get("name") or "unknown",
                            "body": n.get("body") or "",
                            "system": bool(n.get("system")),
                            "created_at": n.get("created_at"),
                        }
                        for n in raw_notes
                    ]
            except Exception:
                pass
        if head_sha:
            try:
                gitlab_diffs = _gitlab_get(f"/api/v4/projects/{gpid}/repository/commits/{head_sha}/diff")
            except Exception:
                pass

    from .module_router import resolve_mr_assignment
    proj_cfg_rows = _db_query(
        f"SELECT r.config FROM project_config_heads h "
        f"JOIN project_config_revisions r ON r.project_id = h.project_id AND r.version = h.version "
        f"WHERE h.project_id = {int(task['project_id'])}"
    )
    live_modules = (proj_cfg_rows[0].get("config") or {}).get("modules") if proj_cfg_rows else (task.get("policy") or {}).get("modules", [])
    diff_paths = [
        f.get("new_path") or f.get("old_path")
        for f in (gitlab_diffs or [])
        if isinstance(f, dict) and (f.get("new_path") or f.get("old_path"))
    ]
    task_policy = task.get("policy") or {}
    is_reporter = task_policy.get("reporter_role") in ("reporter", "group_reporter")
    reporter_label = str(task_policy.get("reporter_label") or "").strip()
    task_actor = (
        {"id": task.get("creator_id"), "username": task.get("creator_name")}
        if task.get("creator_id") else None
    )
    routing_preview = resolve_mr_assignment(
        live_modules or [],
        changed_paths=diff_paths,
        title=task.get("title") or "",
        description=task.get("description") or "",
        actor=task_actor,
        actor_is_reporter=is_reporter,
        reporter_label=reporter_label,
    )

    reviewer_permissions = {
        "connected": False,
        "access_level": 0,
        "role_label": "",
        "can_comment": False,
        "can_approve": False,
        "can_merge": False,
        "can_close": False,
        "can_assign": False,
    }
    sess = _current_gitlab_session(request)
    if sess and gpid:
        reviewer_permissions["connected"] = True
        u = sess.get("user") or {}
        level = 0
        if u.get("is_admin"):
            level = 50
        else:
            try:
                m_st, member = _gitlab_user_api(
                    "GET", f"/api/v4/projects/{gpid}/members/all/{u['id']}", sess["access_token"]
                )
                if m_st == 200 and isinstance(member, dict):
                    level = int(member.get("access_level") or 0)
            except Exception:
                level = 0
        role_names = {10: "Guest", 20: "Reporter", 30: "Developer", 40: "Maintainer", 50: "Owner"}
        reviewer_permissions.update({
            "access_level": level,
            "role_label": f"{role_names.get(level, '成员')} ({level})" if level else "非本项目成员",
            "can_comment": level >= 30,
            "can_approve": level >= 40,
            "can_merge": level >= 40,
            "can_close": level >= 40,
            "can_assign": level >= 40,
        })

    return {
        "task": task,
        "links": links,
        "events": events,
        "executions": executions,
        "external_actions": actions,
        "gitlab_mr": gitlab_mr,
        "gitlab_diffs": gitlab_diffs,
        "gitlab_notes": gitlab_notes,
        "routing_preview": routing_preview,
        "reviewer_permissions": reviewer_permissions,
    }


class WebTaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=8000)
    auto_repair: bool = True


@router.post("/tasks/create")
def product_create_task(body: WebTaskCreateRequest):
    """Create a task or generate the canonical Feishu intake command for one-click submission."""
    projs = _db_query(f"SELECT id, gitlab_project_id, path, label FROM projects WHERE id = {int(body.project_id)}")
    if not projs:
        raise HTTPException(404, "项目不存在")
    proj = projs[0]
    prefix = "[FDE-AUTO] " if body.auto_repair and not body.title.startswith("[FDE-AUTO]") else ""
    full_title = f"{prefix}{proj['path']} {body.title.strip()}"
    feishu_cmd = f"FDE 创建缺陷 {full_title}\n仓库：{proj['path']}\n{body.description.strip()}".strip()
    return {
        "ok": True,
        "project": proj,
        "feishu_command": feishu_cmd,
        "note": "可复制该指令在飞书群 @bot2 发送以触发完整飞书身份签名与自动领单链路。",
    }


class WebProjectRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gitlab_project_id: int = Field(ge=1)
    repository: str = Field(min_length=3, max_length=200)
    default_branch: str = Field(default="main", min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=80)
    command: list[str] = Field(default_factory=lambda: ["npm", "run", "build"])
    allowed_paths: list[str] = Field(default_factory=lambda: ["src/", "vite.config.ts"])
    model_paths: list[str] = Field(default_factory=lambda: ["src/", "vite.config.ts"])
    timeout_seconds: int = Field(default=180, ge=30, le=600)
    owner_id: int = Field(default=34, ge=1)
    reviewer_id: int = Field(default=1, ge=1)
    test_image_digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    reason: str = Field(default="通过 FDE Web 产品总控台登记项目", min_length=1, max_length=240)
    apply: bool = False
    # FR-009: One-click onboarding extensions
    publication_token: str = Field(default="", max_length=240)
    enable_immediately: bool = False
    app_group_id: int | None = Field(default=None, ge=1)
    test_jenkins_job: str = Field(default="", max_length=120)
    test_preview_url: str = Field(default="", max_length=300)
    enabled_skill_ids: list[str] = Field(default_factory=list, max_length=30)


def _humanize_registration_error(exc: Exception) -> str:
    msg = str(exc or "").strip()
    lower = msg.casefold()
    if "path" in lower or "scope" in lower or "protected" in lower and "branch" not in lower:
        return f"白名单目录/文件格式不合规（不能填根目录 / 或敏感系统文件，请填具体子目录如 src/ 或文件名如 server.py）：{msg}"
    if "branch" in lower:
        return f"默认分支校验未通过（请确认分支名正确、已有至少 1 次提交且已在 GitLab 开启分支保护）：{msg}"
    if "already exists" in lower:
        return "该项目已登记过，请直接点击上方项目卡片的「编辑边界」按钮修改白名单或测试命令"
    if "membership" in lower or "human" in lower:
        return f"成员权限核验未通过（Owner 须为活跃 Developer 30+，Reviewer 须为活跃 Maintainer 40+，且不能是机器人账号）：{msg}"
    if "command" in lower:
        return f"测试命令不合规（禁止直接调用 sh/bash 等 Shell）：{msg}"
    return f"项目登记校验未通过：{msg or '请核对项目、受保护分支、成员权限及测试配置'}"


class ProjectBoundaryUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=80)
    default_branch: str = Field(default="main", min_length=1, max_length=120)
    allowed_paths: list[str] = Field(min_length=1, max_length=20)
    command: list[str] = Field(min_length=1, max_length=32)
    owner_id: int | None = Field(default=None, ge=1)
    reviewer_id: int | None = Field(default=None, ge=1)
    test_image_digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    test_jenkins_job: str | None = Field(default=None, max_length=120)
    prod_jenkins_job: str | None = Field(default=None, max_length=120)
    test_preview_url: str | None = Field(default=None, max_length=300)
    prod_preview_url: str | None = Field(default=None, max_length=300)
    reason: str = Field(default="通过管理后台更新项目边界与测试配置", min_length=1, max_length=240)


class ProjectToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    reason: str = Field(default="通过管理后台切换项目飞书收单与自动执行状态", min_length=1, max_length=240)


@router.post("/projects/{project_id}/toggle")
def product_toggle_project(project_id: int, body: ProjectToggleRequest):
    """Enable or disable Feishu intake & auto-repair eligibility for a registered project."""
    rows = _db_query(
        f"""
        SELECT p.id, p.label, h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目不存在")
    proj = rows[0]
    old_ver = int(proj["config_version"])
    new_ver = old_ver + 1
    current_cfg = dict(proj.get("current_config") or {})
    new_config = {
        **current_cfg,
        "enabled": bool(body.enabled),
        "mode": "feishu-intake-enabled" if body.enabled else "registered-execution-disabled",
    }
    reason = body.reason.strip()
    audit_payload = {"version": new_ver, "enabled": bool(body.enabled), "reason": reason}

    if product_runtime.enabled():
        from psycopg.types.json import Jsonb
        with _product_db("control") as conn:
            conn.execute(
                "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                "VALUES(%s,%s,%s,0,'fde-console-admin',%s)",
                (int(project_id), new_ver, Jsonb(new_config), reason),
            )
            conn.execute(
                "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                (new_ver, int(project_id)),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) "
                "VALUES(0,'fde-console-admin',%s,'console.project.toggle','ok',%s)",
                (int(project_id), Jsonb(audit_payload)),
            )
    else:
        tag = f"fde_{secrets.token_hex(8)}"
        sql_text = (
            "BEGIN;\n"
            "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) VALUES ("
            f"{int(project_id)}, {new_ver}, ${tag}${json.dumps(new_config, ensure_ascii=False)}${tag}$::jsonb, "
            f"0, 'fde-console-admin', ${tag}${reason}${tag}$);\n"
            f"UPDATE project_config_heads SET version={new_ver} WHERE project_id={int(project_id)};\n"
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES ("
            f"0, 'fde-console-admin', {int(project_id)}, 'console.project.toggle', 'ok', "
            f"${tag}${json.dumps(audit_payload, ensure_ascii=False)}${tag}$::jsonb);\n"
            "COMMIT;\n"
        )
        proc = subprocess.run(
            ["docker", "exec", "-i", "fde-p3-preview-db", "psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "fde_control"],
            input=sql_text, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        if proc.returncode != 0:
            raise HTTPException(500, f"切换项目状态失败: {proc.stderr.strip()}")

    state_txt = "已启用飞书收单与自动执行" if body.enabled else "已停用（仅保留配置，不接收新任务）"
    return {
        "ok": True,
        "project_id": project_id,
        "enabled": bool(body.enabled),
        "version": new_ver,
        "message": f"项目「{proj['label']}」{state_txt}（版本 v{new_ver}）",
    }


class ProjectResetDevRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="管理员通过项目管理一键重置 dev 对齐 main 基线", max_length=240)


@router.post("/projects/{project_id}/reset-dev")
def product_reset_project_dev(project_id: int, body: ProjectResetDevRequest, request: Request):
    """Admin-only maintenance action: reset a project's `dev` branch back to its protected default branch (`main`)."""
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        res = requirement_engine.reset_project_dev_to_main(project_id, actor_name=str(actor), reason=body.reason)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except Exception as exc:
        raise HTTPException(409, str(exc)) from None
    return {**res, "message": f"项目「{res['project_label']}」的 dev 分支已重置对齐 main ({res['main_sha'][:8]})"}


@router.put("/projects/{project_id}")
def product_update_project(project_id: int, body: ProjectBoundaryUpdateRequest):
    """Update an already-registered project's allowed paths, test command, branch, label, or test image."""
    from .project_catalog import spec as validate_project_spec

    rows = _db_query(
        f"""
        SELECT p.id, p.gitlab_project_id, p.path, p.label,
               h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目不存在")
    proj = rows[0]
    old_ver = int(proj["config_version"])
    new_ver = old_ver + 1
    current_cfg = dict(proj.get("current_config") or {})
    cleaned_paths = [p.strip() for p in body.allowed_paths if p and p.strip()]
    cleaned_cmd = [c.strip() for c in body.command if c and c.strip()]
    if not cleaned_paths:
        raise HTTPException(422, "请至少配置 1 个允许 AI 修改的目录或文件名")
    if not cleaned_cmd:
        raise HTTPException(422, "测试/构建命令不能为空")

    candidate_cfg = {
        **current_cfg,
        "gitlab_project_id": int(proj["gitlab_project_id"]),
        "repository": proj["path"],
        "default_branch": body.default_branch.strip(),
        "allowed_paths": cleaned_paths,
        "model_paths": cleaned_paths,
        "command": cleaned_cmd,
    }
    if "test_command" in candidate_cfg:
        candidate_cfg["test_command"] = cleaned_cmd
    if body.test_image_digest:
        candidate_cfg["image_digest"] = body.test_image_digest
    if body.test_jenkins_job is not None:
        j_test = body.test_jenkins_job.strip()
        if j_test and any(ch in j_test for ch in " \t\r\n?#"):
            raise HTTPException(422, "测试环境 Jenkins Job 名称不能包含空格、换行或 ? # 字符")
        candidate_cfg["test_jenkins_job"] = j_test
    if body.prod_jenkins_job is not None:
        j_prod = body.prod_jenkins_job.strip()
        if j_prod and any(ch in j_prod for ch in " \t\r\n?#"):
            raise HTTPException(422, "生产环境 Jenkins Job 名称不能包含空格、换行或 ? # 字符")
        candidate_cfg["prod_jenkins_job"] = j_prod
    if body.test_preview_url is not None:
        p_url = body.test_preview_url.strip()
        if p_url and not (p_url.startswith("http://") or p_url.startswith("https://")):
            raise HTTPException(422, "测试环境预览地址须以 http:// 或 https:// 开头")
        candidate_cfg["test_preview_url"] = p_url
    if body.prod_preview_url is not None:
        pp_url = body.prod_preview_url.strip()
        if pp_url and not (pp_url.startswith("http://") or pp_url.startswith("https://")):
            raise HTTPException(422, "正式环境访问地址须以 http:// 或 https:// 开头")
        candidate_cfg["prod_preview_url"] = pp_url

    try:
        normalized_spec = validate_project_spec(candidate_cfg)
    except Exception as exc:
        raise HTTPException(422, _humanize_registration_error(exc)) from None

    # Best-effort live GitLab verification of default branch & optional default owner/reviewer
    gpid = int(proj["gitlab_project_id"])
    branch_enc = urllib.parse.quote(body.default_branch.strip(), safe="")
    try:
        gl_branch = _gitlab_get(f"/api/v4/projects/{gpid}/repository/branches/{branch_enc}")
        if gl_branch.get("protected") is not True:
            raise HTTPException(422, f"默认分支 {body.default_branch.strip()} 未在 GitLab 开启分支保护，请先开启后再保存")
    except HTTPException:
        raise
    except Exception:
        pass

    new_owner_obj = None
    new_reviewer_obj = None
    if body.owner_id is not None:
        try:
            m = _gitlab_get(f"/api/v4/projects/{gpid}/members/all/{int(body.owner_id)}")
            if int(m.get("access_level") or 0) < 30 or m.get("state") != "active":
                raise HTTPException(422, f"默认负责人 UID {body.owner_id} 不是该项目的活跃 Developer (30+) 成员")
            new_owner_obj = {"id": int(m["id"]), "username": m["username"]}
        except HTTPException:
            raise
        except Exception:
            new_owner_obj = {"id": int(body.owner_id), "username": ""}
    if body.reviewer_id is not None:
        try:
            m = _gitlab_get(f"/api/v4/projects/{gpid}/members/all/{int(body.reviewer_id)}")
            if int(m.get("access_level") or 0) < 40 or m.get("state") != "active":
                raise HTTPException(422, f"默认审核人 UID {body.reviewer_id} 不是该项目的活跃 Maintainer (40+) 成员")
            new_reviewer_obj = {"id": int(m["id"]), "username": m["username"]}
        except HTTPException:
            raise
        except Exception:
            new_reviewer_obj = {"id": int(body.reviewer_id), "username": ""}

    new_config = {
        **candidate_cfg,
        "allowed_paths": list(normalized_spec["allowed_paths"]),
        "model_paths": list(normalized_spec["model_paths"]),
        "command": list(normalized_spec["command"]),
    }
    if "test_command" in new_config:
        new_config["test_command"] = list(normalized_spec["command"])

    # Sync default module owner/reviewer if explicitly updated
    if (new_owner_obj or new_reviewer_obj) and isinstance(new_config.get("modules"), list) and new_config["modules"]:
        updated_mods = []
        for idx, mod in enumerate(new_config["modules"]):
            m_copy = dict(mod)
            if m_copy.get("is_default") or m_copy.get("key") == "default" or (idx == 0 and len(new_config["modules"]) == 1):
                if new_owner_obj:
                    m_copy["owner"] = {**(m_copy.get("owner") or {}), **new_owner_obj}
                if new_reviewer_obj:
                    m_copy["reviewer"] = {**(m_copy.get("reviewer") or {}), **new_reviewer_obj}
            updated_mods.append(m_copy)
        new_config["modules"] = updated_mods

    label = body.label.strip()
    reason = body.reason.strip()
    audit_payload = {
        "version": new_ver,
        "label": label,
        "default_branch": new_config["default_branch"],
        "allowed_paths": new_config["allowed_paths"],
        "command": new_config["command"],
        "test_jenkins_job": new_config.get("test_jenkins_job") or "",
        "prod_jenkins_job": new_config.get("prod_jenkins_job") or "",
        "test_preview_url": new_config.get("test_preview_url") or "",
        "prod_preview_url": new_config.get("prod_preview_url") or "",
        "reason": reason,
    }

    if product_runtime.enabled():
        from psycopg.types.json import Jsonb
        with _product_db("control") as conn:
            conn.execute("UPDATE projects SET label=%s WHERE id=%s", (label, int(project_id)))
            conn.execute(
                "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                "VALUES(%s,%s,%s,0,'fde-console-admin',%s)",
                (int(project_id), new_ver, Jsonb(new_config), reason),
            )
            conn.execute(
                "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                (new_ver, int(project_id)),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) "
                "VALUES(0,'fde-console-admin',%s,'console.project.update','ok',%s)",
                (int(project_id), Jsonb(audit_payload)),
            )
    else:
        tag = f"fde_{secrets.token_hex(8)}"
        sql_text = (
            "BEGIN;\n"
            f"UPDATE projects SET label=${tag}${label}${tag}$ WHERE id={int(project_id)};\n"
            "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) VALUES ("
            f"{int(project_id)}, {new_ver}, ${tag}${json.dumps(new_config, ensure_ascii=False)}${tag}$::jsonb, "
            f"0, 'fde-console-admin', ${tag}${reason}${tag}$);\n"
            f"UPDATE project_config_heads SET version={new_ver} WHERE project_id={int(project_id)};\n"
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES ("
            f"0, 'fde-console-admin', {int(project_id)}, 'console.project.update', 'ok', "
            f"${tag}${json.dumps(audit_payload, ensure_ascii=False)}${tag}$::jsonb);\n"
            "COMMIT;\n"
        )
        proc = subprocess.run(
            ["docker", "exec", "-i", "fde-p3-preview-db", "psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "fde_control"],
            input=sql_text, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        if proc.returncode != 0:
            raise HTTPException(500, f"更新项目配置失败: {proc.stderr.strip()}")

    return {
        "ok": True,
        "project_id": project_id,
        "version": new_ver,
        "label": label,
        "config": new_config,
        "message": f"项目「{label}」配置已更新（版本 v{new_ver}）",
    }


@router.get("/gitlab/discover")
def product_gitlab_discover():
    """FR-009: Discover accessible GitLab repositories and annotate existing FDE registrations."""
    try:
        gl_projects = _gitlab_get("/api/v4/projects?membership=true&archived=false&per_page=50&order_by=last_activity_at")
    except Exception as exc:
        raise HTTPException(503, f"读取 GitLab 仓库列表失败: {exc}") from None
    existing_rows = _db_query("SELECT id, gitlab_project_id, path, label FROM projects")
    by_gpid = {int(r["gitlab_project_id"]): r for r in existing_rows}
    items = []
    for gp in (gl_projects if isinstance(gl_projects, list) else []):
        gpid = gp.get("id")
        if not isinstance(gpid, int):
            continue
        reg = by_gpid.get(gpid)
        items.append({
            "id": gpid,
            "name": str(gp.get("name") or ""),
            "path_with_namespace": str(gp.get("path_with_namespace") or ""),
            "default_branch": str(gp.get("default_branch") or "main"),
            "description": str(gp.get("description") or ""),
            "last_activity_at": str(gp.get("last_activity_at") or ""),
            "already_registered": reg is not None,
            "fde_project_id": int(reg["id"]) if reg else None,
            "fde_label": str(reg["label"]) if reg else "",
        })
    return {"items": items, "total": len(items)}


@router.get("/gitlab/inspect/{gitlab_project_id}")
def product_gitlab_inspect(gitlab_project_id: int):
    """FR-009: Inspect a GitLab project to auto-detect stack, allowed_paths, command, members, and default digest."""
    from . import project_onboarding

    try:
        gp = _gitlab_get(f"/api/v4/projects/{int(gitlab_project_id)}")
    except Exception as exc:
        raise HTTPException(422, f"无法访问 GitLab 项目 #{gitlab_project_id}: {exc}") from None

    repo_path = str(gp.get("path_with_namespace") or "")
    default_branch = str(gp.get("default_branch") or "main")
    branch_enc = urllib.parse.quote(default_branch, safe="")

    branch_protected = False
    head_sha = ""
    try:
        br = _gitlab_get(f"/api/v4/projects/{int(gitlab_project_id)}/repository/branches/{branch_enc}")
        branch_protected = br.get("protected") is True
        head_sha = str((br.get("commit") or {}).get("id") or "")
    except Exception:
        pass

    tree_entries: list[dict] = []
    try:
        tree_raw = _gitlab_get(f"/api/v4/projects/{int(gitlab_project_id)}/repository/tree?ref={branch_enc}&per_page=100")
        if isinstance(tree_raw, list):
            tree_entries = tree_raw
    except Exception:
        pass

    detected = project_onboarding.detect_repo_stack(tree_entries, repo_path=repo_path)

    members: list[dict] = []
    try:
        raw_members = _gitlab_get(f"/api/v4/projects/{int(gitlab_project_id)}/members/all?per_page=50")
        seen_uids: set[int] = set()
        for m in (raw_members if isinstance(raw_members, list) else []):
            uid = m.get("id")
            uname = str(m.get("username") or "")
            level = int(m.get("access_level") or 0)
            if (
                not isinstance(uid, int)
                or uid in seen_uids
                or m.get("state") != "active"
                or m.get("bot") is True
                or uname.startswith("project_")
                or uname.casefold() in ("fde-bot", "fde-ci")
                or level < 30
            ):
                continue
            seen_uids.add(uid)
            members.append({
                "id": uid,
                "username": uname,
                "name": str(m.get("name") or uname),
                "access_level": level,
                "role_label": "Owner" if level >= 50 else ("Maintainer" if level >= 40 else "Developer"),
            })
    except Exception:
        pass

    maintainers = [m for m in members if m["access_level"] >= 40]
    developers = [m for m in members if m["access_level"] >= 30]
    non_maint_devs = [m for m in developers if m["access_level"] == 30]
    rec_owner = (non_maint_devs[0]["id"] if non_maint_devs else (developers[0]["id"] if developers else None))
    rec_reviewer = maintainers[0]["id"] if maintainers else None

    has_broker_token = False
    if product_runtime.enabled():
        bpath = Path("/etc/fde/broker/runtime.json")
        if bpath.is_file():
            try:
                bcfg = json.loads(bpath.read_text(encoding="utf-8"))
                p_entry = (bcfg.get("projects") or {}).get(str(int(gitlab_project_id))) or {}
                has_broker_token = bool(str(p_entry.get("publication_token") or "").strip())
            except Exception:
                pass

    existing_rows = _db_query(
        f"SELECT id, label FROM projects WHERE gitlab_project_id = {int(gitlab_project_id)}"
    )
    return {
        "ok": True,
        "gitlab_project_id": int(gitlab_project_id),
        "repository": repo_path,
        "name": str(gp.get("name") or repo_path.split("/")[-1]),
        "default_branch": default_branch,
        "branch_protected": branch_protected,
        "head_sha": head_sha,
        "already_registered": bool(existing_rows),
        "fde_project_id": int(existing_rows[0]["id"]) if existing_rows else None,
        "detected": detected,
        "default_image_digest": project_onboarding.default_sandbox_image_digest(),
        "members": members,
        "recommended_owner_id": rec_owner,
        "recommended_reviewer_id": rec_reviewer,
        "has_broker_token": has_broker_token,
    }


@router.post("/projects/register")
def product_register_project(body: WebProjectRegistrationRequest, request: Request):
    """Run read-only preflight or apply new project registration directly from the Web UI (with FR-009 one-click onboarding)."""
    from . import project_onboarding

    work_slug = body.repository.replace("/", "-")
    resolved_digest = body.test_image_digest or project_onboarding.default_sandbox_image_digest()
    reg_payload = {
        "gitlab_project_id": body.gitlab_project_id,
        "repository": body.repository,
        "default_branch": body.default_branch,
        "work_dir": f"/var/lib/fde-agent/workspaces/{work_slug}",
        "command": body.command,
        "allowed_paths": body.allowed_paths,
        "model_paths": body.model_paths,
        "worker_id": "resident-portable-worker-1",
        "image_digest": resolved_digest,
        "timeout_seconds": body.timeout_seconds,
        "owner_id": body.owner_id,
        "reviewer_id": body.reviewer_id,
        "label": body.label,
        "reason": body.reason,
    }

    if product_runtime.enabled():
        from psycopg import Error
        from psycopg.types.json import Jsonb
        from .project_registration import Registration, register

        reg_payload.update(worker_id="resident-worker", image_digest=resolved_digest)
        try:
            config = Registration.model_validate_json(json.dumps(reg_payload))
            with _product_db("control") as conn:
                res = register(conn, config, _gitlab_get, apply=body.apply, expected_database="fde_control")
        except (Error, ValueError) as exc:
            raise HTTPException(422, _humanize_registration_error(exc)) from exc
        except Exception as exc:
            raise HTTPException(503, f"GitLab 或项目登记服务暂不可用: {exc}") from exc

        if not body.apply:
            res["resolved_image_digest"] = resolved_digest
            return res

        project_id = int(res.get("project_id") or 0)
        actor = str(getattr(request.state, "console_user", None) or "fde-console-admin")

        # FR-009 Step A: Optional Broker publication_token onboarding
        broker_token_saved = False
        broker_token_note = ""
        pub_tok = body.publication_token.strip()
        if pub_tok:
            try:
                import httpx
                settings = _load_system_settings()
                gl_base = settings["gitlab_internal_url"].rstrip("/")
                with httpx.Client(timeout=6.0, follow_redirects=False, trust_env=False) as client:
                    u_resp = client.get(f"{gl_base}/api/v4/user", headers={"PRIVATE-TOKEN": pub_tok})
                    if u_resp.status_code != 200:
                        raise ValueError(f"GitLab Token 鉴权失败 (HTTP {u_resp.status_code})")
                    u_obj = u_resp.json()
                    pub_uid = int(u_obj["id"])
                broker_token_saved = project_onboarding.upsert_broker_project_token(
                    gitlab_project_id=body.gitlab_project_id,
                    repository=body.repository,
                    default_branch=body.default_branch,
                    publication_token=pub_tok,
                    publication_user_id=pub_uid,
                    gitlab_internal_url=gl_base,
                )
                broker_token_note = f"已写入 Broker 写权限 Token（GitLab UID {pub_uid}）" if broker_token_saved else "未找到 broker/runtime.json"
            except Exception as exc:
                broker_token_note = f"Broker Token 写入跳过：{exc}"

        # FR-009 Step B: Optional immediate enable + Jenkins/Preview URL + recommended Skills + reusable catalog scan
        want_v2_patch = (
            body.enable_immediately
            or bool(body.test_jenkins_job.strip())
            or bool(body.test_preview_url.strip())
            or bool(body.enabled_skill_ids)
        )
        catalog_scanned_count = 0
        if project_id and want_v2_patch:
            from . import engineering_assets, requirement_engine
            rows = _db_query(
                f"""
                SELECT h.version AS config_version, r.config AS current_config
                FROM project_config_heads h
                JOIN project_config_revisions r ON r.project_id = h.project_id AND r.version = h.version
                WHERE h.project_id = {project_id}
                """
            )
            if rows:
                old_ver = int(rows[0]["config_version"])
                new_ver = old_ver + 1
                cfg = dict(rows[0].get("current_config") or {})
                if body.enable_immediately:
                    cfg["enabled"] = True
                    cfg["mode"] = "feishu-intake-enabled"
                if body.test_jenkins_job.strip():
                    cfg["test_jenkins_job"] = body.test_jenkins_job.strip()
                if body.test_preview_url.strip():
                    cfg["test_preview_url"] = body.test_preview_url.strip()

                scanned_catalog = []
                if body.enable_immediately:
                    try:
                        files = requirement_engine._gitlab_repo_files(
                            body.gitlab_project_id,
                            body.default_branch,
                            allowed_paths=list(cfg.get("allowed_paths") or []) or None,
                        )
                        scanned_catalog = engineering_assets.scan_reusable_catalog(files, source_tag="auto_scanned")
                        catalog_scanned_count = len(scanned_catalog)
                    except Exception:
                        scanned_catalog = []

                if body.enabled_skill_ids or scanned_catalog:
                    std_existing = engineering_assets.normalize_project_standards(cfg.get("engineering_standards"))
                    std_merged = engineering_assets.normalize_project_standards({
                        **std_existing,
                        "enabled_skill_ids": list(body.enabled_skill_ids) if body.enabled_skill_ids else std_existing["enabled_skill_ids"],
                        "reusable_catalog": scanned_catalog or std_existing["reusable_catalog"],
                        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    })
                    cfg["engineering_standards"] = std_merged

                with _product_db("control") as conn:
                    conn.execute(
                        "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                        "VALUES(%s,%s,%s,0,%s,%s)",
                        (project_id, new_ver, Jsonb(cfg), actor, "FR-009 一键接入向导：启用 v2、装配 Skill 与公共方法库"),
                    )
                    conn.execute(
                        "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                        (new_ver, project_id),
                    )
                    conn.execute(
                        "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) "
                        "VALUES(0,%s,%s,'console.project.onboard','ok',%s)",
                        (
                            actor,
                            project_id,
                            Jsonb({
                                "version": new_ver,
                                "enabled": bool(cfg.get("enabled")),
                                "broker_token_saved": broker_token_saved,
                                "catalog_scanned_count": catalog_scanned_count,
                                "app_group_id": body.app_group_id,
                            }),
                        ),
                    )
                res["config_version"] = new_ver
                res["execution_enabled"] = bool(cfg.get("enabled"))
                if body.enable_immediately:
                    res["status"] = "registered-enabled"

        # FR-009 Step C: Optional App Group binding
        app_group_bound = ""
        if project_id and body.app_group_id:
            try:
                from . import requirement_engine
                groups = requirement_engine.list_app_groups()
                target_grp = next((g for g in groups if int(g["id"]) == int(body.app_group_id)), None)
                if target_grp:
                    pids = [int(x) for x in (target_grp.get("project_ids") or [])]
                    if project_id not in pids:
                        pids.append(project_id)
                        requirement_engine.save_app_group(
                            group_id=int(target_grp["id"]),
                            code=str(target_grp["code"]),
                            name=str(target_grp["name"]),
                            description=str(target_grp.get("description") or ""),
                            feishu_chat_ids=list(target_grp.get("feishu_chat_ids") or []),
                            project_ids=pids,
                            enabled=bool(target_grp.get("enabled", True)),
                            actor_name=actor,
                        )
                    app_group_bound = f"{target_grp['name']} ({target_grp['code']})"
            except Exception:
                pass

        res["broker_token_saved"] = broker_token_saved
        res["broker_token_note"] = broker_token_note
        res["catalog_scanned_count"] = catalog_scanned_count
        res["app_group_bound"] = app_group_bound
        return res

    # Verify against live GitLab API first
    try:
        gl_proj = _gitlab_get(f"/api/v4/projects/{body.gitlab_project_id}")
        branch_enc = urllib.parse.quote(body.default_branch, safe="")
        gl_branch = _gitlab_get(f"/api/v4/projects/{body.gitlab_project_id}/repository/branches/{branch_enc}")
    except Exception as exc:
        raise HTTPException(422, f"GitLab 项目或分支核验失败: {exc}") from None

    if gl_proj.get("path_with_namespace") != body.repository:
        raise HTTPException(
            422,
            f"GitLab 项目 ID {body.gitlab_project_id} 的实际路径为 {gl_proj.get('path_with_namespace')}，与输入的 {body.repository} 不一致",
        )

    return {
        "status": "preflight-verified",
        "gitlab_verified": {
            "id": gl_proj.get("id"),
            "path_with_namespace": gl_proj.get("path_with_namespace"),
            "default_branch": gl_proj.get("default_branch"),
            "branch_protected": gl_branch.get("protected"),
            "head_sha": (gl_branch.get("commit") or {}).get("id"),
        },
        "registration_spec": reg_payload,
        "ssh_isolation_plan": {
            "worker_read_key": f"secrets/project_{body.gitlab_project_id}_worker_read",
            "supervisor_read_key": f"secrets/project_{body.gitlab_project_id}_supervisor_read",
            "broker_write_key": f"secrets/project_{body.gitlab_project_id}_broker_write",
        },
    }


class PipelineActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: str = Field(pattern=r"^(merged_review|release_readiness|jenkins_build|release_verify|patrol_check)$")
    parent_id: str = "b3eec5b2-fe0b-4c4b-9988-d98103638414"
    request_id: str = "3f67a36e-c246-4652-bbaf-734e75da3c19"
    environment: str = "vue-preview"


@router.post("/pipeline/run")
def product_run_pipeline_step(body: PipelineActionRequest):
    """Execute P5/P6/P8 verification and release steps directly from the Web UI without opening a terminal."""
    if product_runtime.enabled():
        if body.step == "patrol_check":
            return {"ok": True, "mode": "product-health", "output": json.dumps(_managed_overview(), ensure_ascii=False)}
        raise HTTPException(409, "本机产品部署尚未配置可移植的 P5/P6 审核和发布执行器")
    target_cfg = str(PLATFORM_DIR / "resident-portable" / "staging-targets" / "p4-vue-preview" / "target.json")
    env = {**os.environ}
    pwsh_dir = str(Path(PWSH_BIN).parent)
    env["PATH"] = f"{pwsh_dir};{env.get('PATH', '')}"

    if body.step == "merged_review":
        cmd = [
            PWSH_BIN, "-NoProfile", "-File", str(WORK_ROOT / "Read-FdeMergedReview.ps1"),
            "-ParentId", body.parent_id, "-RequestId", body.request_id,
        ]
    elif body.step == "release_readiness":
        cmd = [
            PWSH_BIN, "-NoProfile", "-File", str(WORK_ROOT / "Read-FdeStaticReleaseReadiness.ps1"),
            "-ParentId", body.parent_id, "-RequestId", body.request_id, "-Environment", body.environment,
        ]
    elif body.step == "jenkins_build":
        cmd = [
            PWSH_BIN, "-NoProfile", "-File", str(WORK_ROOT / "Run-FdeMergedStaticJenkinsBuild.ps1"),
            "-ParentId", body.parent_id, "-RequestId", body.request_id, "-Environment", body.environment,
        ]
    elif body.step == "release_verify":
        cmd = [
            PWSH_BIN, "-NoProfile", "-File", str(WORK_ROOT / "Run-FdeStaticRelease.ps1"),
            "-ParentId", body.parent_id, "-RequestId", body.request_id, "-TargetConfig", target_cfg,
        ]
    elif body.step == "patrol_check":
        feishu_img = subprocess.run(
            ["docker", "inspect", "--format", "{{.Image}}", "fde-feishu-intake"],
            capture_output=True, text=True, timeout=8
        ).stdout.strip()
        p7_img = subprocess.run(
            ["docker", "inspect", "--format", "{{.Image}}", "fde-p7-staging-knowledge-1"],
            capture_output=True, text=True, timeout=8
        ).stdout.strip()
        out_json = str(OUTPUTS_DIR / "p8-operations-web-console.json")
        out_prom = str(OUTPUTS_DIR / "p8-operations-web-console.prom")
        cmd = [
            PYTHON_BIN, str(WORK_ROOT / "check_fde_operations.py"),
            "--backup", str(PLATFORM_DIR / "p3" / "last-success.json"),
            "--platform-backup", str(PLATFORM_DIR.parent / "platform-last-success.json"),
            "--expected-revision", "a14b7d86d4d9849664e1d9a37c5e5efc1b08c306",
            "--worker-mode", "enabled",
            "--static-target", target_cfg,
            "--feishu-image", feishu_img,
            "--p7-image", p7_img,
            "--gitlab-browser-origin", os.getenv("FDE_GITLAB_PUBLIC_URL", "http://127.0.0.1:18081"),
            "--output", out_json,
            "--metrics", out_prom,
        ]
    else:
        raise HTTPException(400, "未知流水线步骤")

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, env=env)
    stdout = proc.stdout.strip()
    parsed = None
    if stdout:
        try:
            parsed = json.loads(stdout)
        except Exception:
            for line in reversed(stdout.splitlines()):
                try:
                    parsed = json.loads(line)
                    break
                except Exception:
                    pass
    return {
        "step": body.step,
        "exit_code": proc.returncode,
        "result": parsed,
        "raw_stdout": stdout[-4000:] if stdout else "",
        "raw_stderr": proc.stderr.strip()[-2000:] if proc.stderr else "",
    }


@router.get("/knowledge")
def product_knowledge_status():
    """Return VMware Feishu AGENTS.md context sync status and P7 knowledge service status."""
    if product_runtime.enabled():
        p7 = _http_probe("http://fde-p7-knowledge:18107/health", host="localhost")
        return {"p7_healthy": p7["ok"], "p7_health": p7, "feishu_context_sync": {}, "agents_md_content": ""}
    p7_health = _http_probe("http://127.0.0.1:18107/health")
    auto_sync_receipt = {}
    receipt_file = OUTPUTS_DIR / "feishu-project-context-auto-sync-2026-11-30.json"
    if receipt_file.is_file():
        try:
            auto_sync_receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    ssh_key = Path.home() / ".ssh" / "id_ed25519"
    ssh_target = os.getenv("FDE_LEGACY_SSH_TARGET", "").strip()
    vm_state = None
    agents_preview = ""
    if ssh_key.is_file() and ssh_target:
        try:
            proc = subprocess.run(
                [
                    "ssh", "-i", str(ssh_key), "-o", "ConnectTimeout=4", "-o", "BatchMode=yes",
                    ssh_target,
                    "sudo -n cat /var/lib/fde-agent/projects/.context-sync-state.json && echo '===AGENTS_SPLIT===' && sudo -n head -c 6000 /var/lib/fde-agent/projects/fde-pilot/AGENTS.md",
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if proc.returncode == 0 and "===AGENTS_SPLIT===" in proc.stdout:
                left, right = proc.stdout.split("===AGENTS_SPLIT===", 1)
                vm_state = json.loads(left.strip())
                agents_preview = right.strip()
        except Exception:
            pass

    return {
        "p7_service": p7_health,
        "feishu_context_sync": vm_state or auto_sync_receipt,
        "agents_md_preview": agents_preview,
    }


@router.post("/knowledge/sync")
def product_trigger_knowledge_sync():
    if product_runtime.enabled():
        raise HTTPException(409, "当前部署未登记飞书项目上下文同步器")
    """Trigger immediate GitLab -> VMware Feishu AGENTS.md synchronization from the Web UI."""
    ssh_key = Path.home() / ".ssh" / "id_ed25519"
    ssh_target = os.getenv("FDE_LEGACY_SSH_TARGET", "").strip()
    if not ssh_target:
        raise HTTPException(409, "未配置 FDE_LEGACY_SSH_TARGET，当前部署不启用旧版 SSH 同步器")
    proc = subprocess.run(
        [
            "ssh", "-i", str(ssh_key), "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
            ssh_target,
            "sudo -n /usr/local/libexec/fde-project-context-sync --force",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if proc.returncode != 0:
        raise HTTPException(503, f"同步执行失败: {proc.stderr.strip() or proc.stdout.strip()}")
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        data = {"raw": proc.stdout.strip()}
    return {"ok": True, "sync_result": data}


@router.get("/audit")
def product_audit_logs(
    project_id: int | None = Query(default=None),
    result: str | None = Query(default=None),
    limit: int = Query(default=60, ge=1, le=200),
):
    """Return audit logs across all projects for the Product Console Audit Ledger."""
    clauses = []
    if project_id is not None:
        clauses.append(f"COALESCE(t.project_id, a.project_id) = {int(project_id)}")
    if result in ("ok", "denied"):
        clauses.append(f"a.result = '{result}'")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = _db_query(
        f"""
        SELECT a.id, a.actor_id, a.actor_name, COALESCE(t.project_id, a.project_id) AS project_id,
               a.task_id, a.action, a.result, a.data, a.created_at
        FROM audit_logs a
        LEFT JOIN tasks t ON t.id = a.task_id
        {where_sql}
        ORDER BY a.id DESC
        LIMIT {int(limit)}
        """
    )
    return {"items": rows}


SETTINGS_FILE = Path(os.getenv("FDE_SYSTEM_SETTINGS_FILE", str(PROJECT_ROOT / "deploy-product" / "secrets" / "system-settings.json")))


class SystemSettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gitlab_public_url: str = Field(default="http://127.0.0.1:18081", min_length=5, max_length=240)
    gitlab_internal_url: str = Field(default="http://127.0.0.1:8081", min_length=5, max_length=240)
    gitlab_read_token: str = Field(default="", max_length=240)
    gitlab_oauth_client_id: str = Field(default="", max_length=240)
    gitlab_oauth_client_secret: str = Field(default="", max_length=240)
    jenkins_url: str = Field(default="http://127.0.0.1:8080", min_length=5, max_length=240)
    jenkins_user: str = Field(default="", max_length=120)
    jenkins_api_token: str = Field(default="", max_length=240)
    feishu_app_id: str = Field(default="", max_length=120)
    feishu_app_secret: str = Field(default="", max_length=240)
    feishu_allowed_chats: str = Field(default="", max_length=500)
    feishu_allowed_users: str = Field(default="", max_length=500)
    feishu_allow_all_chat_members: bool = False
    model_base_url: str = Field(default="https://api.openai.com/v1", min_length=5, max_length=240)
    model_name: str = Field(default="gpt-4o", min_length=1, max_length=120)
    model_reasoning_effort: str = Field(default="", max_length=40)
    model_api_style: str = Field(default="auto", max_length=32)
    model_api_key: str = Field(default="", max_length=240)
    fast_model_base_url: str = Field(default="", max_length=240)
    fast_model_name: str = Field(default="", max_length=120)
    fast_model_reasoning_effort: str = Field(default="low", max_length=40)
    fast_model_api_key: str = Field(default="", max_length=240)
    ai_semantic_routing_enabled: bool = True
    require_contract_approval: bool = False
    auto_rework_on_cross_repo_mismatch: bool = False
    max_ai_iterations: int = Field(default=5, ge=1, le=15)
    zentao_enabled: bool = False
    zentao_url: str = Field(default="", max_length=240)
    context_sync_interval_seconds: int = Field(default=60, ge=15, le=3600)
    feishu_runtime_json: str = Field(default="", max_length=32768)
    resident_runtime_json: str = Field(default="", max_length=65536)
    knowledge_projects_json: str = Field(default="", max_length=65536)
    feishu_intake_enabled: bool | None = None
    resident_enabled: bool | None = None
    resident_allow_any_bound_member: bool | None = None
    resident_creator_id: int | None = Field(default=None, ge=0)
    resident_creator_name: str | None = Field(default=None, max_length=120)
    knowledge_projects: dict | None = None


SECRET_SETTINGS = (
    "gitlab_read_token", "gitlab_oauth_client_secret", "jenkins_api_token",
    "feishu_app_secret", "model_api_key", "fast_model_api_key",
)


def _load_system_settings() -> dict:
    defaults = SystemSettingsModel().model_dump()
    if product_runtime.enabled():
        defaults.update(product_runtime.defaults())
        return {**defaults, **product_runtime.read_json(product_runtime.settings_path())}
    if SETTINGS_FILE.is_file():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            defaults.update({k: v for k, v in saved.items() if k in defaults})
        except Exception:
            pass
    return defaults


@router.get("/settings")
def product_get_settings():
    """Return environment-specific settings with secrets masked for the Web Configuration Center."""
    raw = _load_system_settings()
    masked = dict(raw)
    for helper_key in ("feishu_intake_enabled", "resident_enabled", "resident_allow_any_bound_member", "resident_creator_id", "resident_creator_name", "knowledge_projects"):
        masked.pop(helper_key, None)
    configured_secrets = {}
    for sf in SECRET_SETTINGS:
        has_val = bool(raw.get(sf)) or (sf == "gitlab_read_token" and bool(_load_broker_token()))
        configured_secrets[sf] = has_val
        masked[sf] = "********" if has_val else ""

    for jf in ("feishu_runtime_json", "resident_runtime_json", "knowledge_projects_json"):
        raw_j = str(raw.get(jf) or "").strip()
        if raw_j:
            try:
                masked[jf] = json.dumps(json.loads(raw_j), ensure_ascii=False, indent=2)
            except Exception:
                masked[jf] = raw_j
        else:
            masked[jf] = ""

    # Read generated public SSH keys so the user can copy them directly from the Web UI
    secret_dir = SETTINGS_FILE.parent
    if product_runtime.enabled():
        ssh_public_keys = product_runtime.public_keys()
    else:
        ssh_public_keys = {}
        for role in ("worker_git_identity", "supervisor_git_identity", "broker_git_identity"):
            pub_file = secret_dir / f"{role}.pub"
            if pub_file.is_file():
                ssh_public_keys[role] = pub_file.read_text(encoding="utf-8").strip()

    return {
        "settings": masked,
        "configured_secrets": configured_secrets,
        "ssh_public_keys": ssh_public_keys,
        "storage_path": str(product_runtime.settings_path() if product_runtime.enabled() else SETTINGS_FILE),
        "managed_product": product_runtime.enabled(),
        "structured_runtime": _extract_structured_runtime(raw),
    }


def _extract_structured_runtime(raw: dict) -> dict:
    """Expose safe, non-secret structured fields so the UI never requires raw JSON editing."""
    def _safe_obj(text: str) -> dict:
        try:
            obj = json.loads(text or "{}")
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    feishu_obj = _safe_obj(raw.get("feishu_runtime_json", ""))
    resident_obj = _safe_obj(raw.get("resident_runtime_json", ""))
    knowledge_obj = _safe_obj(raw.get("knowledge_projects_json", ""))
    gateway_resident = resident_obj.get("gateway", {}).get("resident", {}) if isinstance(resident_obj.get("gateway"), dict) else {}
    if not isinstance(gateway_resident, dict):
        gateway_resident = {}
    return {
        "feishu_intake_enabled": bool(feishu_obj.get("feishu_intake_enabled", False)),
        "resident_enabled": bool(gateway_resident.get("enabled", False)),
        "resident_allow_any_bound_member": bool(gateway_resident.get("allow_any_bound_member", False)),
        "resident_creator_id": gateway_resident.get("creator_id") or "",
        "resident_creator_name": gateway_resident.get("creator_name") or "",
        "knowledge_projects": knowledge_obj,
    }


@router.get("/onboarding")
def product_onboarding():
    """Return real-time setup checklist status for the Feishu-style onboarding card."""
    raw = _load_system_settings()
    structured = _extract_structured_runtime(raw)
    projects = _db_query("SELECT id, path, label FROM projects ORDER BY id")
    has_gitlab = bool(raw.get("gitlab_read_token") or _load_broker_token())
    has_model = bool(raw.get("model_base_url") and raw.get("model_api_key"))
    has_feishu = bool(raw.get("feishu_app_id") and raw.get("feishu_allowed_chats"))
    has_project = len(projects) > 0
    steps = [
        {
            "key": "gitlab",
            "title": "连接 GitLab 代码平台",
            "desc": "配置 GitLab 地址与只读 API Token，用于读取仓库分支与 MR",
            "done": has_gitlab,
            "target_tab": "tab-settings",
            "action_label": "前往配置" if not has_gitlab else "已连接",
        },
        {
            "key": "model",
            "title": "配置 AI 大模型接口",
            "desc": "填写兼容 OpenAI 的模型地址、模型名称与 API Key",
            "done": has_model or not product_runtime.enabled(),
            "target_tab": "tab-settings",
            "action_label": "前往配置" if (not has_model and product_runtime.enabled()) else "已就绪",
        },
        {
            "key": "feishu",
            "title": "接入飞书机器人与白名单",
            "desc": "填写飞书 App ID / Secret 及授权群与成员白名单",
            "done": has_feishu,
            "target_tab": "tab-settings",
            "action_label": "前往配置" if not has_feishu else "已配置",
        },
        {
            "key": "project",
            "title": "登记首个代码仓库与 SSH 公钥",
            "desc": "核验受保护分支、配置目录白名单并挂载三角色隔离 SSH 公钥",
            "done": has_project,
            "target_tab": "tab-register",
            "action_label": "去接入项目" if not has_project else f"已接入 {len(projects)} 个项目",
        },
        {
            "key": "feishu_intake",
            "title": "启用飞书收件与群身份绑定",
            "desc": "在飞书协同中心绑定群聊、成员与目标仓库，即可 @机器人派单",
            "done": structured["feishu_intake_enabled"] or not product_runtime.enabled(),
            "target_tab": "tab-knowledge",
            "action_label": "去绑定群聊" if (not structured["feishu_intake_enabled"] and product_runtime.enabled()) else "已就绪",
        },
    ]
    completed = sum(1 for item in steps if item["done"])
    return {
        "completed": completed,
        "total": len(steps),
        "all_done": completed == len(steps),
        "managed_product": product_runtime.enabled(),
        "steps": steps,
    }


@router.get("/feishu-bindings")
def product_list_feishu_bindings():
    """List Feishu group/user/project bindings for visual management."""
    from .feishu_intake import parse_binding_role

    rows = _db_query(
        """
        SELECT b.binding_key, b.version, b.enabled, b.relay_id, b.expected_bot_open_id,
               b.project_id, p.path AS project_path, p.label AS project_label,
               b.module_key, b.gitlab_user_id, b.gitlab_username, b.reason,
               b.updated_at
        FROM feishu_bindings b
        LEFT JOIN projects p ON p.id = b.project_id
        ORDER BY b.updated_at DESC, b.project_id
        LIMIT 100
        """
    )
    for row in rows:
        role, lbl = parse_binding_role(row.get("reason"))
        clean_reason = re.sub(r"\[(?:ROLE|LABEL):[^\]]+\]\s*", "", str(row.get("reason") or "")).strip()
        row["binding_role"] = role
        row["reporter_label"] = lbl
        row["display_reason"] = clean_reason or str(row.get("reason") or "")

    settings = _load_system_settings()
    allowed_chats = [c.strip() for c in str(settings.get("feishu_allowed_chats") or "").split(",") if c.strip()]
    known_bot_open_id = next((r.get("expected_bot_open_id") for r in rows if r.get("expected_bot_open_id")), "")
    if not known_bot_open_id and settings.get("feishu_app_id") and settings.get("feishu_app_secret"):
        try:
            tok_req = urllib.request.Request(
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                data=json.dumps({"app_id": settings["feishu_app_id"], "app_secret": settings["feishu_app_secret"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(tok_req, timeout=4) as resp:
                tok = json.loads(resp.read().decode("utf-8")).get("tenant_access_token")
            if tok:
                bot_req = urllib.request.Request(
                    "https://open.feishu.cn/open-apis/bot/v3/info",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                with urllib.request.urlopen(bot_req, timeout=4) as resp2:
                    known_bot_open_id = (json.loads(resp2.read().decode("utf-8")).get("bot") or {}).get("open_id") or ""
        except Exception:
            pass

    return {
        "bindings": rows,
        "managed_product": product_runtime.enabled(),
        "allowed_chats": allowed_chats,
        "allow_all_chat_members": bool(settings.get("feishu_allow_all_chat_members")),
        "known_bot_open_id": known_bot_open_id,
    }


@router.post("/settings")
def product_save_settings(body: SystemSettingsModel):
    """Save environment-specific settings from the Web UI into the persistent Docker volume."""
    current = _load_system_settings()
    payload = body.model_dump(exclude_unset=True)
    feishu_intake_enabled = payload.pop("feishu_intake_enabled", None)
    resident_enabled = payload.pop("resident_enabled", None)
    resident_allow_any_bound_member = payload.pop("resident_allow_any_bound_member", None)
    resident_creator_id = payload.pop("resident_creator_id", None)
    resident_creator_name = payload.pop("resident_creator_name", None)
    knowledge_projects = payload.pop("knowledge_projects", None)

    incoming = {**current, **payload}
    for sf in SECRET_SETTINGS:
        val = str(incoming.get(sf, "") or "").strip()
        # Keep existing secret if user left the masked placeholder or empty string
        if not val or "****" in val:
            incoming[sf] = current.get(sf, "")

    if feishu_intake_enabled is not None:
        try:
            f_obj = json.loads(incoming.get("feishu_runtime_json") or "{}")
            if not isinstance(f_obj, dict):
                f_obj = {}
        except Exception:
            f_obj = {}
        f_obj["feishu_intake_enabled"] = bool(feishu_intake_enabled)
        incoming["feishu_runtime_json"] = json.dumps(f_obj, ensure_ascii=False, indent=2)

    if any(v is not None for v in (resident_enabled, resident_allow_any_bound_member, resident_creator_id, resident_creator_name)):
        try:
            r_obj = json.loads(incoming.get("resident_runtime_json") or "{}")
            if not isinstance(r_obj, dict):
                r_obj = {}
        except Exception:
            r_obj = {}
        gw = r_obj.setdefault("gateway", {})
        if not isinstance(gw, dict):
            gw = {}
            r_obj["gateway"] = gw
        res_cfg = gw.setdefault("resident", {})
        if not isinstance(res_cfg, dict):
            res_cfg = {}
            gw["resident"] = res_cfg
        if resident_enabled is not None:
            flag = bool(resident_enabled)
            res_cfg["enabled"] = flag
            for sub_role in ("worker", "supervisor", "broker"):
                sub = r_obj.setdefault(sub_role, {})
                if not isinstance(sub, dict):
                    sub = {}
                    r_obj[sub_role] = sub
                sub["enabled"] = flag
        if resident_allow_any_bound_member is not None:
            res_cfg["allow_any_bound_member"] = bool(resident_allow_any_bound_member)
        if resident_creator_id is not None and resident_creator_id > 0:
            res_cfg["creator_id"] = int(resident_creator_id)
        if resident_creator_name is not None and resident_creator_name.strip():
            res_cfg["creator_name"] = resident_creator_name.strip()
        incoming["resident_runtime_json"] = json.dumps(r_obj, ensure_ascii=False, indent=2)

    if knowledge_projects is not None:
        incoming["knowledge_projects_json"] = json.dumps(knowledge_projects, ensure_ascii=False, indent=2)

    for helper_key in ("feishu_intake_enabled", "resident_enabled", "resident_allow_any_bound_member", "resident_creator_id", "resident_creator_name", "knowledge_projects"):
        incoming.pop(helper_key, None)

    if product_runtime.enabled():
        try:
            product_runtime.save_settings(incoming)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"ok": True, "message": "设置已保存并写入各服务运行配置"}

    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(incoming, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Auto-generate isolated SSH keypairs if not yet generated
    secret_dir = SETTINGS_FILE.parent
    for role in ("worker_git_identity", "supervisor_git_identity", "broker_git_identity"):
        key_file = secret_dir / role
        if not key_file.is_file():
            try:
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"fde-{role}", "-f", str(key_file)],
                    check=False, timeout=10,
                )
            except Exception:
                pass

    return {
        "ok": True,
        "saved_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
        "message": "系统全局配置已保存至持久化配置卷，差异化参数已更新。",
    }


@router.post("/settings/check")
def product_check_settings():
    settings = _load_system_settings()
    gitlab_token = settings.get("gitlab_read_token", "") or _load_broker_token()
    jenkins_user, jenkins_token = settings.get("jenkins_user", ""), settings.get("jenkins_api_token", "")
    model_base = (settings.get("model_base_url") or "").rstrip("/")
    model_key = settings.get("model_api_key", "")

    def _probe_code(url: str, headers: dict | None = None, basic_auth: tuple[str, str] | None = None) -> int:
        req_headers = {"User-Agent": "fde-product-console/1.0", **(headers or {})}
        if basic_auth and basic_auth[0] and basic_auth[1]:
            raw = base64.b64encode(f"{basic_auth[0]}:{basic_auth[1]}".encode("utf-8")).decode("ascii")
            req_headers["Authorization"] = f"Basic {raw}"
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=6) as resp:
                return int(resp.status)
        except urllib.error.HTTPError as exc:
            return int(exc.code)
        except Exception:
            return 0

    gitlab_url = settings["gitlab_internal_url"].rstrip("/") + ("/api/v4/user" if gitlab_token else "/users/sign_in")
    jenkins_url = settings["jenkins_url"].rstrip("/") + "/api/json"
    statuses = {
        "gitlab": _probe_code(gitlab_url, {"PRIVATE-TOKEN": gitlab_token} if gitlab_token else None),
        "jenkins": _probe_code(jenkins_url, basic_auth=(jenkins_user, jenkins_token)),
        "model": _probe_code(model_base + "/models", {"Authorization": f"Bearer {model_key}"} if model_key else None) if model_base else 0,
    }
    return statuses


class FeishuBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_role: str = Field(default="developer", pattern=r"^(developer|reporter|group_reporter)$")
    chat_id: str = Field(pattern=r"^oc_[a-zA-Z0-9]+$", max_length=128)
    sender_open_id: str = Field(default="", max_length=128)
    bot_open_id: str = Field(pattern=r"^ou_[a-zA-Z0-9]+$", max_length=128)
    project_id: int = Field(ge=1)
    gitlab_user_id: int | None = Field(default=None, ge=1)
    reporter_label: str = Field(default="", max_length=60)
    enable_group_allow_all: bool = False
    enabled: bool = True
    reason: str = Field(min_length=1, max_length=240)


@router.post("/settings/feishu-binding")
def product_feishu_binding(body: FeishuBindingRequest):
    if not product_runtime.enabled():
        raise HTTPException(409, "此功能用于单机产品部署")
    from .feishu_intake import canonical
    from .project_registration import human

    settings = _load_system_settings()
    relay = product_runtime.read_role("feishu")
    if not relay["feishu_intake_enabled"]:
        raise HTTPException(409, "请先在「系统与集成设置」保存并启用飞书长连接与签名收件")

    allowed_chats = {v.strip() for v in str(settings.get("feishu_allowed_chats") or "").split(",") if v.strip()}
    allowed_users = {v.strip() for v in str(settings.get("feishu_allowed_users") or "").split(",") if v.strip()}
    allow_all_members = bool(settings.get("feishu_allow_all_chat_members"))

    if body.chat_id not in allowed_chats:
        raise HTTPException(422, f"飞书群 {body.chat_id} 不在系统已保存的「授权飞书群白名单」内，请先去系统设置添加该群 ID")

    # Optionally auto-enable group-wide allow_from="*" in Feishu bridge when configuring non-dev group reporters
    if body.enable_group_allow_all and not allow_all_members:
        updated_settings = {**settings, "feishu_allow_all_chat_members": True}
        product_runtime.save_settings(updated_settings)
        settings = updated_settings
        allow_all_members = True

    if body.binding_role == "group_reporter":
        sender_key_val = "*"
        if not allow_all_members:
            raise HTTPException(
                422,
                "配置「群内全员提单（测试/运营/产品）」时，请勾选「同步开启允许授权群内所有成员 @机器人 提问题」，或先到系统设置开启该开关",
            )
    else:
        sender_key_val = body.sender_open_id.strip()
        if not re.fullmatch(r"ou_[a-zA-Z0-9]+", sender_key_val):
            raise HTTPException(422, "请填写有效的飞书成员 Open ID（以 ou_ 开头）")
        if not allow_all_members and sender_key_val not in allowed_users:
            raise HTTPException(
                422,
                f"成员 {sender_key_val} 不在成员白名单内；请先将其加入系统成员白名单，或勾选「允许授权群内所有成员 @机器人 提问题」",
            )

    with _product_db("console") as conn:
        project = conn.execute(
            """
            SELECT p.*, r.config AS current_config
            FROM projects p
            LEFT JOIN project_config_heads h ON h.project_id = p.id
            LEFT JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
            WHERE p.id=%s
            """,
            (body.project_id,),
        ).fetchone()
        if not project:
            raise HTTPException(404, "项目尚未登记")

        resolved_uid = body.gitlab_user_id
        if resolved_uid is None:
            if body.binding_role == "developer":
                raise HTTPException(422, "绑定研发成员时请填写其 GitLab 用户 ID")
            # For non-developer reporters (QA/Ops/PM), automatically pick the project's default owner/reviewer UID
            cfg = project.get("current_config") or {}
            mods = cfg.get("modules") or []
            default_mod = next((m for m in mods if isinstance(m, dict) and m.get("is_default")), mods[0] if mods else {})
            for cand in (
                (default_mod.get("owner") or {}).get("id") if isinstance(default_mod, dict) else None,
                (default_mod.get("reviewer") or {}).get("id") if isinstance(default_mod, dict) else None,
            ):
                if isinstance(cand, int) and cand > 0:
                    resolved_uid = cand
                    break
            if resolved_uid is None:
                raise HTTPException(422, "该项目尚未配置默认兜底研发负责人，请先指定一位兜底研发 GitLab UID")

        prefix = f"/api/v4/projects/{project['gitlab_project_id']}"
        try:
            upstream = _gitlab_get(prefix)
            member = _gitlab_get(prefix + f"/members/all/{resolved_uid}")
            name = human(member, resolved_uid)
            if (upstream.get("path_with_namespace") != project["path"] or upstream.get("archived") is not False
                    or member.get("access_level", 0) < 30):
                raise ValueError
        except Exception:
            raise HTTPException(422, f"无法核实项目和挂靠研发 GitLab 身份 (UID {resolved_uid} 须为活跃 Developer 30+)") from None

        clean_reason = re.sub(r"\[(?:ROLE|LABEL):[^\]]+\]\s*", "", body.reason.strip()).strip()
        meta_prefix = ""
        if body.binding_role in ("reporter", "group_reporter"):
            meta_prefix = f"[ROLE:{body.binding_role}]"
            lbl = body.reporter_label.strip().replace("]", "").replace("[", "")
            if lbl:
                meta_prefix += f"[LABEL:{lbl}]"
            meta_prefix += " "
        stored_reason = (meta_prefix + (clean_reason or "飞书身份绑定"))[:240]

        key = hmac.new(base64.b64decode(relay["feishu_identity_key"]),
                       canonical([settings["feishu_app_id"], body.chat_id, sender_key_val]), hashlib.sha256)
        result = conn.execute("""
            INSERT INTO feishu_bindings AS old
                (binding_key, version, enabled, relay_id, expected_bot_open_id, project_id,
                 module_key, gitlab_user_id, gitlab_username, reason)
            VALUES (%s,1,%s,'fde-pilot',%s,%s,'default',%s,%s,%s)
            ON CONFLICT (binding_key) DO UPDATE
            SET version=old.version+1, enabled=excluded.enabled, expected_bot_open_id=excluded.expected_bot_open_id,
                project_id=excluded.project_id, gitlab_user_id=excluded.gitlab_user_id,
                gitlab_username=excluded.gitlab_username, reason=excluded.reason, updated_at=now()
            WHERE (old.enabled,old.expected_bot_open_id,old.project_id,old.gitlab_user_id,old.gitlab_username,old.reason)
               IS DISTINCT FROM (excluded.enabled,excluded.expected_bot_open_id,excluded.project_id,
                                 excluded.gitlab_user_id,excluded.gitlab_username,excluded.reason)
            RETURNING version
        """, (key.hexdigest(), body.enabled, body.bot_open_id, body.project_id,
              resolved_uid, name, stored_reason)).fetchone()
    return {
        "ok": True,
        "changed": result is not None,
        "project_id": body.project_id,
        "binding_role": body.binding_role,
        "allow_all_chat_members": allow_all_members,
        "mapped_gitlab_user": name,
    }


GL_STATE_COOKIE = "fde_gl_oauth_state"
GL_SESSION_COOKIE = "fde_gl_session"
_GL_OAUTH_STATES: dict[str, dict] = {}
_GL_OAUTH_SESSIONS: dict[str, dict] = {}
_GL_OAUTH_LOCK = threading.Lock()
_GL_OAUTH_LOADED = False


def _oauth_session_store_path() -> Path | None:
    if not product_runtime.enabled():
        return None
    base = Path("/etc/fde/console")
    if base.is_dir():
        return base / "gitlab_oauth_sessions.enc"
    return None


def _ctr_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    counter = 0
    total = 0
    while total < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunks.append(block)
        total += len(block)
        counter += 1
    return b"".join(chunks)[:length]


def _seal_oauth_blob(payload: dict, key: bytes) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    enc_key = hashlib.sha256(b"fde-gl-oauth-enc:" + key).digest()
    mac_key = hashlib.sha256(b"fde-gl-oauth-mac:" + key).digest()
    nonce = secrets.token_bytes(16)
    ks = _ctr_keystream(enc_key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, ks))
    tag = hmac.new(mac_key, b"v1:" + nonce + ct, hashlib.sha256).digest()
    return b"FDEGL1" + nonce + tag + ct


def _open_oauth_blob(blob: bytes, key: bytes) -> dict | None:
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 6 + 16 + 32 or blob[:6] != b"FDEGL1":
        return None
    nonce = bytes(blob[6:22])
    tag = bytes(blob[22:54])
    ct = bytes(blob[54:])
    enc_key = hashlib.sha256(b"fde-gl-oauth-enc:" + key).digest()
    mac_key = hashlib.sha256(b"fde-gl-oauth-mac:" + key).digest()
    expected = hmac.new(mac_key, b"v1:" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        return None
    ks = _ctr_keystream(enc_key, nonce, len(ct))
    raw = bytes(a ^ b for a, b in zip(ct, ks))
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _ensure_oauth_sessions_loaded() -> None:
    global _GL_OAUTH_LOADED
    if _GL_OAUTH_LOADED:
        return
    with _GL_OAUTH_LOCK:
        if _GL_OAUTH_LOADED:
            return
        _GL_OAUTH_LOADED = True
        path = _oauth_session_store_path()
        if not path or not path.is_file():
            return
        try:
            key = product_runtime.session_signing_key()
            data = _open_oauth_blob(path.read_bytes(), key)
            if isinstance(data, dict):
                now = time.time()
                for k, v in data.items():
                    if isinstance(v, dict) and v.get("exp", 0) > now:
                        _GL_OAUTH_SESSIONS[str(k)] = v
        except Exception:
            pass


def _persist_oauth_sessions() -> None:
    path = _oauth_session_store_path()
    if not path:
        return
    with _GL_OAUTH_LOCK:
        now = time.time()
        live = {k: v for k, v in _GL_OAUTH_SESSIONS.items() if isinstance(v, dict) and v.get("exp", 0) > now}
        try:
            key = product_runtime.session_signing_key()
            blob = _seal_oauth_blob(live, key)
            tmp = path.with_suffix(".enc.tmp")
            tmp.write_bytes(blob)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except Exception:
            pass


def _prune_oauth_stores() -> None:
    now = time.time()
    for store in (_GL_OAUTH_STATES, _GL_OAUTH_SESSIONS):
        expired = [k for k, v in store.items() if v.get("exp", 0) <= now]
        for k in expired:
            store.pop(k, None)


def _console_origin(request: Request) -> str:
    configured = os.getenv("FDE_CONSOLE_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if configured:
        return configured
    host = request.headers.get("host", "127.0.0.1:18095")
    scheme = request.url.scheme or "http"
    return f"{scheme}://{host}".rstrip("/")


def _gitlab_user_api(
    method: str,
    path: str,
    token: str | None = None,
    *,
    payload: dict | None = None,
    form: dict | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict | list | str]:
    settings = _load_system_settings()
    base = settings["gitlab_internal_url"].rstrip("/")
    url = base + path
    headers = {"Accept": "application/json", "User-Agent": "fde-product-console/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body_bytes = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body_bytes = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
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
        raise HTTPException(503, f"GitLab 通信失败: {type(exc).__name__}") from None


def _current_gitlab_session(request: Request) -> dict | None:
    _ensure_oauth_sessions_loaded()
    _prune_oauth_stores()
    sid = request.cookies.get(GL_SESSION_COOKIE, "")
    if not sid:
        return None
    key = hashlib.sha256(sid.encode("utf-8")).hexdigest()
    sess = _GL_OAUTH_SESSIONS.get(key)
    if not sess or sess.get("exp", 0) <= time.time():
        if _GL_OAUTH_SESSIONS.pop(key, None) is not None:
            _persist_oauth_sessions()
        return None
    return sess


def _gitlab_oauth_configured() -> bool:
    settings = _load_system_settings()
    return bool((settings.get("gitlab_oauth_client_id") or "").strip() and (settings.get("gitlab_oauth_client_secret") or "").strip())


def _revoke_gitlab_session(request: Request, response: Response) -> None:
    _ensure_oauth_sessions_loaded()
    sid = request.cookies.get(GL_SESSION_COOKIE, "")
    if sid:
        if _GL_OAUTH_SESSIONS.pop(hashlib.sha256(sid.encode("utf-8")).hexdigest(), None) is not None:
            _persist_oauth_sessions()
    response.delete_cookie(GL_SESSION_COOKIE, path="/")


def _record_review_audit(
    actor_id: int,
    actor_name: str,
    project_id: int,
    task_id: str,
    action: str,
    result: str,
    data: dict,
) -> None:
    """Write reviewer action into PostgreSQL audit_logs in both managed and local modes."""
    if product_runtime.enabled():
        try:
            from psycopg.types.json import Jsonb
            with _product_db("control") as conn:
                conn.execute(
                    "INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s)",
                    (int(actor_id), actor_name, int(project_id), task_id, action, result, Jsonb(data)),
                )
        except Exception:
            pass
        return

    tag = f"fde_{secrets.token_hex(8)}"
    sql_text = (
        "INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) VALUES ("
        f"{int(actor_id)}, "
        f"${tag}${actor_name}${tag}$, "
        f"{int(project_id)}, "
        f"'{UUID(str(task_id))}'::uuid, "
        f"${tag}${action}${tag}$, "
        f"${tag}${result}${tag}$, "
        f"${tag}${json.dumps(data, ensure_ascii=False)}${tag}$::jsonb);\n"
    )
    try:
        subprocess.run(
            ["docker", "exec", "-i", "fde-p3-preview-db", "psql", "-U", "postgres", "-d", "fde_control"],
            input=sql_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=8,
        )
    except Exception:
        pass


@router.get("/gitlab/oauth/status")
def gitlab_oauth_status(request: Request):
    settings = _load_system_settings()
    origin = _console_origin(request)
    sess = _current_gitlab_session(request)
    return {
        "oauth_configured": bool(settings.get("gitlab_oauth_client_id") and settings.get("gitlab_oauth_client_secret")),
        "callback_url": f"{origin}/api/product/gitlab/oauth/callback",
        "gitlab_public_url": settings.get("gitlab_public_url", ""),
        "connected": bool(sess),
        "user": sess.get("user") if sess else None,
    }


@router.get("/gitlab/oauth/login")
def gitlab_oauth_login(request: Request):
    _prune_oauth_stores()
    settings = _load_system_settings()
    client_id = (settings.get("gitlab_oauth_client_id") or "").strip()
    client_secret = (settings.get("gitlab_oauth_client_secret") or "").strip()
    if not client_id or not client_secret:
        raise HTTPException(503, "尚未配置 GitLab OAuth Client ID 与 Secret，请先在「系统与集成设置」完成配置")
    origin = _console_origin(request)
    callback_url = f"{origin}/api/product/gitlab/oauth/callback"
    state_val = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")
    _GL_OAUTH_STATES[hashlib.sha256(state_val.encode("utf-8")).hexdigest()] = {
        "verifier": verifier,
        "callback_url": callback_url,
        "console_user": getattr(request.state, "console_user", None),
        "exp": time.time() + 600,
    }
    auth_url = settings["gitlab_public_url"].rstrip("/") + "/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": callback_url,
        "response_type": "code",
        "state": state_val,
        "scope": "api read_user",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    resp = RedirectResponse(auth_url, status_code=302)
    resp.set_cookie(
        GL_STATE_COOKIE,
        state_val,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=origin.startswith("https://"),
        path="/api/product/gitlab/oauth",
    )
    return resp


@router.get("/gitlab/oauth/callback")
def gitlab_oauth_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    _prune_oauth_stores()
    if error:
        target = "/login" if not getattr(request.state, "console_user", None) else "/"
        suffix = "" if target == "/login" else "#tab-tasks"
        return RedirectResponse(f"{target}?gitlab_error={urllib.parse.quote(error)}{suffix}", status_code=303)
    cookie_state = request.cookies.get(GL_STATE_COOKIE, "")
    if not state or not code or not cookie_state or not hmac.compare_digest(cookie_state, state):
        raise HTTPException(400, "GitLab OAuth 状态校验失败，请重新发起关联")
    flow = _GL_OAUTH_STATES.pop(hashlib.sha256(state.encode("utf-8")).hexdigest(), None)
    if not flow or flow.get("exp", 0) <= time.time():
        raise HTTPException(400, "GitLab OAuth 授权已过期，请重试")

    settings = _load_system_settings()
    status, tokens = _gitlab_user_api(
        "POST",
        "/oauth/token",
        form={
            "client_id": settings["gitlab_oauth_client_id"],
            "client_secret": settings["gitlab_oauth_client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": flow["callback_url"],
            "code_verifier": flow["verifier"],
        },
    )
    if status != 200 or not isinstance(tokens, dict) or not tokens.get("access_token"):
        detail = tokens.get("error_description") if isinstance(tokens, dict) else str(tokens)
        raise HTTPException(403, f"GitLab 换取授权令牌失败: {detail or status}")

    access_token = str(tokens["access_token"])
    u_status, user = _gitlab_user_api("GET", "/api/v4/user", access_token)
    if u_status != 200 or not isinstance(user, dict):
        raise HTTPException(403, "无法读取 GitLab 用户身份")
    if (user.get("state", "active") != "active"
            or user.get("bot", False)
            or user.get("username") in ("fde-bot", "fde-ci")):
        raise HTTPException(403, "自动化账号或停用账号不可用于人工代码审核")

    _ensure_oauth_sessions_loaded()
    ttl = max(300, min(3600, int(tokens.get("expires_in") or 3600) - 60))
    sid = secrets.token_urlsafe(48)
    _GL_OAUTH_SESSIONS[hashlib.sha256(sid.encode("utf-8")).hexdigest()] = {
        "access_token": access_token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "name": user.get("name") or user["username"],
            "avatar_url": user.get("avatar_url") or "",
            "is_admin": bool(user.get("is_admin", False)),
        },
        "exp": time.time() + ttl,
    }
    _persist_oauth_sessions()
    request.state.oauth_console_user = flow.get("console_user")
    origin = _console_origin(request)
    # Note: redirect cleanly to / (Overview) instead of forcing tab-tasks/tab-requirements jump!
    resp = RedirectResponse("/?gitlab_connected=1", status_code=303)
    resp.delete_cookie(GL_STATE_COOKIE, path="/api/product/gitlab/oauth")
    resp.set_cookie(
        GL_SESSION_COOKIE,
        sid,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=origin.startswith("https://"),
        path="/",
    )
    return resp


@router.post("/gitlab/oauth/logout")
def gitlab_oauth_logout(request: Request, response: Response):
    _revoke_gitlab_session(request, response)
    return {"ok": True}


ATTACHMENT_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(png|jpg|webp|gif)$")
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


def _attachments_dir() -> Path:
    if product_runtime.enabled():
        d = Path("/etc/fde/console/attachments")
    else:
        d = PLATFORM_DIR / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _detect_image_ext(raw: bytes) -> str | None:
    if len(raw) < 12:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


class UploadAttachmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_base64: str = Field(min_length=16, max_length=7_500_000)
    filename: str = Field(default="screenshot.png", max_length=160)


@router.post("/attachments")
def upload_image_attachment(body: UploadAttachmentRequest):
    """Upload a pasted/selected screenshot image (PNG/JPEG/GIF/WEBP, <=5MB) for requirement or defect descriptions."""
    raw_b64 = body.data_base64.strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except Exception:
        raise HTTPException(400, "图片 Base64 数据格式无效") from None
    if not raw:
        raise HTTPException(400, "图片内容为空")
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(413, "单张图片不能超过 5 MB")
    ext = _detect_image_ext(raw)
    if not ext:
        raise HTTPException(400, "仅支持 PNG、JPG、WEBP 或 GIF 格式图片")
    name = f"{uuid4().hex}.{ext}"
    target = _attachments_dir() / name
    tmp = target.with_suffix(f".{ext}.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, target)
    return {
        "ok": True,
        "id": name,
        "url": f"/api/product/attachments/{name}",
        "size": len(raw),
    }


@router.get("/attachments/{attachment_name}")
def get_image_attachment(attachment_name: str):
    if not ATTACHMENT_NAME_RE.fullmatch(attachment_name):
        raise HTTPException(404, "附件不存在")
    target = _attachments_dir() / attachment_name
    if not target.is_file():
        raise HTTPException(404, "附件不存在")
    ext = attachment_name.rsplit(".", 1)[-1]
    media_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
    resp = FileResponse(target, media_type=media_map.get(ext, "application/octet-stream"))
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


class TaskReviewActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["comment", "approve", "merge", "close", "assign_owners"]
    comment: str = Field(default="", max_length=4000)
    remove_draft: bool = True


@router.post("/tasks/{task_id}/review-action")
def product_task_review_action(task_id: UUID, body: TaskReviewActionRequest, request: Request):
    """Execute MR review/approve/merge/reject directly on GitLab using the reviewer's own OAuth identity."""
    sess = _current_gitlab_session(request)
    if not sess:
        raise HTTPException(401, "请先点击「关联我的 GitLab 账号」完成本人身份授权后再执行审核")

    token = sess["access_token"]
    u_status, live_user = _gitlab_user_api("GET", "/api/v4/user", token)
    if u_status != 200 or not isinstance(live_user, dict):
        raise HTTPException(401, "GitLab 授权已失效，请重新关联 GitLab 账号")
    if (live_user.get("state", "active") != "active"
            or live_user.get("bot", False)
            or live_user.get("username") in ("fde-bot", "fde-ci")):
        raise HTTPException(403, "当前 GitLab 账号无人工审核资格")

    tid = str(task_id)
    tasks = _db_query(
        f"SELECT t.*, p.gitlab_project_id, p.path AS project_path FROM tasks t "
        f"JOIN projects p ON p.id = t.project_id WHERE t.id = '{tid}'"
    )
    if not tasks:
        raise HTTPException(404, "任务不存在")
    task = tasks[0]
    gpid = task.get("gitlab_project_id")

    links = _db_query(f"SELECT parent_id, task_id FROM intake_execution_links WHERE parent_id = '{tid}' OR task_id = '{tid}'")
    related_ids = {tid}
    for lnk in links:
        related_ids.add(str(lnk["parent_id"]))
        related_ids.add(str(lnk["task_id"]))
    id_list_sql = ",".join(f"'{x}'" for x in related_ids)
    actions = _db_query(
        f"SELECT id, head_sha, (result->>'iid')::integer AS mr_iid "
        f"FROM external_actions WHERE task_id IN ({id_list_sql}) ORDER BY created_at DESC LIMIT 1"
    )
    if not actions or not actions[0].get("mr_iid") or not gpid:
        raise HTTPException(409, "该任务尚未生成关联的 GitLab MR，暂不可执行代码审核")
    mr_iid = int(actions[0]["mr_iid"])

    # Verify project permission under the reviewer's real GitLab identity
    min_level = 30 if body.action == "comment" else 40
    if not live_user.get("is_admin", False):
        m_status, member = _gitlab_user_api("GET", f"/api/v4/projects/{gpid}/members/all/{live_user['id']}", token)
        if m_status != 200 or not isinstance(member, dict) or int(member.get("access_level") or 0) < min_level:
            need = "开发者 (Developer)" if min_level == 30 else "维护者 (Maintainer)"
            raise HTTPException(403, f"您的 GitLab 账号 ({live_user['username']}) 在该项目缺少 {need} 及以上权限")

    # Fetch live MR state via reviewer's token
    mr_status, mr = _gitlab_user_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token)
    if mr_status != 200 or not isinstance(mr, dict):
        raise HTTPException(403, "当前账号无权读取该 GitLab MR 或 MR 不存在")

    mr_sha = mr.get("sha") or actions[0].get("head_sha") or ""
    comment_text = body.comment.strip()
    approval_mode = None

    if body.action == "comment":
        if not comment_text:
            raise HTTPException(422, "发表评审意见时请填写评论内容")
        n_status, n_resp = _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token, payload={"body": comment_text})
        if n_status not in (200, 201):
            raise HTTPException(409, f"发表评论失败 (HTTP {n_status}): {n_resp}")

    elif body.action == "approve":
        if mr.get("state") != "opened":
            raise HTTPException(409, f"当前 MR 状态为 {mr.get('state')}，仅可对开启中 (opened) 的 MR 执行批准")
        a_status, a_resp = _gitlab_user_api(
            "POST",
            f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/approve",
            token,
            payload={"sha": mr_sha} if mr_sha else {},
        )
        if a_status in (200, 201):
            approval_mode = "gitlab-native-approval"
            if comment_text:
                _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token, payload={"body": f"✅ [FDE 审核批准] {comment_text}"})
        elif a_status == 404:
            # GitLab CE free tier does not expose EE /approve endpoint; record verifiable reviewer note + thumbsup
            approval_mode = "gitlab-ce-note-approval"
            note_body = f"✅ **[FDE 审核批准]** 审核人：`@{live_user['username']}` · Commit：`{mr_sha[:12]}`"
            if comment_text:
                note_body += f"\n\n{comment_text}"
            n_status, n_resp = _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token, payload={"body": note_body})
            if n_status not in (200, 201):
                raise HTTPException(409, f"记录审核批准评论失败 (HTTP {n_status}): {n_resp}")
            _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/award_emoji", token, payload={"name": "thumbsup"})
        else:
            msg = a_resp.get("message") if isinstance(a_resp, dict) else str(a_resp)
            raise HTTPException(409, f"GitLab 批准 MR 失败 (HTTP {a_status}): {msg}")

    elif body.action == "merge":
        if mr.get("state") != "opened":
            raise HTTPException(409, f"当前 MR 状态为 {mr.get('state')}，不可重复合入")
        title = str(mr.get("title") or "")
        is_draft = bool(mr.get("draft") or mr.get("work_in_progress") or re.match(r"^(Draft|WIP):\s*", title, re.I))
        if is_draft:
            if not body.remove_draft:
                raise HTTPException(409, "该 MR 仍为草稿状态 (Draft)，请勾选「自动解除草稿标记」后再合入")
            clean_title = re.sub(r"^(Draft|WIP):\s*", "", title, flags=re.I).strip()
            u_st, u_resp = _gitlab_user_api(
                "PUT", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token, payload={"title": clean_title}
            )
            if u_st != 200:
                raise HTTPException(409, f"解除 Draft 标记失败 (HTTP {u_st}): {u_resp}")
        if comment_text:
            _gitlab_user_api(
                "POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token,
                payload={"body": f"🚀 [FDE 审核并合入] {comment_text}"},
            )
        m_status, m_resp = _gitlab_user_api(
            "PUT",
            f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/merge",
            token,
            payload={"sha": mr_sha} if mr_sha else {},
        )
        if m_status not in (200, 201):
            msg = m_resp.get("message") if isinstance(m_resp, dict) else str(m_resp)
            raise HTTPException(409, f"GitLab 合入 MR 失败 (HTTP {m_status}): {msg}")

    elif body.action == "close":
        if not comment_text:
            raise HTTPException(422, "驳回并关闭 MR 时请填写驳回原因")
        if mr.get("state") != "opened":
            raise HTTPException(409, f"当前 MR 状态为 {mr.get('state')}，不可关闭")
        note_body = f"❌ **[FDE 审核驳回]** 审核人：`@{live_user['username']}`\n\n原因：{comment_text}"
        _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token, payload={"body": note_body})
        c_status, c_resp = _gitlab_user_api(
            "PUT", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token, payload={"state_event": "close"}
        )
        if c_status != 200:
            raise HTTPException(409, f"关闭 MR 失败 (HTTP {c_status}): {c_resp}")

    elif body.action == "assign_owners":
        from .module_router import resolve_mr_assignment
        proj_cfg_rows = _db_query(
            f"SELECT r.config FROM project_config_heads h "
            f"JOIN project_config_revisions r ON r.project_id = h.project_id AND r.version = h.version "
            f"WHERE h.project_id = {int(task['project_id'])}"
        )
        live_modules = (proj_cfg_rows[0].get("config") or {}).get("modules") if proj_cfg_rows else (task.get("policy") or {}).get("modules", [])
        changed_paths = []
        if mr_sha:
            d_st, d_list = _gitlab_user_api("GET", f"/api/v4/projects/{gpid}/repository/commits/{mr_sha}/diff", token)
            if d_st == 200 and isinstance(d_list, list):
                changed_paths = [f.get("new_path") or f.get("old_path") for f in d_list if isinstance(f, dict) and (f.get("new_path") or f.get("old_path"))]
        task_policy = task.get("policy") or {}
        is_reporter = task_policy.get("reporter_role") in ("reporter", "group_reporter")
        reporter_label = str(task_policy.get("reporter_label") or "").strip()
        task_actor = (
            {"id": task.get("creator_id"), "username": task.get("creator_name")}
            if task.get("creator_id") else None
        )
        assignment = resolve_mr_assignment(
            live_modules or [],
            changed_paths=changed_paths,
            title=task.get("title") or "",
            description=task.get("description") or "",
            actor=task_actor,
            actor_is_reporter=is_reporter,
            reporter_label=reporter_label,
        )
        assign_body = {}
        if assignment["assignee_ids"]:
            assign_body["assignee_ids"] = assignment["assignee_ids"]
        if assignment["reviewer_ids"]:
            assign_body["reviewer_ids"] = assignment["reviewer_ids"]
        if assign_body:
            u_st, _ = _gitlab_user_api("PUT", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token, payload=assign_body)
            if u_st != 200:
                fallback = {}
                if assignment["assignee_ids"]:
                    fallback["assignee_id"] = assignment["assignee_ids"][0]
                if assignment["reviewer_ids"]:
                    fallback["reviewer_ids"] = [assignment["reviewer_ids"][0]]
                _gitlab_user_api("PUT", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token, payload=fallback)
        note_body = assignment["summary_markdown"]
        if comment_text:
            note_body += f"\n\n补充说明：{comment_text}"
        _gitlab_user_api("POST", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}/notes", token, payload={"body": note_body})

    # Reload latest MR & write immutable audit entry under real reviewer identity
    _, updated_mr = _gitlab_user_api("GET", f"/api/v4/projects/{gpid}/merge_requests/{mr_iid}", token)
    _record_review_audit(
        actor_id=int(live_user["id"]),
        actor_name=str(live_user["username"]),
        project_id=int(task["project_id"]),
        task_id=tid,
        action=f"console.mr.{body.action}",
        result="ok",
        data={
            "mr_iid": mr_iid,
            "sha": mr_sha,
            "approval_mode": approval_mode,
            "comment": comment_text[:300],
            "mr_state": updated_mr.get("state") if isinstance(updated_mr, dict) else None,
        },
    )
    action_labels = {
        "comment": "评审意见已提交至 GitLab MR",
        "approve": "已以您的真实 GitLab 身份批准该 MR",
        "merge": "已以您的真实 GitLab 身份合入该 MR",
        "close": "已驳回并关闭该 GitLab MR",
        "assign_owners": "已按命中模块自动指派 GitLab MR 负责人与审核人",
    }
    return {
        "ok": True,
        "action": body.action,
        "message": action_labels[body.action],
        "actor": live_user["username"],
        "mr_iid": mr_iid,
        "approval_mode": approval_mode,
        "gitlab_mr": updated_mr if isinstance(updated_mr, dict) else None,
    }


class ModulePersonPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int | None = Field(default=None, ge=1)
    username: str = Field(default="", max_length=120)
    name: str = Field(default="", max_length=120)
    feishu_open_id: str = Field(default="", max_length=128)


class ModuleRulePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=40, pattern=r"^[a-z][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    ownership_mode: str = Field(default="exclusive", pattern=r"^(exclusive|shared)$")
    path_prefixes: list[str] = Field(min_length=1, max_length=20)
    keywords: list[str] = Field(default_factory=list, max_length=40)
    owner: ModulePersonPayload | None = None
    reviewer: ModulePersonPayload | None = None
    is_default: bool = False


class ProjectModulesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    modules: list[ModuleRulePayload] = Field(min_length=1, max_length=20)
    reason: str = Field(default="通过管理后台更新项目模块责任矩阵", min_length=1, max_length=240)


class RoutePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=4000)
    changed_paths: list[str] = Field(default_factory=list, max_length=50)
    actor: ModulePersonPayload | None = None
    actor_is_reporter: bool = False
    reporter_label: str = Field(default="", max_length=80)
    ai_mode: str = Field(default="auto", pattern=r"^(auto|always|off)$")
    modules_override: list[ModuleRulePayload] | None = None


@router.get("/projects/{project_id}/modules")
def product_get_project_modules(project_id: int):
    """Return normalized module ownership matrix and live GitLab project members."""
    from .module_router import normalize_modules

    rows = _db_query(
        f"""
        SELECT p.id, p.gitlab_project_id, p.path, p.label,
               h.version AS config_version, r.config AS current_config
        FROM projects p
        LEFT JOIN project_config_heads h ON h.project_id = p.id
        LEFT JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目不存在")
    proj = rows[0]
    cfg = proj.get("current_config") or {}
    modules = normalize_modules(cfg.get("modules") or [])

    members = []
    try:
        raw_members = _gitlab_get(f"/api/v4/projects/{proj['gitlab_project_id']}/members/all?per_page=100")
        if isinstance(raw_members, list):
            for m in raw_members:
                if (m.get("state") == "active" and not m.get("bot", False)
                        and m.get("username") not in ("fde-bot", "fde-ci")
                        and int(m.get("access_level") or 0) >= 30):
                    members.append({
                        "id": m.get("id"),
                        "username": m.get("username"),
                        "name": m.get("name") or m.get("username"),
                        "access_level": m.get("access_level"),
                    })
    except Exception:
        pass

    return {
        "project": {
            "id": proj["id"],
            "gitlab_project_id": proj["gitlab_project_id"],
            "path": proj["path"],
            "label": proj["label"],
            "config_version": proj.get("config_version") or 1,
            "default_branch": cfg.get("default_branch") or "main",
            "allowed_paths": cfg.get("allowed_paths") or [],
            "command": cfg.get("command") or cfg.get("test_command") or [],
            "image_digest": cfg.get("image_digest") or "",
        },
        "modules": modules,
        "gitlab_members": members,
    }


@router.post("/projects/{project_id}/modules")
def product_save_project_modules(project_id: int, body: ProjectModulesUpdateRequest):
    """Persist updated module ownership matrix as a new immutable config revision."""
    from .module_router import normalize_module

    keys = [m.key for m in body.modules]
    if len(set(keys)) != len(keys):
        raise HTTPException(422, "模块标识 (key) 不能重复")

    normalized = []
    for item in body.modules:
        raw = item.model_dump()
        raw["path_prefix"] = raw["path_prefixes"][0]
        normalized.append(normalize_module(raw))

    if not any(m["is_default"] for m in normalized):
        normalized[0]["is_default"] = True

    rows = _db_query(
        f"""
        SELECT p.id, h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目配置不存在，请先完成项目登记")
    old_ver = int(rows[0]["config_version"])
    new_ver = old_ver + 1
    new_config = {**(rows[0]["current_config"] or {}), "modules": normalized}
    reason = body.reason.strip()

    if product_runtime.enabled():
        from psycopg.types.json import Jsonb
        with _product_db("control") as conn:
            conn.execute(
                "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                "VALUES(%s,%s,%s,0,'fde-console-admin',%s)",
                (int(project_id), new_ver, Jsonb(new_config), reason),
            )
            conn.execute(
                "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                (new_ver, int(project_id)),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) "
                "VALUES(0,'fde-console-admin',%s,'console.modules.update','ok',%s)",
                (int(project_id), Jsonb({"version": new_ver, "module_count": len(normalized), "reason": reason})),
            )
    else:
        tag = f"fde_{secrets.token_hex(8)}"
        audit_json = json.dumps({"version": new_ver, "module_count": len(normalized), "reason": reason}, ensure_ascii=False)
        sql_text = (
            "BEGIN;\n"
            "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) VALUES ("
            f"{int(project_id)}, {new_ver}, ${tag}${json.dumps(new_config, ensure_ascii=False)}${tag}$::jsonb, "
            f"0, 'fde-console-admin', ${tag}${reason}${tag}$);\n"
            f"UPDATE project_config_heads SET version={new_ver} WHERE project_id={int(project_id)};\n"
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES ("
            f"0, 'fde-console-admin', {int(project_id)}, 'console.modules.update', 'ok', "
            f"${tag}${audit_json}${tag}$::jsonb);\n"
            "COMMIT;\n"
        )
        proc = subprocess.run(
            ["docker", "exec", "-i", "fde-p3-preview-db", "psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "fde_control"],
            input=sql_text, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        if proc.returncode != 0:
            raise HTTPException(500, f"保存模块责任矩阵失败: {proc.stderr.strip()}")

    try:
        from . import requirement_engine
        for mod in normalized:
            for rk in ("owner", "reviewer"):
                p_obj = mod.get(rk) or {}
                if isinstance(p_obj, dict) and isinstance(p_obj.get("id"), int) and p_obj.get("feishu_open_id"):
                    requirement_engine.upsert_person_directory(
                        gitlab_user_id=int(p_obj["id"]),
                        gitlab_username=str(p_obj.get("username") or ""),
                        display_name=str(p_obj.get("name") or p_obj.get("username") or ""),
                        feishu_open_id=str(p_obj["feishu_open_id"]),
                        notes="保存模块分工时自动同步",
                    )
    except Exception:
        pass

    return {
        "ok": True,
        "project_id": project_id,
        "version": new_ver,
        "modules": normalized,
        "message": f"模块责任矩阵已保存（配置版本 v{new_ver}，共 {len(normalized)} 个模块，已同步全局人员名录）",
    }


def _ai_router_model_config() -> tuple[dict | None, bool]:
    """Build LLM routing config from saved system AI model settings."""
    settings = _load_system_settings()
    enabled = bool(settings.get("ai_semantic_routing_enabled", True))
    base_url = str(settings.get("model_base_url") or "").strip()
    model_name = str(settings.get("model_name") or "").strip()
    api_key = str(settings.get("model_api_key") or "").strip()
    api_style = str(settings.get("model_api_style") or "auto").strip().lower()
    if not base_url or not model_name:
        return None, False
    return {
        "base_url": base_url,
        "model": model_name,
        "key": api_key,
        "api_style": api_style,
    }, enabled


@router.post("/projects/{project_id}/route-preview")
def product_route_preview(project_id: int, body: RoutePreviewRequest):
    """Simulate owner/reviewer routing for an issue description or modified file list."""
    from .module_router import normalize_module, resolve_mr_assignment

    if body.modules_override is not None:
        modules = []
        for item in body.modules_override:
            raw = item.model_dump()
            raw["path_prefix"] = raw["path_prefixes"][0]
            modules.append(normalize_module(raw))
    else:
        rows = _db_query(
            f"""
            SELECT r.config FROM project_config_heads h
            JOIN project_config_revisions r ON r.project_id = h.project_id AND r.version = h.version
            WHERE h.project_id = {int(project_id)}
            """
        )
        if not rows:
            raise HTTPException(404, "项目配置不存在")
        modules = (rows[0].get("config") or {}).get("modules") or []

    ai_cfg, global_ai_enabled = _ai_router_model_config()
    effective_ai_mode = body.ai_mode
    if effective_ai_mode == "auto" and not global_ai_enabled:
        effective_ai_mode = "off"

    return resolve_mr_assignment(
        modules,
        changed_paths=body.changed_paths,
        title=body.title,
        description=body.description,
        actor=body.actor.model_dump() if body.actor else None,
        actor_is_reporter=body.actor_is_reporter,
        reporter_label=body.reporter_label,
        ai_model_config=ai_cfg if effective_ai_mode != "off" else None,
        ai_mode=effective_ai_mode,
        ai_timeout=12.0,
    )


def mount_product_console(application: FastAPI) -> None:
    """Mount Product Console API and `/console` web UI onto a FastAPI instance."""
    application.include_router(router)

    @application.get("/console")
    def product_console_page():
        return FileResponse(BASE_DIR / "static" / "console.html")


# ======================== FDE v2 Multi-Repo Requirement API ========================

class CreateRequirementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=8000)
    project_ids: list[int] = Field(default_factory=list, max_length=20)
    app_group_id: int | None = Field(default=None, ge=1)
    source_chat_id: str = Field(default="", max_length=128)


class ApproveContractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_contract: dict | None = None
    subtask_specs: dict[str, str] | None = None


class SubtaskCommentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment: str = Field(default="", max_length=4000)
    trigger_prod_jenkins: bool = False


class DeployTestEnvRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=1000)
    jenkins_jobs: dict[str, str] = Field(default_factory=dict)


class CancelRequirementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


class SubmitDefectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=2, max_length=200)
    description: str = Field(min_length=2, max_length=6000)
    severity: str = Field(default="normal", pattern=r"^(blocker|high|normal|low)$")
    target_subtask_ids: list[str] = Field(default_factory=list, max_length=20)
    auto_trigger_ai: bool = False


class CrossRepoAuditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_rework: bool = False


class QaPassRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment: str = Field(default="", max_length=2000)


class ReplanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_start: bool = False


class ExtendIterationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extra_rounds: int = Field(default=3, ge=1, le=10)
    auto_retry: bool = True
    comment: str = Field(default="", max_length=2000)


def _require_live_gitlab_identity(request: Request) -> tuple[str, dict]:
    sess = _current_gitlab_session(request)
    if not sess:
        status_code = 403 if getattr(request.state, "console_user", None) else 401
        raise HTTPException(status_code, "请先通过 GitLab OAuth 关联/登录本人的真实 GitLab 账号后再执行代码审批或合入")
    token = sess["access_token"]
    u_status, live_user = _gitlab_user_api("GET", "/api/v4/user", token)
    if u_status != 200 or not isinstance(live_user, dict):
        status_code = 403 if getattr(request.state, "console_user", None) else 401
        raise HTTPException(status_code, "GitLab 授权已失效，请重新点击「关联 GitLab 账号」后再操作")
    if (live_user.get("state", "active") != "active"
            or live_user.get("bot", False)
            or live_user.get("username") in ("fde-bot", "fde-ci")):
        raise HTTPException(403, "当前 GitLab 账号无人工审核资格")
    return token, live_user


def _scoped_detail(req_id: str, request: Request) -> dict:
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    sess = _current_gitlab_session(request)
    qa_gids = getattr(request.state, "qa_app_group_ids", None) or []
    return requirement_engine.get_requirement_detail(
        str(req_id),
        role=role,
        gl_user=sess.get("user") if sess else None,
        gl_token=sess.get("access_token") if sess else None,
        qa_app_group_ids=qa_gids,
    )


class AppGroupPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=2, max_length=16)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    feishu_chat_ids: list[str] = Field(default_factory=list, max_length=20)
    project_ids: list[int] = Field(default_factory=list, max_length=50)
    enabled: bool = True


class PersonDirectoryPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gitlab_user_id: int = Field(ge=1)
    gitlab_username: str = Field(default="", max_length=120)
    display_name: str = Field(default="", max_length=120)
    feishu_open_id: str = Field(default="", max_length=128)
    email: str = Field(default="", max_length=160)
    notes: str = Field(default="", max_length=300)


@router.get("/app-groups")
def v2_list_app_groups(request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    sess = _current_gitlab_session(request)
    qa_gids = getattr(request.state, "qa_app_group_ids", None) or []
    items = requirement_engine.list_app_groups(
        role=role,
        gl_user=sess.get("user") if sess else None,
        gl_token=sess.get("access_token") if sess else None,
        qa_app_group_ids=qa_gids,
    )
    return {"items": items}


@router.post("/app-groups")
def v2_create_app_group(body: AppGroupPayload, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        item = requirement_engine.save_app_group(
            code=body.code,
            name=body.name,
            description=body.description,
            feishu_chat_ids=body.feishu_chat_ids,
            project_ids=body.project_ids,
            enabled=body.enabled,
            actor_name=str(actor),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(409, f"业务项目代号 {body.code.upper()} 已存在") from None
        raise HTTPException(500, f"创建业务项目失败: {exc}") from None
    return {"ok": True, "item": item, "message": f"已创建业务项目「{item['name']} ({item['code']})」"}


@router.put("/app-groups/{group_id}")
def v2_update_app_group(group_id: int, body: AppGroupPayload, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        item = requirement_engine.save_app_group(
            group_id=group_id,
            code=body.code,
            name=body.name,
            description=body.description,
            feishu_chat_ids=body.feishu_chat_ids,
            project_ids=body.project_ids,
            enabled=body.enabled,
            actor_name=str(actor),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(409, f"业务项目代号 {body.code.upper()} 已存在") from None
        raise HTTPException(500, f"更新业务项目失败: {exc}") from None
    return {"ok": True, "item": item, "message": f"已更新业务项目「{item['name']} ({item['code']})」"}


@router.delete("/app-groups/{group_id}")
def v2_delete_app_group(group_id: int):
    from . import requirement_engine
    if not requirement_engine.delete_app_group(group_id):
        raise HTTPException(404, "业务项目不存在")
    return {"ok": True, "message": "业务项目已删除（原有代码仓库与历史需求保留）"}


@router.get("/person-directory")
def v2_list_person_directory():
    from . import requirement_engine
    items = requirement_engine.list_person_directory()
    seen: dict[int, dict] = {}
    for p in _db_query("SELECT gitlab_project_id FROM projects ORDER BY id"):
        try:
            members = _gitlab_get(f"/api/v4/projects/{int(p['gitlab_project_id'])}/members/all?per_page=50")
            if isinstance(members, list):
                for m in members:
                    uid = m.get("id")
                    uname = str(m.get("username") or "")
                    if (
                        not isinstance(uid, int)
                        or m.get("state") != "active"
                        or m.get("bot") is True
                        or uname.startswith("project_")
                        or uname in ("fde-ci", "fde-bot")
                    ):
                        continue
                    if uid not in seen:
                        seen[uid] = {
                            "id": uid,
                            "username": uname,
                            "name": str(m.get("name") or uname),
                        }
        except Exception:
            continue
    return {"items": items, "gitlab_members": sorted(seen.values(), key=lambda x: x["id"])}


@router.post("/person-directory")
def v2_upsert_person_directory(body: PersonDirectoryPayload):
    from . import requirement_engine
    try:
        item = requirement_engine.upsert_person_directory(
            gitlab_user_id=body.gitlab_user_id,
            gitlab_username=body.gitlab_username,
            display_name=body.display_name,
            feishu_open_id=body.feishu_open_id,
            email=body.email,
            notes=body.notes,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"ok": True, "item": item, "message": f"已保存人员「{item['display_name']} (@{item['gitlab_username'] or item['gitlab_user_id']})」的全局飞书身份"}


@router.delete("/person-directory/{gitlab_user_id}")
def v2_delete_person_directory(gitlab_user_id: int):
    from . import requirement_engine
    if not requirement_engine.delete_person_directory(gitlab_user_id):
        raise HTTPException(404, "名录记录不存在")
    return {"ok": True, "message": "已从全局人员名录移除"}


@router.get("/requirements")
def v2_list_requirements(
    request: Request,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=120),
    hide_cancelled: bool = Query(default=False),
    app_group_id: int | None = Query(default=None, ge=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    sess = _current_gitlab_session(request)
    qa_gids = getattr(request.state, "qa_app_group_ids", None) or []
    try:
        page = requirement_engine.list_requirements_page(
            status=status,
            q=q,
            hide_cancelled=hide_cancelled,
            app_group_id=app_group_id,
            offset=offset,
            limit=limit,
            role=role,
            gl_user=sess.get("user") if sess else None,
            gl_token=sess.get("access_token") if sess else None,
            qa_app_group_ids=qa_gids,
        )
    except Exception as exc:
        raise HTTPException(500, f"读取需求列表失败: {exc}") from None
    return page


@router.post("/requirements")
def v2_create_requirement(body: CreateRequirementRequest, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        created = requirement_engine.create_requirement(
            title=body.title,
            description=body.description,
            project_ids=body.project_ids or None,
            app_group_id=body.app_group_id,
            reporter_name=str(actor),
            source_chat_id=body.source_chat_id,
        )
        req_id = created["id"]
        try:
            detail = _scoped_detail(req_id, request)
        except PermissionError:
            detail = requirement_engine.get_requirement_detail(req_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"创建业务需求失败: {exc}") from None
    return {"ok": True, "detail": detail, "message": f"已创建需求单 {detail['requirement']['code']}"}


@router.get("/my-todos")
def v2_my_todos(request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    sess = _current_gitlab_session(request)
    qa_gids = getattr(request.state, "qa_app_group_ids", None) or []
    try:
        return requirement_engine.get_my_todos(
            role=role,
            gl_user=sess.get("user") if sess else None,
            gl_token=sess.get("access_token") if sess else None,
            qa_app_group_ids=qa_gids,
        )
    except Exception as exc:
        raise HTTPException(500, f"读取我的待办失败: {exc}") from None


@router.get("/requirements/{req_id}/status")
def v2_get_requirement_light_status(req_id: UUID):
    from . import requirement_engine
    try:
        return requirement_engine.get_requirement_light_status(str(req_id))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@router.get("/requirements/{req_id}/deploy-status")
def v2_get_requirement_deploy_status(req_id: str, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    qa_gids = getattr(request.state, "qa_app_group_ids", None) or []
    try:
        resolved_id = requirement_engine.resolve_requirement_id(req_id)
        return requirement_engine.refresh_deploy_build_statuses(
            resolved_id,
            role=role,
            qa_app_group_ids=qa_gids,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"查询 Jenkins 部署状态失败: {exc}") from None


@router.get("/requirements/{req_id}")
def v2_get_requirement_detail(req_id: str, request: Request):
    from . import requirement_engine
    try:
        resolved_id = requirement_engine.resolve_requirement_id(req_id)
        detail = _scoped_detail(resolved_id, request)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"读取需求详情失败: {exc}") from None
    return detail


@router.post("/requirements/{req_id}/replan")
def v2_replan_requirement(req_id: UUID, body: ReplanRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可重新规划研发接口契约")
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        res = requirement_engine.start_replan_requirement_async(
            str(req_id), actor_name=str(actor), auto_start=body.auto_start
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    msg = (
        "已启动后台重新生成跨仓强契约并准备自动开工（刷新页面进度不丢失）"
        if body.auto_start
        else "已启动后台重新生成跨仓强契约、验收条件与默认假设（刷新页面进度不丢失）"
    )
    return {
        "ok": True,
        "async": True,
        "started_at": res.get("started_at") or "",
        "detail": _scoped_detail(str(req_id), request),
        "message": msg,
    }


@router.post("/requirements/{req_id}/approve-contract")
def v2_approve_contract(req_id: UUID, body: ApproveContractRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可确认研发接口契约，请由研发负责人或管理员确认")
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        requirement_engine.approve_contract_and_start(
            str(req_id),
            actor_name=str(actor),
            api_contract=body.api_contract,
            subtask_specs=body.subtask_specs,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"确认契约启动失败: {exc}") from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "接口契约已锁定，AI 已按依赖顺序启动开发"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/owner-approve-dev")
def v2_owner_approve_dev(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    token, live_user = _require_live_gitlab_identity(request)
    try:
        requirement_engine.owner_approve_merge_dev(
            str(subtask_id), gl_token=token, gl_user=live_user, comment=body.comment
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ValueError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception as exc:
        raise HTTPException(502, f"操作执行异常：{exc}") from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "初审通过并已合入 dev 联调分支（源分支已保留）"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/resolve-dev-conflict")
def v2_resolve_dev_conflict(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    token, live_user = _require_live_gitlab_identity(request)
    try:
        res = requirement_engine.start_dev_conflict_resolve_async(
            str(subtask_id), gl_token=token, gl_user=live_user, comment=body.comment
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ValueError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception as exc:
        raise HTTPException(502, f"操作执行异常：{exc}") from None
    return {
        "ok": True,
        "async": True,
        "started_at": res.get("started_at") or "",
        "detail": _scoped_detail(str(req_id), request),
        "message": "已启动后台 AI 无污染三方融合与无网沙盒全量单测（刷新页面进度不丢失，完成后自动更新看板）",
    }


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/owner-reject")
def v2_owner_reject(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    token, live_user = _require_live_gitlab_identity(request)
    try:
        requirement_engine.owner_reject_rework(
            str(subtask_id), gl_token=token, gl_user=live_user, comment=body.comment
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已驳回并触发 AI 读取您的意见自动重改"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/takeover")
def v2_subtask_takeover(req_id: UUID, subtask_id: UUID, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可接管代码分支")
    actor = getattr(request.state, "console_user", None) or "developer"
    try:
        res = requirement_engine.takeover_subtask(str(subtask_id), actor_name=str(actor))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    msg = (
        "已中途暂停 AI 并切换为人工接管（进行中的 AI 轮次已中止，不会推送代码）"
        if (res or {}).get("paused_ai")
        else "已切换为人工接管模式（AI 已暂停），请本地修改并 push 到原分支"
    )
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/sync-human")
def v2_subtask_sync_human(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可同步代码分支")
    actor = getattr(request.state, "console_user", None) or "developer"
    try:
        res = requirement_engine.start_sync_human_commits_async(
            str(subtask_id), actor_name=str(actor), note=body.comment
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {
        "ok": True,
        "async": True,
        "started_at": res.get("started_at") or "",
        "detail": _scoped_detail(str(req_id), request),
        "message": "已启动后台拉取人工最新提交并运行隔离沙盒单测（刷新页面进度不丢失）",
    }


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/handback-ai")
def v2_subtask_handback_ai(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可交回 AI 代码分支")
    actor = getattr(request.state, "console_user", None) or "developer"
    try:
        requirement_engine.handback_to_ai(str(subtask_id), actor_name=str(actor), feedback_text=body.comment)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已交回 AI，AI 将基于分支最新人工提交继续增量修改"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/retry-ai")
def v2_subtask_retry_ai(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    with requirement_engine._db("control") as conn:
        conn.execute(
            "UPDATE requirement_subtasks SET execution_owner = 'ai', status = 'ai_working', last_error = '', last_failure_kind = '', updated_at = now() WHERE id = %s",
            (str(subtask_id),),
        )
    requirement_engine.launch_subtask_ai_async(
        str(subtask_id),
        trigger_type="initial",
        actor_name=str(actor),
        feedback_text=body.comment or "",
    )
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已重新启动 AI 增量执行"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/extend-iterations")
def v2_subtask_extend_iterations(req_id: UUID, subtask_id: UUID, body: ExtendIterationsRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "测试人员账号不可调整 AI 迭代轮次上限")
    actor = getattr(request.state, "console_user", None) or "developer"
    try:
        requirement_engine.extend_subtask_iterations(
            str(subtask_id),
            actor_name=str(actor),
            extra_rounds=body.extra_rounds,
            auto_retry=body.auto_retry,
            feedback_text=body.comment,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    msg = f"已追加 {body.extra_rounds} 轮 AI 额度并重新启动执行" if body.auto_retry else f"已追加 {body.extra_rounds} 轮 AI 额度"
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/deploy-test")
def v2_deploy_test(req_id: UUID, body: DeployTestEnvRequest, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "qa"
    role = getattr(request.state, "console_role", "qa")
    try:
        dep_res = requirement_engine.deploy_test_environment(
            str(req_id),
            actor_name=str(actor),
            actor_role=str(role),
            jenkins_jobs_override=body.jenkins_jobs or None,
            note=body.note,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    jobs = (dep_res or {}).get("jobs") or []
    ok_cnt = sum(1 for j in jobs if j.get("triggered"))
    err_cnt = sum(1 for j in jobs if j.get("mode") == "jenkins_error")
    if err_cnt and ok_cnt:
        msg = f"已触发 {ok_cnt} 个 Jenkins 任务，另有 {err_cnt} 个触发失败，请查看部署回执"
    elif err_cnt:
        msg = f"已登记测试阶段，但 {err_cnt} 个 Jenkins 任务触发失败（请查看部署回执与系统设置中的 Jenkins 账号权限）"
    elif ok_cnt:
        msg = f"已成功触发 {ok_cnt} 个 Jenkins 测试环境部署任务，进入整平台人工测试阶段"
    else:
        msg = "已登记进入整平台人工测试阶段（当前仓库尚未绑定测试 Jenkins Job，可在项目管理中配置）"
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/cancel")
def v2_cancel_requirement(req_id: UUID, body: CancelRequirementRequest, request: Request):
    from . import requirement_engine
    role = str(getattr(request.state, "console_role", "member") or "member")
    actor = str(getattr(request.state, "console_user", None) or "admin")
    gl_token = None
    gl_user = None
    if role != "admin":
        if role in ("qa", "pm", "operator"):
            raise HTTPException(403, "当前角色无权取消研发需求单，请联系管理员或项目研发负责人")
        gl_token, gl_user = _require_live_gitlab_identity(request)
        actor = str(gl_user.get("username") or actor)
    try:
        res = requirement_engine.cancel_requirement(
            str(req_id),
            actor_name=actor,
            actor_role=role,
            reason=body.reason,
            gl_token=gl_token,
            gl_user=gl_user,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    closed = (res or {}).get("closed_mrs") or []
    tail = f"（已自动关闭未合入 MR：{', '.join(closed)}）" if closed else ""
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": f"需求 {res.get('code') or ''} 已取消作废{tail}"}


@router.post("/requirements/{req_id}/deploy-prod")
def v2_deploy_prod_env(req_id: UUID, body: DeployTestEnvRequest, request: Request):
    from . import requirement_engine
    role = str(getattr(request.state, "console_role", "member") or "member")
    actor = str(getattr(request.state, "console_user", None) or "admin")
    gl_token = None
    gl_user = None
    if role != "admin":
        gl_token, gl_user = _require_live_gitlab_identity(request)
        actor = str(gl_user.get("username") or actor)
    try:
        dep_res = requirement_engine.deploy_prod_environment(
            str(req_id),
            actor_name=actor,
            actor_role=role,
            gl_token=gl_token,
            gl_user=gl_user,
            note=body.note,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    jobs = (dep_res or {}).get("jobs") or []
    ok_cnt = sum(1 for j in jobs if j.get("triggered"))
    err_cnt = sum(1 for j in jobs if j.get("mode") == "jenkins_error")
    if err_cnt and ok_cnt:
        msg = f"已触发 {ok_cnt} 个正式环境 Jenkins 任务，另有 {err_cnt} 个触发失败，请查看发布回执"
    elif err_cnt:
        msg = f"正式环境 {err_cnt} 个 Jenkins 任务触发失败（请查看发布回执与 Jenkins 账号权限）"
    elif ok_cnt:
        msg = f"已成功触发 {ok_cnt} 个正式环境（main）Jenkins 发布任务！"
    else:
        msg = "当前已合入的仓库尚未配置正式环境 Jenkins Job，请在「项目管理 → 编辑配置」中填写"
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/defects")
def v2_submit_defect(req_id: UUID, body: SubmitDefectRequest, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "qa"
    try:
        requirement_engine.submit_qa_defect(
            str(req_id),
            title=body.title,
            description=body.description,
            severity=body.severity,
            reporter_name=str(actor),
            target_subtask_ids=body.target_subtask_ids or None,
            auto_trigger_ai=body.auto_trigger_ai,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    msg = "测试 Bug 已提交，AI 已在后台启动自动判责与修复" if body.auto_trigger_ai else "测试 Bug 已暂存至待修复清单，可继续添加或一键打包交由 AI 统一修复"
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/defects/dispatch-ai")
def v2_dispatch_open_defects(req_id: UUID, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "qa"
    try:
        count = requirement_engine.dispatch_open_defects_to_ai(str(req_id), actor_name=str(actor))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": f"已打包 {count} 个测试 Bug，AI 正在后台批量判责并一次性修复"}


@router.post("/requirements/{req_id}/defects/{defect_id}/close")
def v2_close_defect(req_id: UUID, defect_id: UUID, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "qa"
    try:
        requirement_engine.close_qa_defect(str(req_id), str(defect_id), actor_name=str(actor))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "缺陷已标记为已关闭"}


@router.post("/requirements/{req_id}/defects/{defect_id}/delete")
def v2_delete_defect(req_id: UUID, defect_id: UUID, request: Request):
    from . import requirement_engine
    try:
        requirement_engine.delete_qa_defect(str(req_id), str(defect_id))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已删除该缺陷记录"}


@router.post("/requirements/{req_id}/cross-repo-audit")
def v2_trigger_cross_repo_audit(req_id: UUID, body: CrossRepoAuditRequest, request: Request):
    from . import requirement_engine
    role = getattr(request.state, "console_role", "admin")
    actor = getattr(request.state, "console_user", None) or "admin"
    allow_rework = bool(body.auto_rework) and role != "qa"
    # Mark running immediately so UI shows progress without waiting on LLM
    with requirement_engine._db("control") as conn:
        req = conn.execute("SELECT cross_repo_audit FROM requirements WHERE id = %s", (str(req_id),)).fetchone()
        if not req:
            raise HTTPException(404, "需求单不存在")
        prev = req.get("cross_repo_audit") if isinstance(req.get("cross_repo_audit"), dict) else {}
        running = {**prev, "status": "running", "summary": "AI 正在交叉比对前后端代码 Diff 与接口契约..."}
        conn.execute(
            "UPDATE requirements SET cross_repo_audit = %s WHERE id = %s",
            (requirement_engine.Jsonb(running), str(req_id)),
        )
    from . import v2_queue
    if v2_queue.durable_queue_enabled():
        v2_queue.enqueue_job(
            "cross_repo_audit",
            {"req_id": str(req_id), "auto_rework": allow_rework, "force": True, "actor_name": str(actor)},
            requirement_id=str(req_id),
            max_attempts=2,
        )
    else:
        requirement_engine._AI_EXECUTOR.submit(
            requirement_engine.run_cross_repo_audit,
            str(req_id),
            auto_rework=allow_rework,
            force=True,
            actor_name=str(actor),
        )
    return {
        "ok": True,
        "detail": _scoped_detail(str(req_id), request),
        "message": "已启动前后端 Diff 交叉对账（发现严重不一致将自动打回对齐）" if allow_rework else "已启动前后端 Diff 交叉对账，约 5-15 秒出结果",
    }


@router.post("/requirements/{req_id}/qa-pass")
def v2_qa_pass(req_id: UUID, body: QaPassRequest, request: Request):
    from . import requirement_engine
    actor = getattr(request.state, "console_user", None) or "qa"
    role = getattr(request.state, "console_role", "qa")
    try:
        requirement_engine.qa_pass_and_open_main_mrs(
            str(req_id), actor_name=str(actor), actor_role=str(role), comment=body.comment
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "整平台测试验收通过，已自动生成干净分支 → main 正式发布 MR"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/maintainer-merge-main")
def v2_maintainer_merge_main(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    token, live_user = _require_live_gitlab_identity(request)
    try:
        requirement_engine.maintainer_merge_main(
            str(subtask_id),
            gl_token=token,
            gl_user=live_user,
            comment=body.comment,
            trigger_prod_jenkins=body.trigger_prod_jenkins,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ValueError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception as exc:
        raise HTTPException(502, f"操作执行异常：{exc}") from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已以 Maintainer 真实身份终审并合入 main"}


@router.post("/requirements/{req_id}/subtasks/{subtask_id}/maintainer-reject-main")
def v2_maintainer_reject_main(req_id: UUID, subtask_id: UUID, body: SubtaskCommentRequest, request: Request):
    from . import requirement_engine
    token, live_user = _require_live_gitlab_identity(request)
    try:
        requirement_engine.maintainer_reject_main(
            str(subtask_id), gl_token=token, gl_user=live_user, comment=body.comment
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": "已终审驳回并打回 AI 重改"}


# ======================== FR-001: Skills, Standards & Reusable Method Catalog ========================

class SkillUpsertPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=80)
    category: str = Field(default="custom", max_length=24)
    description: str = Field(default="", max_length=240)
    applies_to: list[str] = Field(default_factory=lambda: ["all"], max_length=5)
    triggers: list[str] = Field(default_factory=list, max_length=24)
    instructions: str = Field(min_length=4, max_length=4000)
    enabled: bool = True


class ReusableItemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    path: str = Field(min_length=1, max_length=200)
    signature: str = Field(default="", max_length=240)
    purpose: str = Field(default="", max_length=300)
    source: str = Field(default="manual", max_length=24)


class ProjectStandardsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engineering_rules: str = Field(default="", max_length=8000)
    business_rules: str = Field(default="", max_length=8000)
    enabled_skill_ids: list[str] = Field(default_factory=list, max_length=30)
    auto_match_skills: bool = True
    reusable_catalog: list[ReusableItemPayload] = Field(default_factory=list, max_length=80)
    reason: str = Field(default="通过管理后台更新项目规范、Skill 装配与公共方法库", min_length=2, max_length=300)


class ProjectStandardsScanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_save: bool = False
    prune_stale_auto: bool = False


@router.get("/skills")
def product_list_skills():
    """List curated built-in and custom platform Engineering Skills (FR-001)."""
    from . import engineering_assets
    return {"items": engineering_assets.load_skill_library()}


@router.post("/skills")
def product_upsert_skill(body: SkillUpsertPayload, request: Request):
    """Create or update a platform Engineering Skill (or override/toggle a built-in Skill)."""
    from . import engineering_assets
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        saved = engineering_assets.upsert_skill(body.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"保存 Skill 失败: {exc}") from None
    if product_runtime.enabled():
        try:
            from psycopg.types.json import Jsonb
            with _product_db("control") as conn:
                conn.execute(
                    "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,1,'console.skill.save','ok',%s)",
                    (str(actor), Jsonb({"skill_id": saved["id"], "name": saved["name"], "enabled": saved["enabled"]})),
                )
        except Exception:
            pass
    return {"ok": True, "item": saved, "items": engineering_assets.load_skill_library(), "message": f"已保存平台 Skill「{saved['name']}」"}


@router.delete("/skills/{skill_id}")
def product_delete_skill(skill_id: str):
    """Delete a custom Skill or restore a built-in Skill to default content."""
    from . import engineering_assets
    try:
        res = engineering_assets.delete_skill(skill_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    msg = f"已将内置 Skill「{res['id']}」恢复默认配置" if res.get("reset_builtin") else f"已删除自定义 Skill「{res['id']}」"
    return {"ok": True, "items": engineering_assets.load_skill_library(), "message": msg}


@router.get("/projects/{project_id}/standards")
def product_get_project_standards(project_id: int):
    """Fetch per-project engineering/business rules, mounted Skills, and reusable method catalog."""
    from . import engineering_assets
    rows = _db_query(
        f"""
        SELECT p.id, p.gitlab_project_id, p.path, p.label,
               h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目不存在")
    proj = rows[0]
    cfg = proj.get("current_config") or {}
    std = engineering_assets.normalize_project_standards(cfg.get("engineering_standards"))
    skills = engineering_assets.load_skill_library()
    repo_role = engineering_assets.infer_repo_role(str(proj["label"]), str(proj["path"]))
    return {
        "project": {
            "id": int(proj["id"]),
            "gitlab_project_id": int(proj["gitlab_project_id"]),
            "path": proj["path"],
            "label": proj["label"],
            "config_version": int(proj["config_version"]),
            "default_branch": str(cfg.get("default_branch") or "main"),
            "repo_role": repo_role,
        },
        "standards": std,
        "skills": skills,
    }


@router.post("/projects/{project_id}/standards")
def product_save_project_standards(project_id: int, body: ProjectStandardsPayload, request: Request):
    """Persist per-project engineering/business rules, Skills, and reusable catalog as a new config revision."""
    from . import engineering_assets
    actor = getattr(request.state, "console_user", None) or "admin"
    rows = _db_query(
        f"""
        SELECT p.id, p.label, h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目配置不存在，请先完成项目登记")
    old_ver = int(rows[0]["config_version"])
    new_ver = old_ver + 1
    std_clean = engineering_assets.normalize_project_standards({
        "engineering_rules": body.engineering_rules,
        "business_rules": body.business_rules,
        "enabled_skill_ids": body.enabled_skill_ids,
        "auto_match_skills": body.auto_match_skills,
        "reusable_catalog": [x.model_dump() for x in body.reusable_catalog],
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })
    new_config = {**(rows[0]["current_config"] or {}), "engineering_standards": std_clean}
    reason = body.reason.strip()

    if product_runtime.enabled():
        from psycopg.types.json import Jsonb
        with _product_db("control") as conn:
            conn.execute(
                "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                "VALUES(%s,%s,%s,0,%s,%s)",
                (int(project_id), new_ver, Jsonb(new_config), str(actor), reason),
            )
            conn.execute(
                "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                (new_ver, int(project_id)),
            )
            conn.execute(
                "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) "
                "VALUES(0,%s,%s,'console.standards.update','ok',%s)",
                (
                    str(actor),
                    int(project_id),
                    Jsonb({
                        "version": new_ver,
                        "skills_count": len(std_clean["enabled_skill_ids"]),
                        "catalog_count": len(std_clean["reusable_catalog"]),
                        "has_engineering_rules": bool(std_clean["engineering_rules"]),
                        "has_business_rules": bool(std_clean["business_rules"]),
                        "reason": reason,
                    }),
                ),
            )
    return {
        "ok": True,
        "version": new_ver,
        "standards": std_clean,
        "message": f"已保存项目「{rows[0]['label']}」的工程规范、Skill 装配与公共方法库（版本 v{new_ver}）",
    }


@router.post("/projects/{project_id}/standards/scan")
def product_scan_project_reusable_catalog(project_id: int, body: ProjectStandardsScanPayload, request: Request):
    """Scan the repository's default branch on GitLab to extract reusable functions/methods."""
    from . import engineering_assets, requirement_engine
    actor = getattr(request.state, "console_user", None) or "admin"
    rows = _db_query(
        f"""
        SELECT p.id, p.gitlab_project_id, p.path, p.label,
               h.version AS config_version, r.config AS current_config
        FROM projects p
        JOIN project_config_heads h ON h.project_id = p.id
        JOIN project_config_revisions r ON r.project_id = p.id AND r.version = h.version
        WHERE p.id = {int(project_id)}
        """
    )
    if not rows:
        raise HTTPException(404, "项目不存在")
    proj = rows[0]
    cfg = proj.get("current_config") or {}
    gpid = int(proj["gitlab_project_id"])
    default_branch = str(cfg.get("default_branch") or "main")
    allowed_paths = list(cfg.get("allowed_paths") or [])
    files = requirement_engine._gitlab_repo_files(gpid, default_branch, allowed_paths=allowed_paths or None)
    scanned = engineering_assets.scan_reusable_catalog(files, source_tag="auto_scanned")
    existing_std = engineering_assets.normalize_project_standards(cfg.get("engineering_standards"))
    merged, added_count = engineering_assets.merge_reusable_catalogs(
        existing_std["reusable_catalog"],
        scanned,
        prune_stale_auto=body.prune_stale_auto,
    )
    saved_ver = int(proj["config_version"])
    if body.auto_save:
        updated_std = {
            **existing_std,
            "reusable_catalog": merged,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        new_ver = saved_ver + 1
        new_config = {**cfg, "engineering_standards": updated_std}
        if product_runtime.enabled():
            from psycopg.types.json import Jsonb
            with _product_db("control") as conn:
                conn.execute(
                    "INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason) "
                    "VALUES(%s,%s,%s,0,%s,%s)",
                    (int(project_id), new_ver, Jsonb(new_config), str(actor), f"自动扫描仓库 {default_branch} 更新公共方法资产库"),
                )
                conn.execute(
                    "UPDATE project_config_heads SET version=%s WHERE project_id=%s",
                    (new_ver, int(project_id)),
                )
                saved_ver = new_ver
    return {
        "ok": True,
        "scanned_files": len(files),
        "discovered_count": len(scanned),
        "added_count": added_count,
        "reusable_catalog": merged,
        "version": saved_ver,
        "message": f"已扫描 {len(files)} 个源码文件，识别 {len(scanned)} 个公共方法（新增 {added_count} 条，保留人工说明）",
    }


# ======================== FR-003 (Phase B): Independent Verification Runner ========================

class RunVerificationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sync: bool = False
    e2e_jenkins_job: str = Field(default="", max_length=160)


@router.get("/requirements/{req_id}/verify")
def v2_list_verification_runs(req_id: UUID):
    from . import verify_runner
    return {"items": verify_runner.list_verification_runs(str(req_id), limit=12)}


@router.post("/requirements/{req_id}/verify")
def v2_start_verification(req_id: UUID, body: RunVerificationPayload, request: Request):
    from . import verify_runner
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        run_obj = verify_runner.start_verification_run(
            str(req_id),
            actor_name=str(actor),
            sync=body.sync,
            e2e_jenkins_job=body.e2e_jenkins_job,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"启动 Phase B 验证失败: {exc}") from None
    msg = run_obj.get("summary") or "已提交 Phase B 独立集成验证任务"
    return {"ok": True, "run": run_obj, "detail": _scoped_detail(str(req_id), request), "message": msg}


@router.post("/requirements/{req_id}/verify/remediate")
def v2_remediate_verification(req_id: UUID, request: Request):
    from . import verify_runner
    role = getattr(request.state, "console_role", "admin")
    if role == "qa":
        raise HTTPException(403, "请由研发负责人或管理员确认后触发 AI 带证据自愈")
    actor = getattr(request.state, "console_user", None) or "admin"
    try:
        res = verify_runner.remediate_failed_verification(str(req_id), actor_name=str(actor))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "detail": _scoped_detail(str(req_id), request), "message": res.get("evidence_summary") or "已携带运行态失败证据启动 AI 自愈"}


# ======================== FR-002: Durable v2 Worker Queue & Sandbox Observability ========================

@router.get("/v2-queue/status")
def v2_durable_queue_status():
    """Expose PostgreSQL durable v2 worker queue metrics & recent jobs (FR-002)."""
    from . import v2_queue
    return v2_queue.queue_stats()


@router.get("/llm-usage")
def product_llm_usage(
    days: int = Query(default=7, ge=1, le=90),
    requirement_id: str | None = Query(default=None),
):
    """Return aggregated LLM token consumption, cache hit rate, model tier split, and recent calls."""
    from . import requirement_engine
    return requirement_engine.get_llm_usage_summary(days=days, requirement_id=requirement_id)


class FeishuDocPreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=20000)


@router.post("/feishu-doc/preview")
def product_feishu_doc_preview(body: FeishuDocPreviewPayload):
    """FR-007: Preview Feishu Cloud Doc / Wiki links detected in text before creating a requirement."""
    from . import feishu_multimodal
    settings = _load_system_settings()
    refs = feishu_multimodal.extract_feishu_doc_refs(body.text)
    if not refs:
        return {"ok": True, "docs": [], "message": "未在输入中检测到飞书云文档或知识库链接（feishu.cn/docx 或 /wiki）"}
    docs = [feishu_multimodal.fetch_feishu_doc(ref, settings) for ref in refs]
    ok_cnt = sum(1 for d in docs if d.get("ok"))
    return {
        "ok": ok_cnt > 0,
        "docs": [
            {
                "url": d.get("url"),
                "title": d.get("title"),
                "ok": bool(d.get("ok")),
                "chars": int(d.get("chars") or 0),
                "preview": str(d.get("content") or "")[:300],
                "error": str(d.get("error") or ""),
            }
            for d in docs
        ],
        "message": f"成功读取 {ok_cnt}/{len(docs)} 篇飞书文档" if ok_cnt else (docs[0].get("error") or "飞书文档读取失败"),
    }
