"""Standalone Full-Web Product Console Server for FDE (listens on 127.0.0.1:18095).

Supports both Feishu-style Web session login (signed HttpOnly cookie + password change)
and HTTP Basic Auth for automated API/CI clients, while preserving strict host/origin
boundaries in managed product mode.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import console_auth, product_runtime
from .product_console import (
    BASE_DIR,
    GL_SESSION_COOKIE,
    _current_gitlab_session,
    _gitlab_oauth_configured,
    _revoke_gitlab_session,
    mount_product_console,
)

SESSION_COOKIE = "fde_console_session"
SESSION_TTL_SECONDS = 12 * 3600
LOGIN_RATE_WINDOW_SECONDS = 300
LOGIN_RATE_MAX_FAILURES = 8
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILURES: dict[str, list[float]] = {}


def _login_rate_key(request: Request, username: str) -> str:
    host = request.client.host if request.client else "unknown"
    return f"{host}:{username.strip().lower()[:64]}"


def _check_login_rate_limit(key: str) -> int:
    """Return remaining cooldown seconds if login attempts exceeded threshold, else 0."""
    now = time.monotonic()
    cutoff = now - LOGIN_RATE_WINDOW_SECONDS
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILURES.get(key, []) if t > cutoff]
        if hits:
            _LOGIN_FAILURES[key] = hits
        else:
            _LOGIN_FAILURES.pop(key, None)
        if len(hits) >= LOGIN_RATE_MAX_FAILURES:
            return max(1, int(hits[0] + LOGIN_RATE_WINDOW_SECONDS - now))
    return 0


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    cutoff = now - LOGIN_RATE_WINDOW_SECONDS
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILURES.get(key, []) if t > cutoff]
        hits.append(now)
        _LOGIN_FAILURES[key] = hits
        if len(_LOGIN_FAILURES) > 2000:
            stale = [k for k, v in _LOGIN_FAILURES.items() if not v or v[-1] <= cutoff]
            for k in stale:
                _LOGIN_FAILURES.pop(k, None)


def _clear_login_failures(key: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILURES.pop(key, None)

app = FastAPI(title="FDE Enterprise Product Console", docs_url="/api/docs")
mount_product_console(app)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def _issue_session_token(username: str = "admin", ttl: int = SESSION_TTL_SECONDS, role: str = "admin") -> str:
    exp = int(time.time()) + ttl
    subject = username if role == "admin" else f"{role}:{username}"
    payload = f"{subject}:{exp}".encode("utf-8")
    sig = hmac.new(product_runtime.session_signing_key(), payload, hashlib.sha256).hexdigest()
    return f"{subject}.{exp}.{sig}"


def _verify_session_token(token: str) -> tuple[str, str] | None:
    if not token or token.count(".") != 2:
        return None
    subject, raw_exp, sig = token.split(".", 2)
    if not raw_exp.isdigit():
        return None
    exp = int(raw_exp)
    if exp < int(time.time()):
        return None
    expected = hmac.new(
        product_runtime.session_signing_key(),
        f"{subject}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    if subject == "admin":
        return "admin", "admin"
    if ":" in subject:
        role, uname = subject.split(":", 1)
        if role in ("qa", "pm", "operator") and uname:
            user_row = console_auth.get_console_user(uname)
            if user_row and user_row.get("enabled"):
                return uname, str(user_row.get("role") or role)
    return None


def _verify_basic_auth(header: str) -> str | None:
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "basic" or not credential:
        return None
    try:
        decoded = base64.b64decode(credential, validate=True)
    except ValueError:
        return None
    expected = b"admin:" + product_runtime.admin_password_bytes()
    if not product_runtime.admin_password_bytes():
        return None
    return "admin" if hmac.compare_digest(expected, decoded) else None


def _authenticate_request(request: Request) -> tuple[str | None, str, str, dict | None]:
    """Return (username, auth_mode, role, gitlab_user)."""
    if not product_runtime.enabled():
        gl_sess = _current_gitlab_session(request)
        return "admin", "local", "admin", (gl_sess.get("user") if gl_sess else None)
    verified = _verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
    if verified:
        cookie_user, cookie_role = verified
        gl_sess = _current_gitlab_session(request) if cookie_role == "admin" else None
        return cookie_user, ("cookie" if cookie_role == "admin" else "qa_cookie"), cookie_role, (gl_sess.get("user") if gl_sess else None)
    basic_user = _verify_basic_auth(request.headers.get("authorization", ""))
    if basic_user:
        return basic_user, "basic", "admin", None
    gl_sess = _current_gitlab_session(request)
    if gl_sess and isinstance(gl_sess.get("user"), dict):
        gl_user = gl_sess["user"]
        return str(gl_user.get("username") or "gitlab-user"), "gitlab_oauth", "member", gl_user
    return None, "anonymous", "anonymous", None


def _is_member_allowed(method: str, path: str, role: str = "member") -> bool:
    """Explicit fail-closed allowlist for non-admin GitLab SSO members and independent QA accounts."""
    if path in ("/", "/console"):
        return method == "GET"
    if path in (
        "/api/product/auth/status",
        "/api/product/overview",
        "/api/product/projects",
        "/api/product/app-groups",
        "/api/product/knowledge",
        "/api/product/requirements",
        "/api/product/my-todos",
    ):
        return method == "GET"
    if path == "/api/product/auth/logout":
        return method == "POST"
    if method == "GET" and (path.startswith("/api/product/requirements/") or path.startswith("/api/product/attachments/")):
        return True
    if method == "POST" and path == "/api/product/attachments":
        return True

    if role in ("qa", "pm", "operator"):
        if path in ("/api/product/auth/change-password", "/api/product/requirements"):
            return method == "POST"
        if method == "POST" and path.startswith("/api/product/requirements/"):
            allowed_suffixes = ("/deploy-test", "/verify", "/defects", "/dispatch-ai", "/cross-repo-audit", "/qa-pass", "/close", "/delete")
            return any(path.endswith(s) for s in allowed_suffixes)
        return False

    # GitLab SSO member (Developer / Maintainer)
    if path in (
        "/api/product/gitlab/oauth/status",
        "/api/product/gitlab/oauth/login",
        "/api/product/gitlab/oauth/callback",
        "/api/product/tasks",
    ):
        return method == "GET"
    if path in (
        "/api/product/gitlab/oauth/logout",
        "/api/product/tasks/create",
        "/api/product/requirements",
    ):
        return method == "POST"
    if method == "GET" and path.startswith("/api/product/tasks/") and path.endswith("/detail"):
        return True
    if method == "POST" and path.startswith("/api/product/tasks/") and path.endswith("/review-action"):
        return True
    if method == "POST" and path.startswith("/api/product/requirements/"):
        return True
    return False


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    origin = os.getenv("FDE_CONSOLE_PUBLIC_ORIGIN", "http://127.0.0.1:18095")
    secure = urlsplit(origin).scheme == "https" or request.url.scheme == "https"
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


PUBLIC_PATHS = {
    "/health",
    "/healthz",
    "/readyz",
    "/login",
    "/api/product/auth/status",
    "/api/product/auth/login",
    "/api/product/auth/logout",
    "/api/product/gitlab/oauth/login",
}


def _expected_internal_feishu_auth() -> str:
    try:
        feishu_cfg = product_runtime.read_role("feishu")
        ikey = str(feishu_cfg.get("feishu_identity_key") or "").strip()
        if not ikey:
            return ""
        return hashlib.sha256(("fde-internal-v2:" + ikey).encode("utf-8")).hexdigest()
    except Exception:
        return ""


@app.middleware("http")
async def product_boundary(request: Request, call_next):
    path = request.url.path
    if not product_runtime.enabled() or path in ("/health", "/healthz", "/readyz"):
        request.state.console_user = "admin"
        request.state.console_role = "admin"
        request.state.console_auth_mode = "local"
        return await call_next(request)

    if path.startswith("/internal/v2/feishu-"):
        expected = _expected_internal_feishu_auth()
        provided = request.headers.get("x-fde-internal-auth", "")
        if (request.headers.get("host") != "fde-product-console:18095"
                or not expected or not hmac.compare_digest(expected, provided)):
            return JSONResponse({"detail": "内部接口未授权"}, status_code=403)
        request.state.console_user = "feishu-intake"
        request.state.console_role = "admin"
        request.state.console_auth_mode = "internal"
        return await call_next(request)

    origin = os.getenv("FDE_CONSOLE_PUBLIC_ORIGIN", "http://127.0.0.1:18095").rstrip("/")
    if request.headers.get("host") != urlsplit(origin).netloc:
        return JSONResponse({"detail": "总控台地址未获授权"}, status_code=400)
    is_oauth_callback = (path == "/api/product/gitlab/oauth/callback" and request.method == "GET")
    if not is_oauth_callback and (
            request.headers.get("origin") not in (None, origin)
            or request.headers.get("sec-fetch-site") == "cross-site"):
        return JSONResponse({"detail": "跨站访问已拒绝"}, status_code=403)

    is_public = path in PUBLIC_PATHS or path.startswith("/static/") or is_oauth_callback
    user, auth_mode, role, gl_user = _authenticate_request(request)
    request.state.console_user = user
    request.state.console_role = role
    request.state.console_auth_mode = auth_mode
    request.state.gitlab_user = gl_user
    qa_group_ids: list[int] = []
    if role in ("qa", "pm", "operator") and user:
        u_row = console_auth.get_console_user(user)
        if u_row:
            qa_group_ids = list(u_row.get("app_group_ids") or [])
    request.state.qa_app_group_ids = qa_group_ids

    if not is_public and not user:
        accept = request.headers.get("accept", "")
        if path in ("/", "/console") and "text/html" in accept:
            resp = RedirectResponse(url="/login", status_code=302)
            resp.headers["Cache-Control"] = "no-store"
            return resp
        return JSONResponse(
            {"detail": "请先登录 FDE 控制台（管理员或 GitLab 账号）"},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="FDE"', "Cache-Control": "no-store"},
        )

    if not is_public and role != "admin" and not _is_member_allowed(request.method, path, role):
        return JSONResponse(
            {"detail": "当前账号角色无权执行此操作（管理员/研发/测试人员权限边界已隔离）"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    response = await call_next(request)
    if (is_oauth_callback and role != "admin"
            and getattr(request.state, "oauth_console_user", None) == "admin"
            and response.status_code in (302, 303)):
        _set_session_cookie(response, request, _issue_session_token("admin"))
    if not path.startswith("/static/") and not path.startswith("/api/product/attachments/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(default="admin", min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)


@app.get("/api/product/auth/status")
def auth_status(request: Request):
    user, auth_mode, role, gl_user = _authenticate_request(request)
    display_name = user or ""
    if role == "member" and gl_user:
        display_name = gl_user.get("name") or gl_user.get("username") or display_name
    elif role in ("qa", "pm", "operator") and user:
        row = console_auth.get_console_user(user)
        if row:
            display_name = row.get("display_name") or user
    return {
        "authenticated": bool(user),
        "username": user or "",
        "role": role,
        "is_admin": role == "admin",
        "is_qa": role == "qa",
        "display_name": display_name,
        "gitlab_user": gl_user,
        "oauth_configured": _gitlab_oauth_configured(),
        "managed_product": product_runtime.enabled(),
        "auth_mode": auth_mode,
    }


@app.post("/api/product/auth/login")
def auth_login(body: LoginRequest, request: Request, response: Response):
    if not product_runtime.enabled():
        return {"ok": True, "username": "admin", "role": "admin", "managed_product": False}
    uname = body.username.strip()
    rate_key = _login_rate_key(request, uname)
    wait_sec = _check_login_rate_limit(rate_key)
    if wait_sec > 0:
        raise HTTPException(429, f"登录失败次数过多，请在 {wait_sec} 秒后重试")
    if uname == "admin":
        if not product_runtime.verify_admin_password(body.password):
            _record_login_failure(rate_key)
            raise HTTPException(401, "管理员账号或密码错误")
        _clear_login_failures(rate_key)
        token = _issue_session_token("admin", role="admin")
        _set_session_cookie(response, request, token)
        return {"ok": True, "username": "admin", "role": "admin", "display_name": "管理员", "managed_product": True}
    qa_user = console_auth.authenticate_console_user(uname, body.password)
    if not qa_user:
        _record_login_failure(rate_key)
        raise HTTPException(401, "账号或密码错误，或该账号已停用")
    _clear_login_failures(rate_key)
    token = _issue_session_token(qa_user["username"], role=qa_user["role"])
    _set_session_cookie(response, request, token)
    return {
        "ok": True,
        "username": qa_user["username"],
        "role": qa_user["role"],
        "display_name": qa_user["display_name"],
        "managed_product": True,
    }


@app.post("/api/product/auth/logout")
def auth_logout(request: Request, response: Response):
    response.delete_cookie(key=SESSION_COOKIE, path="/")
    _revoke_gitlab_session(request, response)
    return {"ok": True}


@app.post("/api/product/auth/change-password")
def auth_change_password(body: ChangePasswordRequest, request: Request, response: Response):
    if not product_runtime.enabled():
        raise HTTPException(409, "当前为本地联调免密模式；在 Docker 独立产品模式下支持在线修改密码")
    role = getattr(request.state, "console_role", "admin")
    username = getattr(request.state, "console_user", "admin")
    try:
        if role == "admin":
            product_runtime.change_admin_password(body.current_password, body.new_password)
            token = _issue_session_token("admin", role="admin")
        else:
            console_auth.change_console_user_password(username, body.current_password, body.new_password)
            token = _issue_session_token(username, role=role)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    _set_session_cookie(response, request, token)
    return {"ok": True, "message": "密码已更新，当前会话已自动刷新"}


class CreateConsoleUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=2, max_length=48)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=6, max_length=128)
    role: str = Field(default="qa", pattern=r"^(qa|pm|operator)$")
    feishu_open_id: str = Field(default="", max_length=128)
    app_group_ids: list[int] = Field(default_factory=list, max_length=50)


class UpdateConsoleUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    password: str | None = Field(default=None, min_length=6, max_length=128)
    feishu_open_id: str | None = Field(default=None, max_length=128)
    app_group_ids: list[int] | None = Field(default=None, max_length=50)
    enabled: bool | None = None


@app.get("/api/product/users")
def list_platform_users():
    return {"items": console_auth.list_console_users()}


@app.post("/api/product/users")
def create_platform_user(body: CreateConsoleUserRequest):
    try:
        user = console_auth.create_console_user(
            body.username, body.display_name, body.password,
            role=body.role, feishu_open_id=body.feishu_open_id,
            app_group_ids=body.app_group_ids,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(409, f"账号 {body.username} 已存在") from None
        raise HTTPException(500, f"创建账号失败: {exc}") from None
    return {"ok": True, "user": user, "message": f"已创建独立账号 {user['username']} ({user['role'].upper()})"}


@app.put("/api/product/users/{user_id}")
def update_platform_user(user_id: int, body: UpdateConsoleUserRequest):
    try:
        user = console_auth.update_console_user(
            user_id,
            display_name=body.display_name,
            password=body.password,
            feishu_open_id=body.feishu_open_id,
            app_group_ids=body.app_group_ids,
            enabled=body.enabled,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if not user:
        raise HTTPException(404, "账号不存在或未提供更新字段")
    return {"ok": True, "user": user, "message": f"账号 {user['username']} 已更新"}


@app.delete("/api/product/users/{user_id}")
def delete_platform_user(user_id: int):
    deleted = console_auth.delete_console_user(user_id)
    if not deleted:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "deleted": deleted, "message": f"已删除独立账号 {deleted['username']}"}


@app.get("/login")
def login_page():
    return FileResponse(BASE_DIR / "static" / "login.html")


@app.get("/")
def root_console():
    return FileResponse(BASE_DIR / "static" / "console.html")


class InternalFeishuRequirementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=8000)
    chat_id: str = Field(default="", max_length=128)
    message_id: str = Field(default="", max_length=128)
    sender_open_id: str = Field(default="", max_length=128)
    reporter_name: str = Field(default="feishu-user", max_length=120)
    explicit_project_ids: list[int] = Field(default_factory=list, max_length=20)


@app.post("/internal/v2/feishu-requirement")
def internal_feishu_create_requirement(body: InternalFeishuRequirementRequest):
    from . import requirement_engine
    try:
        return requirement_engine.create_requirement_from_feishu(
            title=body.title,
            description=body.description,
            chat_id=body.chat_id,
            message_id=body.message_id,
            sender_open_id=body.sender_open_id,
            reporter_name=body.reporter_name,
            explicit_project_ids=body.explicit_project_ids or None,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        raise HTTPException(500, f"v2 跨仓建单失败: {exc}") from None


@app.get("/internal/v2/feishu-requirement/{req_id}/status")
def internal_feishu_requirement_status(req_id: str):
    from . import requirement_engine
    info = requirement_engine.get_requirement_status_summary(req_id)
    if not info:
        raise HTTPException(404, "requirement-not-found")
    return info


class InternalFeishuCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_name: str = Field(default="飞书群成员", max_length=120)
    reason: str = Field(default="通过飞书群指令取消作废", max_length=500)


@app.post("/internal/v2/feishu-requirement/{req_id}/cancel")
def internal_feishu_requirement_cancel(req_id: str, body: InternalFeishuCancelRequest):
    from . import requirement_engine
    try:
        res = requirement_engine.cancel_requirement(
            req_id,
            actor_name=body.actor_name,
            actor_role="admin",
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except (RuntimeError, PermissionError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {
        "result": "cancelled",
        "task_id": str(res.get("id") or req_id),
        "requirement_code": str(res.get("code") or ""),
        "status": "已取消",
        "mode": "v2-cancelled",
    }


class InternalFeishuQARequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=8000)
    chat_id: str = Field(default="", max_length=128)
    sender_open_id: str = Field(default="", max_length=128)
    sender_name: str = Field(default="群成员", max_length=120)


@app.post("/internal/v2/feishu-qa")
def internal_feishu_project_qa(body: InternalFeishuQARequest):
    from . import requirement_engine
    try:
        return requirement_engine.answer_project_question_readonly(
            body.question,
            chat_id=body.chat_id,
            sender_name=body.sender_name,
        )
    except Exception as exc:
        raise HTTPException(502, f"项目只读问答暂时不可用: {exc}") from None


@app.get("/health")
def health():
    return {"status": "ok", "service": "fde-product-console"}


@app.get("/healthz")
@app.get("/readyz")
def readiness():
    if not product_runtime.enabled():
        return {"status": "ok", "service": "fde-product-console", "db": "local"}
    try:
        with console_auth._db_conn("console") as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "service": "fde-product-console", "db": "ok"}
    except Exception as exc:
        return JSONResponse(
            {"status": "degraded", "service": "fde-product-console", "db": f"error: {type(exc).__name__}"},
            status_code=503,
        )
