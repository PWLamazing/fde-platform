"""Independent console user accounts (QA / PM / Operator) with PBKDF2-HMAC-SHA256."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any

from . import product_runtime

PBKDF2_ITERATIONS = 200_000
USERNAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{1,47}$")


def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 6 or len(password) > 128:
        raise ValueError("密码长度须在 6 至 128 位之间")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in password):
        raise ValueError("密码不能包含控制字符")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    parts = str(stored_hash).split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256" or not parts[1].isdigit():
        return False
    try:
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(candidate, expected)


def _db_conn(role: str = "control"):
    from psycopg import connect
    from psycopg.rows import dict_row

    cfg = product_runtime.read_role(role)
    return connect(
        host=cfg["db_host"],
        dbname=cfg["db_name"],
        user=cfg["db_user"],
        password=cfg["db_password"],
        connect_timeout=4,
        row_factory=dict_row,
    )


def _normalize_group_ids(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[int] = []
    for x in raw:
        try:
            v = int(x)
            if v >= 1 and v not in out:
                out.append(v)
        except (TypeError, ValueError):
            continue
    return sorted(out)


def get_console_user(username: str) -> dict[str, Any] | None:
    uname = str(username or "").strip()
    if not uname or uname == "admin":
        return None
    if not product_runtime.enabled():
        return None
    try:
        with _db_conn("console") as conn:
            row = conn.execute(
                "SELECT id, username, display_name, role, password_hash, feishu_open_id, app_group_ids, enabled, created_at, updated_at "
                "FROM console_users WHERE username = %s",
                (uname,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["app_group_ids"] = _normalize_group_ids(d.get("app_group_ids"))
            return d
    except Exception:
        return None


def authenticate_console_user(username: str, password: str) -> dict[str, Any] | None:
    row = get_console_user(username)
    if not row or not row.get("enabled"):
        return None
    if not verify_password(password, row.get("password_hash") or ""):
        return None
    return {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "display_name": str(row["display_name"] or row["username"]),
        "role": str(row["role"] or "qa"),
        "feishu_open_id": str(row.get("feishu_open_id") or ""),
        "app_group_ids": _normalize_group_ids(row.get("app_group_ids")),
    }


def list_console_users() -> list[dict[str, Any]]:
    if not product_runtime.enabled():
        return []
    try:
        with _db_conn("console") as conn:
            rows = conn.execute(
                "SELECT id, username, display_name, role, feishu_open_id, app_group_ids, enabled, created_at, updated_at "
                "FROM console_users ORDER BY id ASC"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["app_group_ids"] = _normalize_group_ids(d.get("app_group_ids"))
                out.append(d)
            return out
    except Exception:
        return []


def create_console_user(
    username: str,
    display_name: str,
    password: str,
    *,
    role: str = "qa",
    feishu_open_id: str = "",
    app_group_ids: list[int] | None = None,
) -> dict[str, Any]:
    from psycopg.types.json import Jsonb

    uname = str(username or "").strip()
    if uname.lower() == "admin" or not USERNAME_RE.fullmatch(uname):
        raise ValueError("账号名须为 2-48 位字母/数字/下划线/点/短横线，且以字母开头、不可为 admin")
    if role not in ("qa", "pm", "operator"):
        raise ValueError("独立账号角色仅支持 qa / pm / operator")
    dname = str(display_name or uname).strip()[:120]
    foid = str(feishu_open_id or "").strip()
    if foid and not re.fullmatch(r"ou_[a-zA-Z0-9_-]{3,120}", foid):
        raise ValueError("飞书 Open ID 格式无效（需以 ou_ 开头）")
    gids = _normalize_group_ids(app_group_ids or [])
    pw_hash = hash_password(password)
    with _db_conn("control") as conn:
        row = conn.execute(
            "INSERT INTO console_users (username, display_name, role, password_hash, feishu_open_id, app_group_ids, enabled) "
            "VALUES (%s, %s, %s, %s, %s, %s, true) "
            "RETURNING id, username, display_name, role, feishu_open_id, app_group_ids, enabled, created_at, updated_at",
            (uname, dname, role, pw_hash, foid, Jsonb(gids)),
        ).fetchone()
    d = dict(row)
    d["app_group_ids"] = _normalize_group_ids(d.get("app_group_ids"))
    return d


def update_console_user(
    user_id: int,
    *,
    display_name: str | None = None,
    password: str | None = None,
    feishu_open_id: str | None = None,
    app_group_ids: list[int] | None = None,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    from psycopg.types.json import Jsonb

    sets: list[str] = []
    params: list[Any] = []
    if display_name is not None:
        sets.append("display_name = %s")
        params.append(display_name.strip()[:120])
    if password:
        sets.append("password_hash = %s")
        params.append(hash_password(password))
    if feishu_open_id is not None:
        foid = feishu_open_id.strip()
        if foid and not re.fullmatch(r"ou_[a-zA-Z0-9_-]{3,120}", foid):
            raise ValueError("飞书 Open ID 格式无效（需以 ou_ 开头）")
        sets.append("feishu_open_id = %s")
        params.append(foid)
    if app_group_ids is not None:
        sets.append("app_group_ids = %s")
        params.append(Jsonb(_normalize_group_ids(app_group_ids)))
    if enabled is not None:
        sets.append("enabled = %s")
        params.append(bool(enabled))
    if not sets:
        return None
    sets.append("updated_at = now()")
    params.append(int(user_id))
    with _db_conn("control") as conn:
        row = conn.execute(
            f"UPDATE console_users SET {', '.join(sets)} WHERE id = %s "
            "RETURNING id, username, display_name, role, feishu_open_id, app_group_ids, enabled, created_at, updated_at",
            tuple(params),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["app_group_ids"] = _normalize_group_ids(d.get("app_group_ids"))
    return d


def delete_console_user(user_id: int) -> dict[str, Any] | None:
    with _db_conn("control") as conn:
        row = conn.execute(
            "DELETE FROM console_users WHERE id = %s RETURNING id, username, display_name, role",
            (int(user_id),),
        ).fetchone()
    return dict(row) if row else None


def change_console_user_password(username: str, current_password: str, new_password: str) -> None:
    row = get_console_user(username)
    if not row or not row.get("enabled"):
        raise ValueError("当前账号不存在或已被停用")
    if not verify_password(current_password, row.get("password_hash") or ""):
        raise ValueError("当前密码不正确")
    new_hash = hash_password(new_password)
    with _db_conn("control") as conn:
        conn.execute(
            "UPDATE console_users SET password_hash = %s, updated_at = now() WHERE id = %s",
            (new_hash, int(row["id"])),
        )
