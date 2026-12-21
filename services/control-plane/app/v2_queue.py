"""FR-002 (Part A): PostgreSQL Durable Job Queue with Leasing, Heartbeat & Crash Recovery.

Decouples v2 long-running AI execution (planning, coding, cross-repo audit, bug triage,
Phase B verification, post-merge method harvesting) from the web console process.
"""
from __future__ import annotations

import datetime
import os
import threading
import time
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import product_runtime


_QUEUE_CHECK_LOCK = threading.Lock()
_QUEUE_AVAILABLE_CACHE: tuple[float, bool] | None = None
_QUEUE_CACHE_TTL = 30.0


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


def durable_queue_enabled() -> bool:
    """Return True when running in product mode with `v2_worker_jobs` table ready and not disabled."""
    if not product_runtime.enabled():
        return False
    if os.getenv("FDE_V2_DURABLE_QUEUE", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    global _QUEUE_AVAILABLE_CACHE
    now = time.monotonic()
    with _QUEUE_CHECK_LOCK:
        if _QUEUE_AVAILABLE_CACHE and _QUEUE_AVAILABLE_CACHE[0] > now:
            return _QUEUE_AVAILABLE_CACHE[1]
    ok = False
    try:
        with _db("console") as conn:
            r = conn.execute("SELECT to_regclass('public.v2_worker_jobs') AS t").fetchone()
            ok = bool(r and r.get("t"))
    except Exception:
        ok = False
    with _QUEUE_CHECK_LOCK:
        _QUEUE_AVAILABLE_CACHE = (now + _QUEUE_CACHE_TTL, ok)
    return ok


def enqueue_job(
    job_type: str,
    payload: dict[str, Any],
    *,
    requirement_id: str | None = None,
    subtask_id: str | None = None,
    max_attempts: int = 2,
) -> str:
    """Persist a new pending durable job into `v2_worker_jobs` and return its UUID."""
    job_id = str(uuid4())
    with _db("control") as conn:
        conn.execute(
            """
            INSERT INTO v2_worker_jobs
                (id, job_type, requirement_id, subtask_id, payload, status, attempts, max_attempts)
            VALUES (%s, %s, %s, %s, %s, 'pending', 0, %s)
            """,
            (
                job_id,
                str(job_type)[:48],
                requirement_id or None,
                subtask_id or None,
                Jsonb(payload or {}),
                max(1, min(5, int(max_attempts))),
            ),
        )
    return job_id


def get_active_job(
    job_type: str,
    *,
    requirement_id: str | None = None,
    subtask_id: str | None = None,
) -> dict[str, Any] | None:
    """Return active (`pending` or `running`) durable job info for a requirement/subtask, if any."""
    if not durable_queue_enabled():
        return None
    if not requirement_id and not subtask_id:
        return None
    try:
        with _db("console") as conn:
            if subtask_id:
                row = conn.execute(
                    """
                    SELECT id, status, payload, created_at, started_at,
                           EXTRACT(EPOCH FROM (now() - COALESCE(started_at, created_at))) AS elapsed_sec
                    FROM v2_worker_jobs
                    WHERE job_type = %s
                      AND subtask_id = %s
                      AND status IN ('pending', 'running')
                      AND created_at > now() - interval '20 minutes'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (str(job_type)[:48], str(subtask_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT id, status, payload, created_at, started_at,
                           EXTRACT(EPOCH FROM (now() - COALESCE(started_at, created_at))) AS elapsed_sec
                    FROM v2_worker_jobs
                    WHERE job_type = %s
                      AND requirement_id = %s
                      AND status IN ('pending', 'running')
                      AND created_at > now() - interval '20 minutes'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (str(job_type)[:48], str(requirement_id)),
                ).fetchone()
        if not row:
            return None
        pl = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        actor = str(pl.get("actor_name") or (pl.get("gl_user") or {}).get("username") or "")
        started_ts = row.get("started_at") or row.get("created_at")
        return {
            "active": True,
            "job_id": str(row["id"]),
            "status": str(row["status"]),
            "started_at": started_ts.isoformat() if hasattr(started_ts, "isoformat") else str(started_ts or ""),
            "elapsed_sec": max(0, int(float(row.get("elapsed_sec") or 0))),
            "actor_name": actor,
        }
    except Exception:
        return None


def enqueue_unique_job(
    job_type: str,
    payload: dict[str, Any],
    *,
    requirement_id: str | None = None,
    subtask_id: str | None = None,
    max_attempts: int = 1,
) -> tuple[str, dict[str, Any] | None]:
    """Atomically enqueue a job only if no pending/running job of the same type+target exists.

    Returns `(job_id, None)` on success, or `("", active_info)` if already in flight.
    """
    jt = str(job_type)[:48]
    lock_key = f"v2_unique_job:{jt}:{subtask_id or requirement_id or ''}"
    job_id = str(uuid4())
    with _db("control") as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
        if subtask_id:
            existing = conn.execute(
                """
                SELECT id, status, payload, created_at, started_at,
                       EXTRACT(EPOCH FROM (now() - COALESCE(started_at, created_at))) AS elapsed_sec
                FROM v2_worker_jobs
                WHERE job_type = %s
                  AND subtask_id = %s
                  AND status IN ('pending', 'running')
                  AND created_at > now() - interval '20 minutes'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (jt, str(subtask_id)),
            ).fetchone()
        else:
            existing = conn.execute(
                """
                SELECT id, status, payload, created_at, started_at,
                       EXTRACT(EPOCH FROM (now() - COALESCE(started_at, created_at))) AS elapsed_sec
                FROM v2_worker_jobs
                WHERE job_type = %s
                  AND requirement_id = %s
                  AND status IN ('pending', 'running')
                  AND created_at > now() - interval '20 minutes'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (jt, str(requirement_id)),
            ).fetchone()
        if existing:
            pl = existing.get("payload") if isinstance(existing.get("payload"), dict) else {}
            actor = str(pl.get("actor_name") or (pl.get("gl_user") or {}).get("username") or "")
            started_ts = existing.get("started_at") or existing.get("created_at")
            return "", {
                "active": True,
                "job_id": str(existing["id"]),
                "status": str(existing["status"]),
                "started_at": started_ts.isoformat() if hasattr(started_ts, "isoformat") else str(started_ts or ""),
                "elapsed_sec": max(0, int(float(existing.get("elapsed_sec") or 0))),
                "actor_name": actor,
            }
        conn.execute(
            """
            INSERT INTO v2_worker_jobs
                (id, job_type, requirement_id, subtask_id, payload, status, attempts, max_attempts)
            VALUES (%s, %s, %s, %s, %s, 'pending', 0, %s)
            """,
            (
                job_id,
                jt,
                requirement_id or None,
                subtask_id or None,
                Jsonb(payload or {}),
                max(1, min(5, int(max_attempts))),
            ),
        )
    return job_id, None


def recover_expired_leases() -> int:
    """Requeue or fail jobs whose worker lease expired (crash/restart recovery)."""
    with _db("control") as conn:
        cur = conn.execute(
            """
            UPDATE v2_worker_jobs
            SET status = CASE WHEN attempts < max_attempts THEN 'pending' ELSE 'failed' END,
                worker_id = '',
                lease_expires_at = NULL,
                last_error = CASE
                    WHEN last_error = '' THEN 'Worker 进程心跳租约超时，已由持久化队列自动恢复重排'
                    ELSE last_error
                END,
                finished_at = CASE WHEN attempts >= max_attempts THEN now() ELSE NULL END,
                updated_at = now()
            WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at < now()
            """
        )
        return int(cur.rowcount or 0)


def prune_old_jobs(retention_days: int = 30) -> int:
    """Remove completed/failed historical jobs older than retention_days to prevent unbounded table growth."""
    days = max(1, min(365, int(retention_days)))
    with _db("control") as conn:
        cur = conn.execute(
            """
            DELETE FROM v2_worker_jobs
            WHERE status IN ('completed', 'failed')
              AND COALESCE(finished_at, updated_at, created_at) < now() - (%s * interval '1 day')
            """,
            (days,),
        )
        return int(cur.rowcount or 0)


def claim_next_job(worker_id: str, *, lease_seconds: int = 360) -> dict[str, Any] | None:
    """Atomically claim one pending job using PostgreSQL `FOR UPDATE SKIP LOCKED`."""
    lease_sec = max(60, int(lease_seconds))
    with _db("control") as conn:
        row = conn.execute(
            """
            WITH picked AS (
                SELECT id
                FROM v2_worker_jobs
                WHERE status = 'pending'
                ORDER BY created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE v2_worker_jobs j
            SET status = 'running',
                worker_id = %s,
                attempts = j.attempts + 1,
                started_at = COALESCE(j.started_at, now()),
                heartbeat_at = now(),
                lease_expires_at = now() + (%s * interval '1 second'),
                updated_at = now()
            FROM picked
            WHERE j.id = picked.id
            RETURNING j.*
            """,
            (str(worker_id)[:120], lease_sec),
        ).fetchone()
    return dict(row) if row else None


def heartbeat_job(job_id: str, worker_id: str, *, lease_seconds: int = 360) -> None:
    lease_sec = max(60, int(lease_seconds))
    try:
        with _db("control") as conn:
            conn.execute(
                """
                UPDATE v2_worker_jobs
                SET heartbeat_at = now(),
                    lease_expires_at = now() + (%s * interval '1 second'),
                    updated_at = now()
                WHERE id = %s AND worker_id = %s AND status = 'running'
                """,
                (lease_sec, str(job_id), str(worker_id)),
            )
    except Exception:
        pass


def complete_job(job_id: str, worker_id: str) -> None:
    with _db("control") as conn:
        conn.execute(
            """
            UPDATE v2_worker_jobs
            SET status = 'completed',
                lease_expires_at = NULL,
                finished_at = now(),
                updated_at = now()
            WHERE id = %s AND worker_id = %s
            """,
            (str(job_id), str(worker_id)),
        )


def fail_job(job_id: str, worker_id: str, error_msg: str, *, retryable: bool = False) -> None:
    err = str(error_msg or "")[:1500]
    with _db("control") as conn:
        conn.execute(
            """
            UPDATE v2_worker_jobs
            SET status = CASE WHEN %s AND attempts < max_attempts THEN 'pending' ELSE 'failed' END,
                lease_expires_at = NULL,
                last_error = %s,
                finished_at = CASE WHEN %s AND attempts < max_attempts THEN NULL ELSE now() END,
                updated_at = now()
            WHERE id = %s AND worker_id = %s
            """,
            (bool(retryable), err, bool(retryable), str(job_id), str(worker_id)),
        )


def queue_stats() -> dict[str, Any]:
    """Return durable queue metrics and recent job snapshots for the Console Overview."""
    if not durable_queue_enabled():
        return {"enabled": False, "counts": {}, "recent": []}
    try:
        with _db("console") as conn:
            rows = conn.execute(
                "SELECT status, count(*) AS cnt FROM v2_worker_jobs GROUP BY status"
            ).fetchall()
            recent = conn.execute(
                """
                SELECT id, job_type, requirement_id, subtask_id, status, attempts, max_attempts,
                       worker_id, last_error, created_at, started_at, finished_at
                FROM v2_worker_jobs
                ORDER BY created_at DESC
                LIMIT 15
                """
            ).fetchall()
        counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
        for r in rows:
            counts[str(r["status"])] = int(r["cnt"])
        return {
            "enabled": True,
            "counts": counts,
            "recent": [
                {
                    "id": str(r["id"]),
                    "job_type": r["job_type"],
                    "requirement_id": str(r["requirement_id"]) if r.get("requirement_id") else "",
                    "status": r["status"],
                    "attempts": int(r["attempts"] or 0),
                    "max_attempts": int(r["max_attempts"] or 2),
                    "worker_id": r["worker_id"] or "",
                    "last_error": str(r["last_error"] or "")[:200],
                    "created_at": str(r["created_at"]),
                    "finished_at": str(r["finished_at"]) if r.get("finished_at") else "",
                }
                for r in recent
            ],
        }
    except Exception as exc:
        return {"enabled": False, "error": str(exc), "counts": {}, "recent": []}
