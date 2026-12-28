"""FR-003 (Phase B): Queued Independent Verification Runner, Live Integration/E2E Checks & Evidence Remediation.

Implements:
1. Version-controlled `.fde/verify.yaml` / `.fde/verify.json` loader (with smart zero-config synthesis from project config & api_contract)
2. Single-concurrency queued verification runner (`max_workers=1`) with idempotent run tracking per immutable Candidate (C1/C2...)
3. Real Readiness Probes (HTTP status + body content, not bare TCP) + Live API Integration & Boundary Checks + Optional Jenkins/Playwright E2E trigger
4. Explicit Acceptance Criteria (AC-1..AC-N) <-> Verification Check binding matrix with anti-relaxation coverage reporting
5. Structured runtime failure evidence remediation back to AI coding worker (producing a fresh Candidate)
6. Immutable Delivery & Rollback Orchestration Manifest per verified Candidate
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import product_runtime


# Single-concurrency verification queue to protect low-CPU control plane hosts
_VERIFY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fde-verify-runner")
_ACTIVE_RUN_LOCK = threading.Lock()
_ACTIVE_RUN_KEYS: dict[str, str] = {}  # (req_id:cand_id) -> run_id


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_verify_config_text(path: str, raw_text: str) -> dict[str, Any]:
    """Parse `.fde/verify.json` or `.fde/verify.yaml` cleanly (uses PyYAML if available, else JSON/minimal YAML)."""
    txt = str(raw_text or "").strip()
    if not txt:
        return {}
    if path.endswith(".json") or txt.startswith("{"):
        try:
            obj = json.loads(txt)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    try:
        import yaml  # type: ignore
        obj = yaml.safe_load(txt)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        # Minimal fallback for simple YAML with JSON-like values
        try:
            obj = json.loads(txt)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}


def _derive_backend_base(front_preview_url: str, sub_cfgs: list[dict[str, Any]]) -> str:
    """Derive live test backend URL from explicit config or known FDE/JTB test portal port pairing."""
    for sc in sub_cfgs:
        u = str(sc.get("test_api_base_url") or "").strip().rstrip("/")
        if u:
            return u
    # Standard pilot pairing: frontend :18180 -> backend :18181; :18380 -> :18381
    parsed = urllib.parse.urlparse(front_preview_url)
    if parsed.scheme and parsed.hostname and parsed.port:
        if parsed.port in (18180, 18280, 18380, 18480):
            return f"{parsed.scheme}://{parsed.hostname}:{parsed.port + 1}"
    return front_preview_url.rstrip("/")


def build_verification_plan(
    req: dict[str, Any],
    subs: list[dict[str, Any]],
    candidate: dict[str, Any] | None,
    repo_verify_configs: list[tuple[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Assemble effective Phase B verification plan from `.fde/verify.yaml` + project configs + api_contract."""
    readiness_probes: list[dict[str, Any]] = []
    api_checks: list[dict[str, Any]] = []
    e2e_checks: list[dict[str, Any]] = []
    browser_ui_checks: list[dict[str, Any]] = []
    config_sources: list[str] = []

    # 1. Load declared version-controlled `.fde/verify.yaml` / `.fde/verify.json` first
    for src_label, vcfg in (repo_verify_configs or []):
        if not isinstance(vcfg, dict) or not vcfg:
            continue
        config_sources.append(src_label)
        for p in (vcfg.get("readiness_probes") or []):
            if isinstance(p, dict) and p.get("url"):
                readiness_probes.append({
                    "name": str(p.get("name") or f"就绪探针 ({src_label})"),
                    "url": str(p["url"]).strip(),
                    "expect_status": int(p.get("expect_status") or 200),
                    "expect_contains": str(p.get("expect_contains") or ""),
                    "target_role": str(p.get("target_role") or "all"),
                    "source": src_label,
                })
        for chk in (vcfg.get("api_checks") or []):
            if isinstance(chk, dict) and chk.get("url"):
                api_checks.append({
                    "name": str(chk.get("name") or "接口检查"),
                    "ac_id": str(chk.get("ac_id") or ""),
                    "method": str(chk.get("method") or "GET").upper(),
                    "url": str(chk["url"]).strip(),
                    "headers": chk.get("headers") if isinstance(chk.get("headers"), dict) else {},
                    "body": chk.get("body"),
                    "expect_status": chk.get("expect_status", 200),
                    "expect_json_keys": list(chk.get("expect_json_keys") or []),
                    "expect_contains": str(chk.get("expect_contains") or ""),
                    "source": src_label,
                })
        for e2e in (vcfg.get("e2e_checks") or []):
            if isinstance(e2e, dict):
                e2e_checks.append({
                    "name": str(e2e.get("name") or "浏览器 E2E 回归"),
                    "ac_id": str(e2e.get("ac_id") or ""),
                    "jenkins_job": str(e2e.get("jenkins_job") or "").strip(),
                    "url": str(e2e.get("url") or "").strip(),
                    "source": src_label,
                })
        for bui in (vcfg.get("browser_ui_checks") or []):
            if isinstance(bui, dict) and bui.get("url"):
                browser_ui_checks.append({
                    "name": str(bui.get("name") or f"浏览器渲染与控制台自检 ({src_label})"),
                    "url": str(bui["url"]).strip(),
                    "expect_text": str(bui.get("expect_text") or ""),
                    "ac_id": str(bui.get("ac_id") or ""),
                    "source": src_label,
                })

    # 2. Smart zero-config synthesis when repo hasn't committed `.fde/verify.yaml`
    sub_cfgs = [dict(s.get("project_config") or {}) for s in subs]
    preview_urls: list[tuple[str, str]] = []
    for s in subs:
        cfg = s.get("project_config") or {}
        purl = str(cfg.get("test_preview_url") or "").strip()
        if purl and not any(u == purl for _, u in preview_urls):
            preview_urls.append((str(s.get("project_label") or f"项目#{s['project_id']}"), purl))
        e2e_job = str(cfg.get("e2e_jenkins_job") or "").strip()
        if e2e_job and not any(x.get("jenkins_job") == e2e_job for x in e2e_checks):
            e2e_checks.append({
                "name": f"{s.get('project_label')} 浏览器 E2E Jenkins 流水线",
                "ac_id": "AC-1",
                "jenkins_job": e2e_job,
                "url": purl,
                "source": "project_config",
            })

    if not readiness_probes:
        for lbl, purl in preview_urls:
            readiness_probes.append({
                "name": f"{lbl} 前端页面就绪探针",
                "url": purl,
                "expect_status": 200,
                "expect_contains": "<html",
                "target_role": "frontend",
                "source": "auto_synthesized",
            })
            api_base = _derive_backend_base(purl, sub_cfgs)
            if api_base and api_base != purl.rstrip("/"):
                readiness_probes.append({
                    "name": "后端服务健康探针 (/api/health)",
                    "url": f"{api_base}/api/health",
                    "expect_status": 200,
                    "expect_contains": "",
                    "target_role": "backend",
                    "source": "auto_synthesized",
                })

    contract = req.get("api_contract") if isinstance(req.get("api_contract"), dict) else {}
    ac_list = req.get("acceptance_criteria") if isinstance(req.get("acceptance_criteria"), list) else []
    first_ac_id = str((ac_list[0] or {}).get("id") or "AC-1") if ac_list and isinstance(ac_list[0], dict) else "AC-1"

    if not api_checks and preview_urls:
        api_base = _derive_backend_base(preview_urls[0][1], sub_cfgs)
        endpoints = contract.get("endpoints") if isinstance(contract.get("endpoints"), list) else []
        for idx, ep in enumerate(endpoints[:5]):
            if not isinstance(ep, dict):
                continue
            method = str(ep.get("method") or "GET").upper()
            ep_path = str(ep.get("path") or "").strip()
            if not ep_path.startswith("/"):
                continue
            full_url = f"{api_base}{ep_path}"
            ac_id = str((ac_list[min(idx, len(ac_list) - 1)] or {}).get("id") or first_ac_id) if ac_list else first_ac_id
            if method == "GET":
                api_checks.append({
                    "name": f"联调查询接口 {method} {ep_path}",
                    "ac_id": ac_id,
                    "method": "GET",
                    "url": full_url,
                    "headers": {},
                    "body": None,
                    "expect_status": [200, 401],
                    "expect_json_keys": [],
                    "expect_contains": "",
                    "source": "api_contract",
                })
            elif method in ("POST", "PUT", "PATCH"):
                # Safe non-destructive contract validation check: send empty payload to confirm endpoint is live & validates input (400/401/422)
                api_checks.append({
                    "name": f"联调接口契约边界拦截校验 {method} {ep_path} (空负载拒收)",
                    "ac_id": ac_id,
                    "method": method,
                    "url": full_url,
                    "headers": {"Content-Type": "application/json"},
                    "body": {},
                    "expect_status": [400, 401, 422],
                    "expect_json_keys": [],
                    "expect_contains": "",
                    "source": "api_contract",
                })

    # 3. Build Delivery & Rollback Orchestration Manifest
    ordered_subs = sorted(subs, key=lambda s: (int(s.get("deploy_order") or 20), int(s.get("project_id") or 0)))
    delivery_manifest = {
        "requirement_code": str(req.get("code") or ""),
        "candidate_no": int(candidate["candidate_no"]) if candidate else None,
        "candidate_id": str(candidate["id"]) if candidate else "",
        "contract_version": int(req.get("contract_version") or 1),
        "deploy_sequence": [
            {
                "deploy_order": int(s.get("deploy_order") or 20),
                "project_id": int(s["project_id"]),
                "project_label": str(s.get("project_label") or ""),
                "branch": str(s.get("branch_name") or ""),
                "verified_sha": str(s.get("current_head_sha") or "")[:12],
                "base_main_sha": str(s.get("base_main_sha") or "")[:12],
                "test_job": str((s.get("project_config") or {}).get("test_jenkins_job") or ""),
                "prod_job": str((s.get("project_config") or {}).get("prod_jenkins_job") or ""),
            }
            for s in ordered_subs
        ],
        "rollback_sequence": [
            {
                "step": i + 1,
                "project_label": str(s.get("project_label") or ""),
                "revert_to_sha": str(s.get("base_main_sha") or "")[:12],
                "action": f"将 main 回退至基线 {str(s.get('base_main_sha') or 'HEAD~1')[:8]} 并重跑 {(s.get('project_config') or {}).get('prod_jenkins_job') or '生产部署流水线'}",
            }
            for i, s in enumerate(reversed(ordered_subs))
        ],
    }

    if not browser_ui_checks:
        for lbl, purl in preview_urls:
            browser_ui_checks.append({
                "name": f"{lbl} 真实浏览器渲染与控制台自检",
                "url": purl,
                "expect_text": "",
                "ac_id": "",
                "source": "auto_synthesized",
            })

    return {
        "config_sources": config_sources or ["auto_synthesized (未检出 .fde/verify.yaml，按项目配置与锁定契约自动推导)"],
        "readiness_probes": readiness_probes,
        "api_checks": api_checks,
        "e2e_checks": e2e_checks,
        "browser_ui_checks": browser_ui_checks,
        "delivery_manifest": delivery_manifest,
    }


