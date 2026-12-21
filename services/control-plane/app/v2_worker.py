"""FR-002 (Part A): Independent Durable v2 Worker Container Process.

Runs in its own Docker container (`fde-v2-worker`), polling PostgreSQL `v2_worker_jobs`
with `FOR UPDATE SKIP LOCKED`, maintaining lease heartbeats, and executing all long-running
v2 AI/audit/verification workloads completely decoupled from `fde-product-console`.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import threading
import time
from typing import Any

from . import requirement_engine, v2_queue, verify_runner


_STOP = threading.Event()
_ACTIVE_JOBS_LOCK = threading.Lock()
_ACTIVE_JOBS: set[str] = set()


def _write_health_file(status_path: Path, worker_id: str) -> None:
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        with _ACTIVE_JOBS_LOCK:
            running = len(_ACTIVE_JOBS)
        payload = {"worker_id": worker_id, "at": time.time(), "running": running, "ok": True}
        tmp = status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(status_path)
    except Exception:
        pass


def _execute_one(job: dict[str, Any], worker_id: str) -> None:
    jid = str(job["id"])
    jtype = str(job["job_type"])
    p = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    hb_stop = threading.Event()

    def _hb_loop():
        while not hb_stop.wait(45.0):
            v2_queue.heartbeat_job(jid, worker_id, lease_seconds=360)

    hb_thread = threading.Thread(target=_hb_loop, daemon=True)
    hb_thread.start()
    with _ACTIVE_JOBS_LOCK:
        _ACTIVE_JOBS.add(jid)
    try:
        print(f"[fde-v2-worker] claimed job={jid[:8]} type={jtype} attempt={job.get('attempts')}", flush=True)
        if jtype == "subtask_ai_round":
            requirement_engine.run_subtask_ai_round(
                str(p["subtask_id"]),
                trigger_type=str(p.get("trigger_type") or "initial"),
                actor_name=str(p.get("actor_name") or "system"),
                feedback_text=str(p.get("feedback_text") or ""),
            )
        elif jtype == "plan_feishu_req":
            requirement_engine._finalize_feishu_requirement_async(
                str(p["req_id"]),
                str(p["code"]),
                str(p["title"]),
                str(p["description"]),
                list(p.get("candidate_projects") or []),
                str(p.get("reporter_name") or "飞书群成员"),
                str(p.get("source_chat_id") or ""),
                p.get("explicit_project_ids"),
            )
        elif jtype == "cross_repo_audit":
            requirement_engine.run_cross_repo_audit(
                str(p["req_id"]),
                auto_rework=bool(p.get("auto_rework", False)),
                force=bool(p.get("force", False)),
                actor_name=str(p.get("actor_name") or "FDE 跨仓对账审查器"),
            )
        elif jtype == "dispatch_defects":
            requirement_engine._dispatch_defects_background(
                str(p["req_id"]),
                list(p.get("defect_ids") or []),
                str(p.get("actor_name") or "qa"),
            )
        elif jtype == "verify_candidate":
            verify_runner._execute_verification_run(
                str(p["req_id"]),
                str(p["run_id"]),
                str(p.get("actor_name") or "admin"),
                str(p.get("e2e_jenkins_job") or ""),
            )
        elif jtype == "harvest_methods":
            requirement_engine._harvest_reusable_methods_on_main(
                int(p["project_id"]),
                int(p["gitlab_project_id"]),
                str(p.get("default_branch") or "main"),
                str(p.get("req_code") or ""),
                str(p.get("actor_name") or "system"),
            )
        elif jtype == "dev_conflict_resolve":
            requirement_engine.ai_resolve_dev_conflict_cleanly(
                str(p["subtask_id"]),
                gl_token="",
                gl_user=dict(p.get("gl_user") or {}),
                comment=str(p.get("comment") or ""),
                skip_permission_recheck=True,
            )
        elif jtype == "replan_requirement":
            requirement_engine.replan_requirement(
                str(p["req_id"]),
                actor_name=str(p.get("actor_name") or "admin"),
                auto_start=bool(p.get("auto_start", False)),
            )
        elif jtype == "sync_human_commits":
            requirement_engine.sync_human_commits(
                str(p["subtask_id"]),
                actor_name=str(p.get("actor_name") or "developer"),
                note=str(p.get("note") or ""),
            )
        else:
            raise ValueError(f"Unknown v2 job_type: {jtype}")
        v2_queue.complete_job(jid, worker_id)
        print(f"[fde-v2-worker] completed job={jid[:8]} type={jtype}", flush=True)
    except Exception as exc:
        print(f"[fde-v2-worker] failed job={jid[:8]} type={jtype}: {type(exc).__name__}: {exc}", flush=True)
        v2_queue.fail_job(jid, worker_id, f"{type(exc).__name__}: {exc}", retryable=False)
    finally:
        hb_stop.set()
        with _ACTIVE_JOBS_LOCK:
            _ACTIVE_JOBS.discard(jid)


def _start_health_server(worker_id: str, concurrency: int, port: int = 8001) -> None:
    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health", "/"):
                self.send_response(404)
                self.end_headers()
                return
            with _ACTIVE_JOBS_LOCK:
                running = len(_ACTIVE_JOBS)
            body = json.dumps({
                "status": "ok",
                "worker_id": worker_id,
                "concurrency": concurrency,
                "running": running,
                "queue": v2_queue.queue_stats().get("counts") or {},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True, name="v2-worker-health")
        t.start()
        print(f"[fde-v2-worker] health server listening on :{port}", flush=True)
    except Exception as exc:
        print(f"[fde-v2-worker] health server warning: {exc}", flush=True)


def main() -> None:
    worker_id = f"v2-worker-{socket.gethostname()}-{os.getpid()}"
    concurrency = max(1, min(8, int(os.getenv("FDE_V2_WORKER_CONCURRENCY", "4"))))
    poll_interval = max(0.5, float(os.getenv("FDE_V2_WORKER_POLL_SECONDS", "1.5")))
    status_path = Path(os.getenv("FDE_V2_WORKER_STATUS_FILE", "/tmp/fde-v2-worker-status.json"))
    health_port = int(os.getenv("FDE_V2_WORKER_HEALTH_PORT", "8001"))

    def _handle_sig(signum, _frame):
        print(f"[fde-v2-worker] received signal {signum}, draining...", flush=True)
        _STOP.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    _start_health_server(worker_id, concurrency, health_port)
    print(f"[fde-v2-worker] started id={worker_id} concurrency={concurrency}", flush=True)
    last_recover = 0.0
    last_prune = 0.0
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="v2-durable-exec") as pool:
        while not _STOP.is_set():
            _write_health_file(status_path, worker_id)
            now = time.monotonic()
            if now - last_recover >= 30.0:
                try:
                    recovered = v2_queue.recover_expired_leases()
                    if recovered:
                        print(f"[fde-v2-worker] recovered {recovered} expired lease(s)", flush=True)
                except Exception as exc:
                    print(f"[fde-v2-worker] lease recovery warning: {exc}", flush=True)
                last_recover = now
            if now - last_prune >= 21600.0:
                try:
                    pruned = v2_queue.prune_old_jobs(retention_days=30)
                    if pruned:
                        print(f"[fde-v2-worker] pruned {pruned} historical job(s) older than 30d", flush=True)
                except Exception as exc:
                    print(f"[fde-v2-worker] job prune warning: {exc}", flush=True)
                last_prune = now

            with _ACTIVE_JOBS_LOCK:
                free_slots = concurrency - len(_ACTIVE_JOBS)
            claimed_any = False
            for _ in range(max(0, free_slots)):
                if _STOP.is_set():
                    break
                try:
                    job = v2_queue.claim_next_job(worker_id, lease_seconds=360)
                except Exception as exc:
                    print(f"[fde-v2-worker] claim error: {exc}", flush=True)
                    job = None
                if not job:
                    break
                claimed_any = True
                pool.submit(_execute_one, job, worker_id)

            if not claimed_any:
                _STOP.wait(poll_interval)
    print(f"[fde-v2-worker] stopped cleanly id={worker_id}", flush=True)


if __name__ == "__main__":
    main()
