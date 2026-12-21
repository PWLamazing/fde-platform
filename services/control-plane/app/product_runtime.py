"""Bootstrap and project settings into the isolated, Compose-managed FDE runtime."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

from psycopg import connect, sql


ROOT = Path(os.getenv("FDE_PRODUCT_ROOT", "/etc/fde"))
ROLES = {
    "control": "fde_control",
    "console": "fde_product_console",
    "feishu": "fde_feishu_intake",
    "gateway": "fde_execution",
    "broker": "fde_publication",
}
EXECUTION_ROLES = ("gateway", "worker", "supervisor", "broker")
_UID = 10002
_LOCK = threading.Lock()


def enabled():
    return os.getenv("FDE_PRODUCT_MODE") == "1"


def role_path(role):
    return ROOT / role / "runtime.json"


def settings_path():
    return ROOT / "setup" / "system-settings.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_role(role):
    return read_json(role_path(role))


def atomic_write(path, data, *, uid=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            if uid is not None and hasattr(os, "chown"):
                os.fchown(stream.fileno(), uid, uid)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, data, *, uid=None):
    atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(), uid=uid)


def ensure_secret(path, generate):
    if not path.is_file():
        atomic_write(path, generate())
    return path.read_bytes()


def _base64_secret(path):
    return base64.b64encode(ensure_secret(path, lambda: secrets.token_bytes(32))).decode()


def _text_secret(path):
    return ensure_secret(path, lambda: secrets.token_urlsafe(32).encode()).decode()


@contextmanager
def settings_lock():
    lock_path = ROOT / "setup" / "settings.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, lock_path.open("a+b") as stream:
        if os.name == "posix":
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def defaults():
    return {
        "gitlab_public_url": os.getenv("FDE_GITLAB_PUBLIC_URL", "http://127.0.0.1:18081"),
        "gitlab_internal_url": "http://gitlab:8081",
        "jenkins_url": "http://jenkins:8080",
        "jenkins_user": "",
        "feishu_app_id": "",
        "feishu_allowed_chats": "",
        "feishu_allowed_users": "",
        "feishu_allow_all_chat_members": False,
        "model_base_url": "https://api.openai.com/v1",
        "model_name": "gpt-4o",
        "model_reasoning_effort": "",
        "model_api_style": "auto",
        "ai_semantic_routing_enabled": True,
        "require_contract_approval": False,
        "auto_rework_on_cross_repo_mismatch": False,
        "max_ai_iterations": 5,
        "zentao_enabled": False,
        "zentao_url": "",
    }


def _web_url(value, *, path=False):
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.fragment or parts.query or (not path and parts.path)):
        raise ValueError("请填写有效的 HTTP(S) 地址")
    _ = parts.port
    return value


def _json_object(value, label):
    result = json.loads(value or "{}")
    if not isinstance(result, dict):
        raise ValueError(f"{label}必须为 JSON 对象")
    return result


def save_settings(value):
    with settings_lock():
        settings = {**defaults(), **value}
        for key in ("gitlab_public_url", "gitlab_internal_url", "jenkins_url", "model_base_url"):
            settings[key] = _web_url(settings[key].strip().rstrip("/"), path=key == "model_base_url")
        if bool(settings.get("gitlab_oauth_client_id")) != bool(settings.get("gitlab_oauth_client_secret")):
            raise ValueError("GitLab OAuth Client ID 与 Secret 须同时配置")
        render(settings)
        write_json(settings_path(), settings)


def _layout():
    def password(role, user):
        secret = ROOT / "db" / user
        if secret.parent.is_dir():
            return _text_secret(secret)
        existing = read_role(role)
        return existing["database"]["password"] if role == "broker" else existing["db_password"]

    return {
        role: {
            "db_host": "fde-db", "db_name": "fde_control", "db_user": user,
            "db_password": password(role, user),
        }
        for role, user in ROLES.items()
    }


def _copy_secret(name, role, *, uid=_UID):
    src = ROOT / "setup" / name
    target = ROOT / role / name
    value = src.read_bytes()
    if not target.is_file() or target.read_bytes() != value:
        atomic_write(target, value, uid=uid)
    return str(target)


def _ssh_identity(role):
    path = ROOT / role / f"{role}_git_identity"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"fde-{role}", "-f", str(path)],
            check=True, timeout=10, capture_output=True,
        )
    if not path.with_suffix(".pub").is_file():
        public = subprocess.run(
            ["ssh-keygen", "-y", "-f", str(path)], check=True, timeout=10, capture_output=True,
        ).stdout
        atomic_write(path.with_suffix(".pub"), public)
    if hasattr(os, "chown") and role == "worker":
        os.chown(path, _UID, _UID)
    return str(path)


def public_keys():
    return {
        f"{role}_git_identity": (ROOT / role / f"{role}_git_identity.pub").read_text(encoding="utf-8").strip()
        for role in ("worker", "supervisor", "broker")
    }


def render(settings):
    database = _layout()
    gitlab = settings["gitlab_internal_url"]
    public = settings["gitlab_public_url"]
    access_token = settings.get("gitlab_read_token", "")
    relay = _json_object(settings.get("feishu_runtime_json"), "飞书运行配置")
    execution = _json_object(settings.get("resident_runtime_json"), "执行运行配置")
    if execution.keys() - set(EXECUTION_ROLES) or any(not isinstance(v, dict) for v in execution.values()):
        raise ValueError("执行运行配置仅接受 gateway、worker、supervisor、broker 对象")
    knowledge = _json_object(settings.get("knowledge_projects_json"), "知识库项目配置")
    for project in knowledge.values():
        if not isinstance(project, dict) or not isinstance(project.get("roots"), dict):
            raise ValueError("知识库项目必须配置文档根目录")
        for folder in project["roots"].values():
            if not isinstance(folder, str) or not Path(folder).is_absolute() or not \
                    Path(folder).resolve().is_relative_to(Path("/var/lib/fde-p7/docs")):
                raise ValueError("知识库文档必须位于 /var/lib/fde-p7/docs")
    session_key = _base64_secret(ROOT / "setup" / "session-key")
    bridge_key = _base64_secret(ROOT / "setup" / "bridge_key")
    for name in ("signing_key", "broker_auth"):
        ensure_secret(ROOT / "setup" / name, lambda: secrets.token_bytes(32))
    worker_token = _text_secret(ROOT / "setup" / "worker-token")
    resident_token = _text_secret(ROOT / "setup" / "resident-token")
    paths = {role: _ssh_identity(role) for role in ("worker", "supervisor", "broker")}
    supervisor_bridge_key = _copy_secret("bridge_key", "supervisor", uid=None)
    signing = _copy_secret("signing_key", "supervisor", uid=None)
    supervisor_auth = _copy_secret("broker_auth", "supervisor", uid=None)
    broker_auth = _copy_secret("broker_auth", "broker", uid=None)
    resident = execution.get("gateway", {}).get("resident", {"enabled": False})
    if not isinstance(resident, dict):
        raise ValueError("gateway.resident 必须为 JSON 对象")
    model_name = str(settings.get("model_name") or "").strip()
    model_effort = str(settings.get("model_reasoning_effort") or "").strip()
    model_api_style = str(settings.get("model_api_style") or "auto").strip().lower()
    if model_api_style not in {"auto", "chat_completions", "responses"}:
        raise ValueError("模型接口协议仅支持 auto、chat_completions 或 responses")
    if (resident.get("enabled") or any(execution.get(role, {}).get("enabled") for role in EXECUTION_ROLES)):
        if not (resident.get("enabled") is True and access_token
                and settings.get("model_api_key") and model_name
                and urlsplit(settings["model_base_url"]).scheme in {"https", "http"}):
            raise ValueError("启用执行前须配置 GitLab 只读凭据、大模型接口地址、模型名称与 API Key")
        allow_any_member = resident.get("allow_any_bound_member") is True
        if not allow_any_member and (not isinstance(resident.get("creator_id"), int) or not resident.get("creator_name")):
            raise ValueError("已启用的 Resident 策略须指定默认兜底负责人（GitLab 用户 ID 和用户名），或开启多成员绑定放行")
    feishu_enabled = relay.get("feishu_intake_enabled") is True
    feishu_bridge = {"enabled": False}
    if feishu_enabled:
        app_id = settings.get("feishu_app_id", "").strip()
        app_secret = settings.get("feishu_app_secret", "")
        if app_id or app_secret:
            chats = _allowlist(settings.get("feishu_allowed_chats", ""), "oc_")
            allow_all_members = bool(settings.get("feishu_allow_all_chat_members"))
            if allow_all_members:
                users = "*"
            else:
                users = _allowlist(settings.get("feishu_allowed_users", ""), "ou_")
            if not re.fullmatch(r"cli_[a-zA-Z0-9]+", app_id) or not app_secret:
                raise ValueError("启用飞书长连接须配置 App ID 和 App Secret")
            keys = relay.setdefault("feishu_relay_keys", {})
            if not isinstance(keys, dict):
                raise ValueError("飞书转发密钥必须为 JSON 对象")
            if "fde-pilot" not in keys:
                keys["fde-pilot"] = _base64_secret(ROOT / "setup" / "feishu-relay-key")
            if "feishu_identity_key" not in relay:
                relay["feishu_identity_key"] = _base64_secret(ROOT / "setup" / "feishu-identity-key")
            feishu_bridge = {"enabled": True, "app_id": app_id, "app_secret": app_secret,
                             "allow_chat": chats, "allow_from": users, "relay_key": keys["fde-pilot"]}
        try:
            keys = relay["feishu_relay_keys"]
            if not (access_token and isinstance(keys, dict) and keys
                    and all(len(base64.b64decode(v, validate=True)) == 32 for v in keys.values())
                    and len(base64.b64decode(relay["feishu_identity_key"], validate=True)) == 32):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("启用飞书收件前须提供 GitLab 只读凭据、转发签名密钥和身份密钥") from None

    control = {
        **database["control"], "public_origin": os.getenv("FDE_P3_PUBLIC_ORIGIN", "http://127.0.0.1:18090"),
        "gitlab_internal": gitlab, "gitlab_public": public, "session_key": session_key,
        "oauth_id": settings.get("gitlab_oauth_client_id", ""),
        "oauth_secret": settings.get("gitlab_oauth_client_secret", ""),
        "worker_enabled": False, "supervisor_bridge_enabled": False,
    }
    # Operator-supplied project policies may add per-project mappings. The
    # packaging controls service identities, network endpoints and data paths.
    gateway = {
        **execution.get("gateway", {}), **database["gateway"], "resident": resident,
        "default_test_image": execution.get("supervisor", {}).get("test_image", ""),
        "gitlab_internal": gitlab, "gitlab_read_token": access_token, "resident_token": resident_token,
        "worker_tokens": {"resident-worker": worker_token}, "supervisor_bridge_key": bridge_key,
        "worker_enabled": resident.get("enabled", False), "supervisor_bridge_enabled": resident.get("enabled", False),
    }
    worker = {
        "enabled": resident.get("enabled", False),
        **execution.get("worker", {}), "state": "/var/lib/fde-worker",
        "gateway_origin": "http://fde-resident-gateway:8000", "gateway_host": "127.0.0.1:18094",
        "supervisor_origin": "http://fde-resident-supervisor:8000", "broker_origin": "http://fde-resident-broker:8000",
        "worker_id": "resident-worker", "worker_token": worker_token, "resident_token": resident_token,
        "model_http": {
            "base_url": settings["model_base_url"],
            "key": settings.get("model_api_key", ""),
            "model": model_name,
            "reasoning_effort": model_effort,
            "api_style": model_api_style,
        },
    }
    supervisor = {
        "enabled": resident.get("enabled", False),
        "test_image": "sha256:" + "0" * 64, **execution.get("supervisor", {}),
        "state": "/var/lib/fde-supervisor", "service_origin": "http://fde-resident-supervisor:8000",
        "state_volume": os.getenv("FDE_SUPERVISOR_VOLUME", "fde-product_supervisor-state"),
        "gateway_origin": worker["gateway_origin"], "gateway_host": worker["gateway_host"],
        "bridge_key": supervisor_bridge_key, "signing_key": signing, "broker_auth": supervisor_auth, "docker": "/usr/local/bin/docker",
    }
    broker = {
        "enabled": resident.get("enabled", False),
        **execution.get("broker", {}), "state": "/var/lib/fde-broker",
        "service_origin": worker["broker_origin"], "supervisor_origin": worker["supervisor_origin"],
        "supervisor_state": "/var/lib/fde-supervisor", "broker_auth": broker_auth,
        "gitlab_origin": gitlab, "gitlab_public_origin": public, "gitlab_token": access_token,
        "creator_id": resident.get("creator_id", 0), "creator_name": resident.get("creator_name", ""),
        "allow_any_bound_member": bool(resident.get("allow_any_bound_member", False)),
        "database": {k.removeprefix("db_"): v for k, v in database["broker"].items() if k != "db_name"},
    }
    broker["database"]["dbname"] = database["broker"]["db_name"]
    for role, cfg in (("worker", worker), ("supervisor", supervisor), ("broker", broker)):
        cfg["identity"] = paths[role]
        if "git_source" in cfg:
            if not isinstance(cfg["git_source"], dict):
                raise ValueError(f"{role}.git_source 必须为 JSON 对象")
            cfg["git_source"]["identity"] = paths[role]
        if role in ("worker", "supervisor") and "git_sources" in cfg:
            if not isinstance(cfg["git_sources"], dict):
                raise ValueError(f"{role}.git_sources 必须为 JSON 对象")
            used_role_identity = False
            for pid, entry in cfg["git_sources"].items():
                if isinstance(entry, dict) and not entry.get("identity"):
                    entry["identity"] = paths[role]
                    used_role_identity = True
            if used_role_identity:
                cfg["allow_shared_role_identity"] = True
        if role == "broker" and "projects" in cfg:
            if not isinstance(cfg["projects"], dict):
                raise ValueError("broker.projects 必须为 JSON 对象")
            used_role_identity = False
            for pid, entry in cfg["projects"].items():
                if isinstance(entry, dict) and not entry.get("identity"):
                    entry["identity"] = paths[role]
                    used_role_identity = True
            if used_role_identity:
                cfg["allow_shared_role_identity"] = True
    configs = {
        "control": control,
        "console": {**database["console"]},
        "gateway": gateway,
        "worker": worker,
        "supervisor": supervisor,
        "broker": broker,
        "feishu": {**relay, **database["feishu"], "gitlab_internal": gitlab,
                   "feishu_gitlab_read_token": access_token, "feishu_intake_enabled": feishu_enabled,
                   "ai_router": {
                       "enabled": bool(settings.get("ai_semantic_routing_enabled", True)) and bool(settings.get("model_base_url")) and bool(model_name),
                       "base_url": settings.get("model_base_url", ""),
                       "key": settings.get("model_api_key", ""),
                       "model": model_name,
                       "api_style": model_api_style,
                   }},
        "feishu-bridge": feishu_bridge,
        "knowledge": {"gitlab_origin": gitlab, "allow_internal_http": gitlab.startswith("http://"),
                      "database": "/var/lib/fde-p7/knowledge.sqlite", "projects": knowledge},
    }
    for role, cfg in configs.items():
        uid = None if role in {"console", "supervisor", "broker"} else _UID
        write_json(role_path(role), cfg, uid=uid)


def _allowlist(value, prefix):
    values = [item.strip() for item in value.split(",") if item.strip()]
    if not values or any(not re.fullmatch(prefix + r"[a-zA-Z0-9]+", item) for item in values):
        raise ValueError("启用飞书长连接须填写具体的群和用户白名单")
    return ",".join(dict.fromkeys(values))


def admin_password_bytes():
    path = ROOT / "setup" / "admin-password"
    if not path.is_file():
        return b""
    return path.read_bytes().strip()


def verify_admin_password(candidate: str) -> bool:
    expected = admin_password_bytes()
    if not expected:
        return False
    return hmac.compare_digest(expected, candidate.encode("utf-8"))


def change_admin_password(current_password: str, new_password: str) -> None:
    if len(new_password) < 8 or len(new_password) > 128:
        raise ValueError("新密码长度须在 8 至 128 位之间")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in new_password):
        raise ValueError("新密码不能包含控制字符")
    with settings_lock():
        if not verify_admin_password(current_password):
            raise ValueError("当前管理员密码不正确")
        atomic_write(ROOT / "setup" / "admin-password", new_password.encode("utf-8"))


def session_signing_key() -> bytes:
    """Derive console cookie HMAC key from current admin password so password change revokes all old sessions."""
    return hashlib.sha256(b"fde-console-session-v1:" + admin_password_bytes()).digest()


def initialize():
    with settings_lock():
        admin = ROOT / "db" / "postgres"
        _text_secret(admin)
        # PostgreSQL's official entrypoint and container user both load this
        # file. The DB secret volume is mounted only by bootstrap and PostgreSQL.
        admin.chmod(0o444)
        _text_secret(ROOT / "setup" / "admin-password")
        path = settings_path()
        settings = {**defaults(), **(read_json(path) if path.is_file() else {})}
        render(settings)
        if not path.is_file():
            write_json(path, settings)


def initialize_db():
    with connect(host="fde-db", dbname="fde_control", user="postgres",
                 password=(ROOT / "db" / "postgres").read_text(), connect_timeout=8) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(15095)")
        exists = conn.execute("SELECT to_regclass('public.schema_versions')").fetchone()[0]
        if exists:
            versions = [row[0] for row in conn.execute("SELECT version FROM schema_versions ORDER BY version")]
            if versions != list(range(1, 9)):
                raise RuntimeError("Product bootstrap requires a fresh or already initialized product database")
            sources = Path(__file__).parent
            ran_v2 = False
            for mig_name in (
                "012_v2_multi_repo_workflow.sql",
                "013_v2_candidates_and_criteria.sql",
                "014_v2_app_groups_and_directory.sql",
                "015_v2_durable_worker_queue.sql",
            ):
                v2_mig = sources / "migrations" / mig_name
                if v2_mig.is_file():
                    conn.execute(v2_mig.read_text(encoding="utf-8"))
                    ran_v2 = True
            if ran_v2:
                conn.execute((sources / "product_grants.sql").read_text(encoding="utf-8"))
            return
        for user in ROLES.values():
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(user), sql.Literal((ROOT / "db" / user).read_text())))
        sources = Path(__file__).parent
        conn.execute((sources / "schema.sql").read_text(encoding="utf-8"))
        for migration in sorted((sources / "migrations").glob("*.sql")):
            conn.execute(migration.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_versions(version) VALUES (8) ON CONFLICT DO NOTHING")
        conn.execute((sources / "product_grants.sql").read_text(encoding="utf-8"))
        # A new installation starts with an empty catalog. The SQL migrations
        # are also used by the historical sample setup, which seeds project 1.
        conn.execute("DELETE FROM project_config_heads WHERE project_id=1")
        conn.execute("DELETE FROM project_config_revisions WHERE project_id=1")
        conn.execute("DELETE FROM projects WHERE id=1")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "init-db"))
    action = parser.parse_args().action
    {"init": initialize, "init-db": initialize_db}[action]()