def _attachments_dir() -> Path:
    if product_runtime.enabled():
        d = Path("/etc/fde/console/attachments")
    else:
        d = Path(__file__).resolve().parents[1] / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _run_browser_ui_check(
    url: str,
    *,
    name: str,
    expect_text: str = "",
    ac_id: str = "",
    source: str = "",
    timeout_ms: int = 18000,
) -> dict[str, Any]:
    """FR-008: Open live frontend URL in headless Chromium, detect blank page / JS console errors / failed HTTP, and save screenshot."""
    t0 = time.monotonic()
    base_res = {
        "name": name,
        "url": url,
        "ac_id": ac_id,
        "source": source,
        "passed": True,
        "skipped": False,
        "page_title": "",
        "latency_ms": 0,
        "console_errors": [],
        "page_errors": [],
        "failed_requests": [],
        "screenshot_url": "",
        "error": "",
    }
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return {
            **base_res,
            "skipped": True,
            "error": "当前容器未安装 Playwright，已跳过浏览器视觉巡检",
        }

    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []
    screenshot_url = ""
    page_title = ""
    body_text_len = 0
    err_msg = ""

    try:
        with sync_playwright() as pw:
            pw_home = Path("/tmp/fde-chromium-home")
            (pw_home / ".config").mkdir(parents=True, exist_ok=True)
            (pw_home / ".cache").mkdir(parents=True, exist_ok=True)
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-crash-reporter",
                ],
                "env": {
                    **os.environ,
                    "HOME": str(pw_home),
                    "XDG_CONFIG_HOME": str(pw_home / ".config"),
                    "XDG_CACHE_HOME": str(pw_home / ".cache"),
                },
            }
            for cand in (
                os.getenv("FDE_CHROMIUM_PATH", "").strip(),
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                "/usr/bin/google-chrome",
            ):
                if cand and Path(cand).is_file():
                    launch_kwargs["executable_path"] = cand
                    break
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800}, ignore_https_errors=True)
                page = context.new_page()
                page.on(
                    "console",
                    lambda msg: console_errors.append(str(msg.text)[:240])
                    if msg.type == "error" and len(console_errors) < 10
                    else None,
                )
                page.on(
                    "pageerror",
                    lambda exc: page_errors.append(str(exc)[:240])
                    if len(page_errors) < 10
                    else None,
                )
                page.on(
                    "response",
                    lambda resp: failed_requests.append(f"HTTP {resp.status} {resp.url[:160]}")
                    if resp.status >= 400
                    and not resp.url.rstrip("/").endswith("/favicon.ico")
                    and len(failed_requests) < 10
                    else None,
                )
                try:
                    page.goto(url, wait_until="load", timeout=timeout_ms)
                except Exception:
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # Wait for SPA hydration (Vue/React mount) instead of failing early on empty root div
                try:
                    page.wait_for_function(
                        "() => document.body && document.body.innerText && document.body.innerText.trim().length > 0",
                        timeout=8000,
                    )
                except Exception:
                    pass
                page.wait_for_timeout(800)
                page_title = str(page.title() or "").strip()
                try:
                    body_text = str(page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText.trim() : ''") or "")
                except Exception:
                    body_text = ""
                body_text_len = len(body_text)

                # Capture crisp hero screenshot into FDE attachments dir
                try:
                    fname = f"{uuid4().hex}.png"
                    target = _attachments_dir() / fname
                    page.screenshot(path=str(target), full_page=False)
                    if target.is_file() and target.stat().st_size > 0:
                        screenshot_url = f"/api/product/attachments/{fname}"
                except Exception:
                    screenshot_url = ""

                if body_text_len == 0:
                    err_msg = "页面渲染为空白（document.body.innerText 为空，疑似白屏或前端入口崩溃）"
                elif expect_text and expect_text.lower() not in body_text.lower():
                    err_msg = f"渲染后的页面文本未包含期望内容 `{expect_text}`"
                elif page_errors:
                    err_msg = f"捕获 {len(page_errors)} 条未处理 JS 异常：{page_errors[0]}"
                elif console_errors:
                    err_msg = f"捕获 {len(console_errors)} 条浏览器控制台报错：{console_errors[0]}"
                elif failed_requests:
                    err_msg = f"捕获 {len(failed_requests)} 条失败请求：{failed_requests[0]}"
            finally:
                browser.close()
    except Exception as exc:
        err_msg = f"浏览器巡检执行失败：{type(exc).__name__}: {exc}"

    return {
        **base_res,
        "passed": not bool(err_msg),
        "page_title": page_title,
        "body_text_len": body_text_len,
        "latency_ms": int((time.monotonic() - t0) * 1000),
        "console_errors": console_errors,
        "page_errors": page_errors,
        "failed_requests": failed_requests,
        "screenshot_url": screenshot_url,
        "error": err_msg,
    }


def _http_probe(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    timeout: float = 8.0,
) -> tuple[int, str, int, str]:
    """Execute one real HTTP request with proxy disabled; return (status_code, body_text, latency_ms, error_str)."""
    t0 = time.monotonic()
    req_headers = {"User-Agent": "fde-verify-runner/1.0", **(headers or {})}
    data_bytes: bytes | None = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        else:
            data_bytes = str(body).encode("utf-8")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(32768).decode("utf-8", errors="replace")
            return int(resp.status), raw, int((time.monotonic() - t0) * 1000), ""
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(16384).decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return int(exc.code), raw, int((time.monotonic() - t0) * 1000), ""
    except Exception as exc:
        return 0, "", int((time.monotonic() - t0) * 1000), f"{type(exc).__name__}: {exc}"


def _status_matches(actual: int, expected: Any) -> bool:
    if actual <= 0:
        return False
    if isinstance(expected, list):
        return actual in [int(x) for x in expected]
    return actual == int(expected)


def _persist_verify_run(req_id: str, project_id: int, actor_name: str, run_obj: dict[str, Any]) -> None:
    from . import requirement_engine
    with requirement_engine._db("control") as conn:
        conn.execute(
            "INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,%s,%s,'v2.verify_run',%s,%s)",
            (
                actor_name,
                int(project_id or 1),
                "ok" if run_obj.get("status") == "passed" else ("error" if run_obj.get("status") == "failed" else "ok"),
                Jsonb(run_obj),
            ),
        )


def list_verification_runs(req_id: str, *, limit: int = 12) -> list[dict[str, Any]]:
    from . import requirement_engine
    with requirement_engine._db("console") as conn:
        rows = conn.execute(
            """
            SELECT data, created_at
            FROM audit_logs
            WHERE action = 'v2.verify_run' AND data->>'requirement_id' = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (str(req_id), int(limit)),
        ).fetchall()
    # Deduplicate by run_id keeping latest snapshot (since queued -> passed/failed appends updates)
    seen: set[str] = set()
    runs: list[dict[str, Any]] = []
    for r in rows:
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        rid = str(d.get("run_id") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        runs.append(d)
    return runs


def _execute_verification_run(
    req_id: str,
    run_id: str,
    actor_name: str,
    e2e_jenkins_job_override: str = "",
) -> dict[str, Any]:
    from . import requirement_engine
    t0 = time.monotonic()
    started_at = _iso_now()
    active_key = ""
    try:
        with requirement_engine._db("console") as conn:
            req = conn.execute("SELECT * FROM requirements WHERE id = %s", (req_id,)).fetchone()
            if not req:
                raise ValueError("需求单不存在")
            subs = conn.execute(
                """
                SELECT s.*, p.gitlab_project_id, p.label AS project_label, p.path AS project_path,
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
            cand = None
            if req.get("active_candidate_id"):
                cand = conn.execute(
                    "SELECT * FROM requirement_candidates WHERE id = %s",
                    (str(req["active_candidate_id"]),),
                ).fetchone()

        subs_list = [dict(s) for s in subs]
        cand_dict = dict(cand) if cand else None
        cand_id = str(cand_dict["id"]) if cand_dict else "no-candidate"
        active_key = f"{req_id}:{cand_id}"
        primary_pid = int(subs_list[0]["project_id"]) if subs_list else 1

        # Best-effort load `.fde/verify.yaml` or `.fde/verify.json` from each candidate repo
        repo_vconfigs: list[tuple[str, dict[str, Any]]] = []
        for s in subs_list:
            gpid = int(s["gitlab_project_id"])
            ref = str(s.get("current_head_sha") or (s.get("project_config") or {}).get("default_branch") or "main")
            for vpath in (".fde/verify.yaml", ".fde/verify.yml", ".fde/verify.json"):
                enc_p = urllib.parse.quote(vpath, safe="")
                st_f, fdata = requirement_engine._gitlab_api(
                    "GET", f"/api/v4/projects/{gpid}/repository/files/{enc_p}/raw?ref={urllib.parse.quote(ref, safe='')}"
                )
                if st_f == 200 and isinstance(fdata, str) and fdata.strip():
                    parsed_vc = _parse_verify_config_text(vpath, fdata)
                    if parsed_vc:
                        repo_vconfigs.append((f"{s['project_label']}:{vpath}", parsed_vc))
                        break

        plan = build_verification_plan(dict(req), subs_list, cand_dict, repo_vconfigs)
        if e2e_jenkins_job_override.strip():
            plan["e2e_checks"].append({
                "name": f"手动指定 E2E 流水线 ({e2e_jenkins_job_override.strip()})",
                "ac_id": "AC-1",
                "jenkins_job": e2e_jenkins_job_override.strip(),
                "url": "",
                "source": "manual_override",
            })

        # Stage 1: Execute Readiness Probes (+ automatic frontend static asset verification on HTML portals)
        probe_results: list[dict[str, Any]] = []
        discovered_asset_urls: list[tuple[str, str]] = []
        for probe in plan["readiness_probes"]:
            st_code, body_txt, lat_ms, err = _http_probe("GET", probe["url"], timeout=8.0)
            ok = not err and _status_matches(st_code, probe["expect_status"])
            if ok and probe.get("expect_contains"):
                if probe["expect_contains"].lower() not in body_txt.lower():
                    ok = False
                    err = f"响应体未包含期望片段 `{probe['expect_contains']}`"
            if not ok and not err:
                err = f"期望 HTTP {probe['expect_status']}，实际返回 HTTP {st_code}"
            probe_results.append({
                **probe,
                "passed": ok,
                "http_status": st_code,
                "latency_ms": lat_ms,
                "error": err,
                "response_excerpt": body_txt[:240] if not ok else "",
            })
            if ok and probe.get("target_role") == "frontend" and "<html" in body_txt.lower():
                for m in re.finditer(r"""(?:src|href)=["']([^"'#?]+\.(?:js|css))["']""", body_txt, re.IGNORECASE):
                    rel_asset = m.group(1).strip()
                    if rel_asset.startswith(("http://", "https://", "//")):
                        continue
                    asset_url = urllib.parse.urljoin(probe["url"].rstrip("/") + "/", rel_asset)
                    if not any(u == asset_url for _, u in discovered_asset_urls):
                        discovered_asset_urls.append((rel_asset, asset_url))

        for rel_asset, asset_url in discovered_asset_urls[:6]:
            st_a, _, lat_a, err_a = _http_probe("GET", asset_url, timeout=6.0)
            ok_a = not err_a and st_a == 200
            probe_results.append({
                "name": f"前端静态资源加载校验 ({rel_asset})",
                "url": asset_url,
                "expect_status": 200,
                "expect_contains": "",
                "target_role": "frontend",
                "source": "html_asset_probe",
                "passed": ok_a,
                "http_status": st_a,
                "latency_ms": lat_a,
                "error": err_a or ("" if ok_a else f"静态资源返回 HTTP {st_a}"),
                "response_excerpt": "",
            })

        # Stage 2: Execute Live API Integration & Boundary Checks
        api_results: list[dict[str, Any]] = []
        for chk in plan["api_checks"]:
            st_code, body_txt, lat_ms, err = _http_probe(
                chk["method"],
                chk["url"],
                headers=chk.get("headers") or {},
                body=chk.get("body"),
                timeout=8.0,
            )
            ok = not err and _status_matches(st_code, chk["expect_status"])
            if ok and chk.get("expect_json_keys"):
                try:
                    jobj = json.loads(body_txt)
                    missing = [k for k in chk["expect_json_keys"] if not isinstance(jobj, dict) or k not in jobj]
                    if missing:
                        ok = False
                        err = f"JSON 响应缺少契约字段：{', '.join(missing)}"
                except Exception:
                    ok = False
                    err = "响应体不是合法 JSON"
            if ok and chk.get("expect_contains") and chk["expect_contains"].lower() not in body_txt.lower():
                ok = False
                err = f"响应体未包含 `{chk['expect_contains']}`"
            if not ok and not err:
                err = f"期望 HTTP {chk['expect_status']}，实际返回 HTTP {st_code}"
            api_results.append({
                "name": chk["name"],
                "ac_id": chk.get("ac_id") or "",
                "method": chk["method"],
                "url": chk["url"],
                "expect_status": chk["expect_status"],
                "passed": ok,
                "http_status": st_code,
                "latency_ms": lat_ms,
                "error": err,
                "response_excerpt": body_txt[:280] if not ok else "",
                "source": chk.get("source") or "",
            })

        # Stage 3: Trigger optional Browser E2E Jenkins Job (if configured)
        e2e_results: list[dict[str, Any]] = []
        for e2e in plan["e2e_checks"]:
            jname = str(e2e.get("jenkins_job") or "").strip()
            if jname:
                jres = requirement_engine._trigger_jenkins_job(
                    jname,
                    {
                        "REQ_CODE": str(req["code"]),
                        "CANDIDATE_NO": str(cand_dict["candidate_no"]) if cand_dict else "",
                        "TARGET_URL": str(e2e.get("url") or ""),
                    },
                )
                e2e_results.append({
                    **e2e,
                    "passed": bool(jres.get("triggered")),
                    "mode": jres.get("mode") or "jenkins",
                    "detail": jres.get("job_url") or jres.get("message") or "",
                    "error": "" if jres.get("triggered") else str(jres.get("message") or "E2E 流水线触发失败"),
                })

        # Stage 3b: FR-008 Headless Browser Visual Rendering & Console/Network Self-Check
        browser_ui_results: list[dict[str, Any]] = []
        for bui in (plan.get("browser_ui_checks") or [])[:3]:
            browser_ui_results.append(
                _run_browser_ui_check(
                    bui["url"],
                    name=bui["name"],
                    expect_text=str(bui.get("expect_text") or ""),
                    ac_id=str(bui.get("ac_id") or ""),
                    source=str(bui.get("source") or ""),
                )
            )
        active_browser_ui = [b for b in browser_ui_results if not b.get("skipped")]

        # Stage 4: Build Explicit AC <-> Verification Matrix (Anti-Relaxation Gate)
        ac_list = req.get("acceptance_criteria") if isinstance(req.get("acceptance_criteria"), list) else []
        ac_matrix: list[dict[str, Any]] = []
        for idx, ac in enumerate(ac_list, 1):
            ac_id = str(ac.get("id") or f"AC-{idx}") if isinstance(ac, dict) else f"AC-{idx}"
            ac_text = str(ac.get("text") or ac) if isinstance(ac, dict) else str(ac)
            bound_apis = [a for a in api_results if a.get("ac_id") == ac_id]
            bound_e2es = [e for e in e2e_results if e.get("ac_id") == ac_id]
            all_bound = bound_apis + bound_e2es
            if all_bound:
                st_ac = "passed" if all(x.get("passed") for x in all_bound) else "failed"
                evidence = "；".join(
                    f"{x['name']}: {'通过' if x.get('passed') else x.get('error') or '失败'}"
                    for x in all_bound
                )
            elif probe_results and all(p["passed"] for p in probe_results):
                st_ac = "manual_qa"
                evidence = "环境探针已就绪，待 QA 在测试环境完成交互行为核验"
            elif probe_results:
                st_ac = "blocked"
                evidence = "前置环境就绪探针未通过，无法开展验收"
            else:
                st_ac = "manual_qa"
                evidence = "未配置自动化探针地址，需 QA 人工核验"
            ac_matrix.append({
                "ac_id": ac_id,
                "text": ac_text[:240],
                "status": st_ac,
                "bound_count": len(all_bound),
                "evidence": evidence[:300],
            })

        total_checks = len(probe_results) + len(api_results) + len(e2e_results) + len(active_browser_ui)
        failed_checks = (
            [p for p in probe_results if not p["passed"]]
            + [a for a in api_results if not a["passed"]]
            + [e for e in e2e_results if not e["passed"]]
            + [b for b in active_browser_ui if not b["passed"]]
        )
        overall_passed = total_checks > 0 and len(failed_checks) == 0
        final_status = "passed" if overall_passed else ("warning" if total_checks == 0 else "failed")
        duration_ms = int((time.monotonic() - t0) * 1000)

        summary = (
            f"Phase B 独立集成验证全部通过（{total_checks}/{total_checks} 项探针、接口与浏览器视觉巡检通过，耗时 {duration_ms}ms）"
            if final_status == "passed"
            else (
                "未配置测试环境预览地址或 .fde/verify.yaml，仅生成验收条件矩阵"
                if final_status == "warning"
                else f"Phase B 验证发现 {len(failed_checks)}/{total_checks} 项异常，可一键携带运行态证据打回 AI 自愈"
            )
        )

        run_obj = {
            "run_id": run_id,
            "requirement_id": str(req_id),
            "requirement_code": str(req["code"]),
            "candidate_id": str(cand_dict["id"]) if cand_dict else "",
            "candidate_no": int(cand_dict["candidate_no"]) if cand_dict else None,
            "actor_name": actor_name,
            "status": final_status,
            "summary": summary,
            "started_at": started_at,
            "ended_at": _iso_now(),
            "duration_ms": duration_ms,
            "config_sources": plan["config_sources"],
            "probes": probe_results,
            "api_checks": api_results,
            "e2e_checks": e2e_results,
            "browser_ui_checks": browser_ui_results,
            "ac_matrix": ac_matrix,
            "failed_count": len(failed_checks),
            "total_checks": total_checks,
            "delivery_manifest": plan["delivery_manifest"],
        }
        _persist_verify_run(req_id, primary_pid, actor_name, run_obj)
        requirement_engine._record_step_timing(
            req_id,
            step_key="verify_candidate",
            label="Phase B 独立集成与接口验证",
            duration_ms=duration_ms,
            status="ok" if final_status in ("passed", "warning") else "failed",
            project_id=primary_pid,
            detail=f"{total_checks - len(failed_checks)}/{total_checks} 通过 · Candidate C{cand_dict['candidate_no']}" if cand_dict else f"{total_checks - len(failed_checks)}/{total_checks} 通过",
            started_at=started_at,
        )
        return run_obj
    except Exception as exc:
        err_run = {
            "run_id": run_id,
            "requirement_id": str(req_id),
            "actor_name": actor_name,
            "status": "failed",
            "summary": f"Phase B 验证执行异常：{type(exc).__name__}: {exc}",
            "started_at": started_at,
            "ended_at": _iso_now(),
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "probes": [],
            "api_checks": [],
            "e2e_checks": [],
            "ac_matrix": [],
            "failed_count": 1,
            "total_checks": 1,
        }
        try:
            _persist_verify_run(req_id, 1, actor_name, err_run)
        except Exception:
            pass
        return err_run
    finally:
        if active_key:
            with _ACTIVE_RUN_LOCK:
                if _ACTIVE_RUN_KEYS.get(active_key) == run_id:
                    _ACTIVE_RUN_KEYS.pop(active_key, None)


def start_verification_run(
    req_id: str,
    *,
    actor_name: str,
    sync: bool = False,
    e2e_jenkins_job: str = "",
) -> dict[str, Any]:
    """Queue (or run synchronously) an idempotent Phase B verification run for the active Candidate."""
    from . import requirement_engine
    with requirement_engine._db("console") as conn:
        req = conn.execute("SELECT id, code, active_candidate_id FROM requirements WHERE id = %s", (req_id,)).fetchone()
        if not req:
            raise ValueError("需求单不存在")
    cand_key = str(req.get("active_candidate_id") or "no-candidate")
    active_key = f"{req_id}:{cand_key}"
    with _ACTIVE_RUN_LOCK:
        if active_key in _ACTIVE_RUN_KEYS:
            return {"run_id": _ACTIVE_RUN_KEYS[active_key], "status": "running", "dedup": True}
        run_id = str(uuid4())
        _ACTIVE_RUN_KEYS[active_key] = run_id

    if sync:
        return _execute_verification_run(req_id, run_id, actor_name, e2e_jenkins_job)

    queued_stub = {
        "run_id": run_id,
        "requirement_id": str(req_id),
        "requirement_code": str(req["code"]),
        "candidate_id": str(req.get("active_candidate_id") or ""),
        "actor_name": actor_name,
        "status": "running",
        "summary": "已加入独立验证 Runner 单并发排队队列，正在执行就绪探针与接口联调校验...",
        "started_at": _iso_now(),
        "probes": [],
        "api_checks": [],
        "e2e_checks": [],
        "ac_matrix": [],
    }
    _persist_verify_run(req_id, 1, actor_name, queued_stub)
    from . import v2_queue
    if v2_queue.durable_queue_enabled():
        v2_queue.enqueue_job(
            "verify_candidate",
            {"req_id": req_id, "run_id": run_id, "actor_name": actor_name, "e2e_jenkins_job": e2e_jenkins_job},
            requirement_id=req_id,
            max_attempts=1,
        )
    else:
        _VERIFY_EXECUTOR.submit(_execute_verification_run, req_id, run_id, actor_name, e2e_jenkins_job)
    return queued_stub


def remediate_failed_verification(req_id: str, *, actor_name: str) -> dict[str, Any]:
    """Feed structured runtime failure evidence from the latest failed Phase B run back into AI coding."""
    from . import requirement_engine
    runs = list_verification_runs(req_id, limit=5)
    latest = runs[0] if runs else None
    if not latest or latest.get("status") != "failed":
        raise RuntimeError("当前没有失败的 Phase B 验证记录可触发带证据自愈")

    failed_probes = [p for p in (latest.get("probes") or []) if not p.get("passed")]
    failed_apis = [a for a in (latest.get("api_checks") or []) if not a.get("passed")]
    failed_e2es = [e for e in (latest.get("e2e_checks") or []) if not e.get("passed")]
    failed_browser = [b for b in (latest.get("browser_ui_checks") or []) if not b.get("skipped") and not b.get("passed")]

    lines = [
        f"[FR-003/FR-008 Phase B 独立集成与浏览器巡检失败 · 带运行态证据自愈] (Run {str(latest.get('run_id') or '')[:8]})",
        "以下是在真实运行态集成环境中捕获的失败证据，请据此定位根因、修复代码并补充回归单测：",
    ]
    for p in failed_probes:
        lines.append(f"- [就绪探针失败] {p.get('name')} ({p.get('url')}): {p.get('error')} | HTTP {p.get('http_status')} | 片段: {str(p.get('response_excerpt') or '')[:160]}")
    for a in failed_apis:
        lines.append(f"- [接口联调失败 {a.get('ac_id') or ''}] {a.get('method')} {a.get('url')}: {a.get('error')} | HTTP {a.get('http_status')} | 响应: {str(a.get('response_excerpt') or '')[:180]}")
    for b in failed_browser:
        lines.append(f"- [真实浏览器渲染失败] {b.get('name')} ({b.get('url')}): {b.get('error')}")
        if b.get("page_errors"):
            lines.append("  JS PageErrors: " + " | ".join(b["page_errors"][:3]))
        if b.get("console_errors"):
            lines.append("  ConsoleErrors: " + " | ".join(b["console_errors"][:3]))
        if b.get("failed_requests"):
            lines.append("  FailedRequests: " + " | ".join(b["failed_requests"][:3]))
        if b.get("screenshot_url"):
            lines.append(f"  ![浏览器报错截图]({b['screenshot_url']})")
    for e in failed_e2es:
        lines.append(f"- [E2E 失败] {e.get('name')}: {e.get('error')}")
    evidence_text = "\n".join(lines)

    with requirement_engine._db("console") as conn:
        subs = conn.execute(
            """
            SELECT s.*, p.label AS project_label, p.path AS project_path
            FROM requirement_subtasks s
            JOIN projects p ON p.id = s.project_id
            WHERE s.requirement_id = %s
            ORDER BY s.deploy_order ASC, s.project_id ASC
            """,
            (req_id,),
        ).fetchall()
    if not subs:
        raise RuntimeError("未找到关联子仓任务")

    # Route evidence to backend if API checks failed, frontend if only frontend probes failed, else all
    target_subs: list[dict[str, Any]] = []
    need_back = bool(failed_apis) or any(p.get("target_role") == "backend" for p in failed_probes)
    need_front = bool(failed_e2es) or bool(failed_browser) or any(p.get("target_role") == "frontend" for p in failed_probes)
    for s in subs:
        hint = f"{s['project_label']} {s['project_path']}".lower()
        is_back = any(k in hint for k in ("back", "api", "server", "后端"))
        is_front = any(k in hint for k in ("front", "web", "ui", "vue", "前端"))
        if (need_back and is_back) or (need_front and is_front):
            target_subs.append(dict(s))
    if not target_subs:
        target_subs = [dict(s) for s in subs]

    with requirement_engine._db("control") as conn:
        conn.execute("UPDATE requirements SET status = 'in_dev', updated_at = now() WHERE id = %s", (req_id,))
        for s in target_subs:
            conn.execute(
                "UPDATE requirement_subtasks SET execution_owner = 'ai', status = 'ai_working', last_error = '', updated_at = now() WHERE id = %s",
                (str(s["id"]),),
            )
    for s in target_subs:
        requirement_engine.launch_subtask_ai_async(
            str(s["id"]),
            trigger_type="qa_bug",
            actor_name=actor_name,
            feedback_text=evidence_text,
        )
    return {
        "ok": True,
        "remediated_repos": [s["project_label"] for s in target_subs],
        "evidence_summary": f"已将 {len(failed_probes) + len(failed_apis) + len(failed_browser) + len(failed_e2es)} 条运行态失败证据回传给 {', '.join(s['project_label'] for s in target_subs)} 启动 AI 自愈修复",
    }
