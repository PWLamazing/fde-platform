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
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import product_runtime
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

app = FastAPI(title="FDE Enterprise Product Console", docs_url="/api/docs")
mount_product_console(app)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def _issue_session_token(username: str = "admin", ttl: int = SESSION_TTL_SECONDS) -> str:
    exp = int(time.time()) + ttl
    payload = f"{username}:{exp}".encode("utf-8")
    sig = hmac.new(product_runtime.session_signing_key(), payload, hashlib.sha256).hexdigest()
    return f"{username}.{exp}.{sig}"


def _verify_session_token(token: str) -> str | None:
    if not token or token.count(".") != 2:
        return None
    username, raw_exp, sig = token.split(".", 2)
    if username != "admin" or not raw_exp.isdigit():
        return None
    exp = int(raw_exp)
    if exp < int(time.time()):
        return None
    expected = hmac.new(
        product_runtime.session_signing_key(),
        f"{username}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return username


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
    cookie_user = _verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
    if cookie_user:
        gl_sess = _current_gitlab_session(request)
        return cookie_user, "cookie", "admin", (gl_sess.get("user") if gl_sess else None)
    basic_user = _verify_basic_auth(request.headers.get("authorization", ""))
    if basic_user:
        return basic_user, "basic", "admin", None
    gl_sess = _current_gitlab_session(request)
    if gl_sess and isinstance(gl_sess.get("user"), dict):
        gl_user = gl_sess["user"]
        return str(gl_user.get("username") or "gitlab-user"), "gitlab_oauth", "member", gl_user
    return None, "anonymous", "anonymous", None


def _is_member_allowed(method: str, path: str) -> bool:
    """Explicit fail-closed allowlist for non-admin GitLab SSO members."""
    if path in ("/", "/console"):
        return method == "GET"
    if path in (
        "/api/product/auth/status",
        "/api/product/gitlab/oauth/status",
        "/api/product/gitlab/oauth/login",
        "/api/product/gitlab/oauth/callback",
        "/api/product/overview",
        "/api/product/projects",
        "/api/product/tasks",
        "/api/product/knowledge",
    ):
        return method == "GET"
    if path in (
        "/api/product/auth/logout",
        "/api/product/gitlab/oauth/logout",
        "/api/product/tasks/create",
    ):
        return method == "POST"
    if method == "GET" and path.startswith("/api/product/tasks/") and path.endswith("/detail"):
        return True
    if method == "POST" and path.startswith("/api/product/tasks/") and path.endswith("/review-action"):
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
    "/login",
    "/api/product/auth/status",
    "/api/product/auth/login",
    "/api/product/auth/logout",
    "/api/product/gitlab/oauth/login",
}


@app.middleware("http")
async def product_boundary(request: Request, call_next):
    path = request.url.path
    if not product_runtime.enabled() or path == "/health":
        request.state.console_user = "admin"
        request.state.console_role = "admin"
        request.state.console_auth_mode = "local"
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

    if not is_public and role != "admin" and not _is_member_allowed(request.method, path):
        return JSONResponse(
            {"detail": "该操作仅限 FDE 管理员执行，普通成员仅可查看任务、代码 Diff 并执行本人权限内的 MR 审核"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    response = await call_next(request)
    if (is_oauth_callback and role != "admin"
            and getattr(request.state, "oauth_console_user", None) == "admin"
            and response.status_code in (302, 303)):
        _set_session_cookie(response, request, _issue_session_token("admin"))
    if not path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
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
    return {
        "authenticated": bool(user),
        "username": user or "",
        "role": role,
        "is_admin": role == "admin",
        "display_name": (gl_user.get("name") or gl_user.get("username")) if (role == "member" and gl_user) else (user or ""),
        "gitlab_user": gl_user,
        "oauth_configured": _gitlab_oauth_configured(),
        "managed_product": product_runtime.enabled(),
        "auth_mode": auth_mode,
    }


@app.post("/api/product/auth/login")
def auth_login(body: LoginRequest, request: Request, response: Response):
    if not product_runtime.enabled():
        return {"ok": True, "username": "admin", "role": "admin", "managed_product": False}
    if body.username.strip() != "admin" or not product_runtime.verify_admin_password(body.password):
        raise HTTPException(401, "管理员账号或密码错误")
    token = _issue_session_token("admin")
    _set_session_cookie(response, request, token)
    return {"ok": True, "username": "admin", "role": "admin", "managed_product": True}


@app.post("/api/product/auth/logout")
def auth_logout(request: Request, response: Response):
    response.delete_cookie(key=SESSION_COOKIE, path="/")
    _revoke_gitlab_session(request, response)
    return {"ok": True}


@app.post("/api/product/auth/change-password")
def auth_change_password(body: ChangePasswordRequest, request: Request, response: Response):
    if not product_runtime.enabled():
        raise HTTPException(409, "当前为本地联调免密模式；在 Docker 独立产品模式下支持在线修改管理员密码")
    try:
        product_runtime.change_admin_password(body.current_password, body.new_password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    token = _issue_session_token("admin")
    _set_session_cookie(response, request, token)
    return {"ok": True, "message": "管理员密码已更新，当前会话已自动刷新"}


@app.get("/login")
def login_page():
    return FileResponse(BASE_DIR / "static" / "login.html")


@app.get("/")
def root_console():
    return FileResponse(BASE_DIR / "static" / "console.html")


@app.get("/health")
def health():
    return {"status": "ok", "service": "fde-product-console"}
