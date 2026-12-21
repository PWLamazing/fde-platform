"""Tests for the Full-Web FDE Product Console (/console and /api/product/*)."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from app.product_server import app


def test_product_console_ui_and_health():
    client = TestClient(app)
    res_health = client.get("/health")
    assert res_health.status_code == 200
    assert res_health.json() == {"status": "ok", "service": "fde-product-console"}

    res_root = client.get("/")
    assert res_root.status_code == 200
    assert "Feishu-Driven Engineering · 全网页化产品总控台" in res_root.text

    res_console = client.get("/console")
    assert res_console.status_code == 200
    assert "tab-overview" in res_console.text
    assert "tab-tasks" in res_console.text
    assert "tab-pipeline" in res_console.text
    assert "tab-register" in res_console.text
    assert "tab-knowledge" in res_console.text
    assert "tab-audit" in res_console.text

    res_js = client.get("/static/console.js")
    assert res_js.status_code == 200
    assert "/api/product/overview" in res_js.text

    res_login = client.get("/login")
    assert res_login.status_code == 200
    assert "登录 FDE 研发协同平台" in res_login.text

    res_ready = client.get("/readyz")
    assert res_ready.status_code == 200
    assert res_ready.json()["status"] == "ok"


def test_product_console_session_login_change_password_and_structured_settings(tmp_path, monkeypatch):
    import base64
    from app import product_runtime

    monkeypatch.setenv("FDE_PRODUCT_MODE", "1")
    monkeypatch.setenv("FDE_CONSOLE_PUBLIC_ORIGIN", "http://testserver")
    monkeypatch.setattr(product_runtime, "ROOT", tmp_path)
    (tmp_path / "db").mkdir(parents=True)
    for role in ("worker", "supervisor", "broker"):
        (tmp_path / role).mkdir(parents=True, exist_ok=True)
        (tmp_path / role / f"{role}_git_identity").write_text("dummy-private-key\n", encoding="utf-8")
        (tmp_path / role / f"{role}_git_identity.pub").write_text(f"ssh-ed25519 AAAA dummy-{role}\n", encoding="utf-8")
    product_runtime.initialize()
    initial_pw = (tmp_path / "setup" / "admin-password").read_text(encoding="utf-8").strip()

    client = TestClient(app, base_url="http://testserver")
    # Browser anonymous GET / redirects to /login
    r_root = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r_root.status_code == 302
    assert r_root.headers["location"] == "/login"

    # Anonymous API call stays 401
    assert client.get("/api/product/settings").status_code == 401

    # Wrong password rejected
    assert client.post("/api/product/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401

    # Valid login sets HttpOnly session cookie
    r_login = client.post("/api/product/auth/login", json={"username": "admin", "password": initial_pw})
    assert r_login.status_code == 200
    assert "fde_console_session" in r_login.cookies
    old_cookie = r_login.cookies["fde_console_session"]

    # Authenticated session reads settings & saves structured visual fields without raw JSON
    r_set = client.get("/api/product/settings")
    assert r_set.status_code == 200
    assert "structured_runtime" in r_set.json()

    r_save = client.post("/api/product/settings", json={
        "gitlab_read_token": "dummy-gitlab-token-1",
        "feishu_app_id": "cli_visual123",
        "feishu_app_secret": "sec-visual-123",
        "feishu_allowed_chats": "oc_chat1",
        "feishu_allowed_users": "ou_user1",
        "feishu_intake_enabled": True,
    })
    assert r_save.status_code == 200
    assert product_runtime.read_role("feishu")["feishu_intake_enabled"] is True
    assert product_runtime.read_role("feishu-bridge")["enabled"] is True

    # Change admin password revokes old session cookie and keeps current client authenticated
    r_cpw = client.post("/api/product/auth/change-password", json={
        "current_password": initial_pw,
        "new_password": "NewStrongPassword#2026",
    })
    assert r_cpw.status_code == 200
    assert client.get("/api/product/settings").status_code == 200

    # Old cookie must now be rejected
    stale_client = TestClient(app, base_url="http://testserver")
    stale_client.cookies.set("fde_console_session", old_cookie)
    assert stale_client.get("/api/product/settings").status_code == 401

    # HTTP Basic Auth still works with new password
    basic_hdr = base64.b64encode(b"admin:NewStrongPassword#2026").decode()
    assert stale_client.get("/api/product/settings", headers={"Authorization": f"Basic {basic_hdr}"}).status_code == 200

    # Logout clears session
    assert client.post("/api/product/auth/logout").status_code == 200
    assert client.get("/api/product/settings").status_code == 401


def test_gitlab_oauth_pkce_and_real_identity_review_action(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from uuid import uuid4
    from app import product_console

    monkeypatch.delenv("FDE_PRODUCT_MODE", raising=False)
    monkeypatch.setattr(product_console, "_load_system_settings", lambda: {
        "gitlab_public_url": "http://gitlab.example:8081",
        "gitlab_internal_url": "http://gitlab.internal:8081",
        "gitlab_oauth_client_id": "client-id-demo",
        "gitlab_oauth_client_secret": "client-secret-demo",
    })

    tid = str(uuid4())
    audit_recorded = []
    notes_posted = []

    def fake_db_query(sql, params=()):
        if "FROM tasks t" in sql:
            return [{"id": tid, "project_id": 2, "gitlab_project_id": 4, "project_path": "team/app"}]
        if "FROM intake_execution_links" in sql:
            return []
        if "FROM external_actions" in sql:
            return [{"id": str(uuid4()), "head_sha": "a" * 40, "mr_iid": 7}]
        return []

    def fake_gitlab_user_api(method, path, token=None, *, payload=None, form=None, timeout=10.0):
        if method == "POST" and path == "/oauth/token":
            assert form["client_id"] == "client-id-demo"
            assert form["code"] == "auth-code-123"
            return 200, {"access_token": "gl-oauth-token-xyz", "expires_in": 3600}
        if method == "GET" and path == "/api/v4/user":
            assert token == "gl-oauth-token-xyz"
            return 200, {"id": 34, "username": "pwl", "name": "PWL", "state": "active", "bot": False, "is_admin": False}
        if method == "GET" and path == "/api/v4/projects/4/members/all/34":
            return 200, {"id": 34, "username": "pwl", "access_level": 40, "state": "active"}
        if method == "GET" and path == "/api/v4/projects/4/merge_requests/7":
            return 200, {"iid": 7, "state": "opened", "title": "Draft: fix bug", "sha": "a" * 40, "draft": True}
        if method == "POST" and path == "/api/v4/projects/4/merge_requests/7/approve":
            # Simulate GitLab CE free tier returning 404 on EE /approve
            return 404, {"message": "404 Not Found"}
        if method == "POST" and path == "/api/v4/projects/4/merge_requests/7/notes":
            notes_posted.append(payload["body"])
            return 201, {"id": 99, "body": payload["body"]}
        if method == "POST" and path == "/api/v4/projects/4/merge_requests/7/award_emoji":
            return 201, {"name": payload["name"]}
        raise AssertionError(f"Unexpected GitLab call: {method} {path}")

    monkeypatch.setattr(product_console, "_db_query", fake_db_query)
    monkeypatch.setattr(product_console, "_gitlab_user_api", fake_gitlab_user_api)
    monkeypatch.setattr(
        product_console,
        "_record_review_audit",
        lambda *args, **kwargs: audit_recorded.append((args, kwargs)),
    )

    client = TestClient(app, base_url="http://127.0.0.1:18095")
    # 1. Unconnected review must be rejected with 401
    r_unauth = client.post(f"/api/product/tasks/{tid}/review-action", json={"action": "approve", "comment": "LGTM"})
    assert r_unauth.status_code == 401

    # 2. Start PKCE OAuth login
    r_login = client.get("/api/product/gitlab/oauth/login", follow_redirects=False)
    assert r_login.status_code == 302
    qs = parse_qs(urlsplit(r_login.headers["location"]).query)
    assert qs["scope"] == ["api read_user"]
    assert qs["code_challenge_method"] == ["S256"]
    oauth_state = qs["state"][0]

    # 3. Complete callback -> sets fde_gl_session cookie
    r_cb = client.get(f"/api/product/gitlab/oauth/callback?state={oauth_state}&code=auth-code-123", follow_redirects=False)
    assert r_cb.status_code == 303
    assert "fde_gl_session" in r_cb.cookies

    # 4. Status shows connected real reviewer
    st = client.get("/api/product/gitlab/oauth/status").json()
    assert st["connected"] is True
    assert st["user"]["username"] == "pwl"

    # 5. Approve MR under real reviewer identity (GitLab CE graceful fallback + audit trail)
    r_approve = client.post(f"/api/product/tasks/{tid}/review-action", json={"action": "approve", "comment": "测试通过，同意合入"})
    assert r_approve.status_code == 200
    body = r_approve.json()
    assert body["actor"] == "pwl"
    assert body["approval_mode"] == "gitlab-ce-note-approval"
    assert len(notes_posted) == 1 and "FDE 审核批准" in notes_posted[0]
    assert len(audit_recorded) == 1

    # 6. Disconnect revokes session
    assert client.post("/api/product/gitlab/oauth/logout").status_code == 200
    assert client.get("/api/product/gitlab/oauth/status").json()["connected"] is False


def test_custom_model_and_multi_member_resident_settings(tmp_path, monkeypatch):
    from app import product_runtime
    from app.container_worker import Worker
    import resident_codegen_vm

    monkeypatch.setattr(product_runtime, "ROOT", tmp_path)
    (tmp_path / "db").mkdir(parents=True)
    for role in ("worker", "supervisor", "broker"):
        (tmp_path / role).mkdir(parents=True, exist_ok=True)
        (tmp_path / role / f"{role}_git_identity").write_text("dummy-private-key\n", encoding="utf-8")
        (tmp_path / role / f"{role}_git_identity.pub").write_text(f"ssh-ed25519 AAAA dummy-{role}\n", encoding="utf-8")
    product_runtime.initialize()

    # Save an arbitrary custom OpenAI-compatible model (e.g. DeepSeek / private Ollama HTTP) + multi-member mode
    product_runtime.save_settings({
        "gitlab_read_token": "dummy-gitlab-token-3",
        "model_base_url": "http://10.0.0.5:11434/v1",
        "model_name": "deepseek-coder-v3",
        "model_reasoning_effort": "",
        "model_api_style": "chat_completions",
        "model_api_key": "custom-api-key-123",
        "resident_runtime_json": '{"gateway":{"resident":{"enabled":true,"allow_any_bound_member":true}}}',
    })
    wk = product_runtime.read_role("worker")
    brk = product_runtime.read_role("broker")
    assert wk["model_http"]["model"] == "deepseek-coder-v3"
    assert wk["model_http"]["api_style"] == "chat_completions"
    assert wk["model_http"]["reasoning_effort"] == ""
    assert brk["allow_any_bound_member"] is True

    # Worker metadata validation accepts custom model name
    val = Worker.validate_generation(
        {"model": "deepseek-coder-v3", "effort": "none", "response_id": "chat-abc123", "candidate": {}},
        expected_model="deepseek-coder-v3",
    )
    assert val["model"] == "deepseek-coder-v3"
    assert resident_codegen_vm._parse_json_candidate('```json\n{"summary":"ok","files":[]}\n```') == {"summary": "ok", "files": []}


def test_module_ownership_matrix_and_route_preview():
    from app.module_router import resolve_mr_assignment

    modules = [
        {
            "key": "auth",
            "name": "登录与权限",
            "path_prefixes": ["src/views/login/", "src/router/"],
            "keywords": ["登录", "Token", "权限"],
            "owner": {"id": 12, "username": "zhangsan", "feishu_open_id": "ou_zs123"},
            "reviewer": {"id": 1, "username": "lead_a"},
        },
        {
            "key": "order",
            "name": "订单与结算",
            "path_prefixes": ["src/views/order/", "src/api/order/"],
            "keywords": ["订单", "支付", "退款"],
            "owner": {"id": 18, "username": "lisi", "feishu_open_id": "ou_ls456"},
            "reviewer": {"id": 2, "username": "lead_b"},
        },
        {
            "key": "default",
            "name": "默认兜底",
            "path_prefixes": ["."],
            "keywords": [],
            "owner": {"id": 34, "username": "pwl"},
            "reviewer": {"id": 1, "username": "lead_a"},
            "is_default": True,
        },
    ]

    # Stage A: Issue text routing
    r_issue = resolve_mr_assignment(modules, title="订单页点击退款报错 500", description="客户退款接口异常")
    assert r_issue["stage"] == "issue_text"
    assert r_issue["primary_module_key"] == "order"
    assert r_issue["assignee_ids"] == [18]
    assert r_issue["reviewer_ids"] == [2]
    assert "ou_ls456" in r_issue["feishu_mentions"]

    # Stage B: Multi-module changed paths routing (overrides issue text)
    r_paths = resolve_mr_assignment(
        modules,
        changed_paths=["src/views/login/index.vue", "src/views/order/refund.ts"],
        title="跨模块修复",
    )
    assert r_paths["stage"] == "changed_paths"
    assert set(r_paths["assignee_ids"]) == {12, 18}
    assert set(r_paths["reviewer_ids"]) == {1, 2}

    # Route-preview HTTP endpoint
    client = TestClient(app)
    resp = client.post(
        "/api/product/projects/1/route-preview",
        json={"title": "登录 Token 过期", "changed_paths": [], "modules_override": modules},
    )
    assert resp.status_code == 200
    assert resp.json()["primary_module_key"] == "auth"
    assert resp.json()["assignee_ids"] == [12]

    # Shared vs Exclusive ownership modes with actor
    mixed_modules = [
        {
            "key": "common",
            "name": "公共组件",
            "ownership_mode": "shared",
            "path_prefixes": ["src/common/", "utils.py"],
            "keywords": ["公共", "工具"],
            "owner": {"id": 42, "username": "dev_a"},
            "reviewer": {"id": 41, "username": "fde_reviewer_front"},
        },
        {
            "key": "auth",
            "name": "登录模块",
            "ownership_mode": "exclusive",
            "path_prefixes": ["login.py"],
            "keywords": ["登录"],
            "owner": {"id": 42, "username": "dev_a"},
            "reviewer": {"id": 41, "username": "fde_reviewer_front"},
        },
    ]
    # dev_b edits shared utils.py -> assigned to dev_b (actor), reviewed by fde_reviewer_front
    r_shared = resolve_mr_assignment(
        mixed_modules,
        changed_paths=["utils.py"],
        actor={"id": 43, "username": "dev_b"},
    )
    assert r_shared["assignee_ids"] == [43]
    assert r_shared["reviewer_ids"] == [41]
    assert r_shared["matched_modules"][0]["ownership_mode"] == "shared"

    # dev_b edits exclusive login.py -> assigned to exclusive owner dev_a (42)
    r_excl = resolve_mr_assignment(
        mixed_modules,
        changed_paths=["login.py"],
        actor={"id": 43, "username": "dev_b"},
    )
    assert r_excl["assignee_ids"] == [42]
    assert r_excl["reviewer_ids"] == [41]

    # Route-preview HTTP endpoint with actor for shared module
    resp_shared = client.post(
        "/api/product/projects/1/route-preview",
        json={
            "title": "修改公共工具",
            "changed_paths": ["utils.py"],
            "actor": {"id": 43, "username": "dev_b", "name": "dev_b", "feishu_open_id": ""},
            "modules_override": mixed_modules,
        },
    )
    assert resp_shared.status_code == 200
    assert resp_shared.json()["assignee_ids"] == [43]
    assert resp_shared.json()["reviewer_ids"] == [41]

    # Non-developer reporter (QA/Ops) edits shared utils.py -> MUST NOT assign to actor, falls back to module default owner (42)
    resp_qa = client.post(
        "/api/product/projects/1/route-preview",
        json={
            "title": "测试提单：公共工具文案优化",
            "changed_paths": ["utils.py"],
            "actor": {"id": 43, "username": "dev_b", "name": "dev_b", "feishu_open_id": ""},
            "actor_is_reporter": True,
            "reporter_label": "测试-张三",
            "modules_override": mixed_modules,
        },
    )
    assert resp_qa.status_code == 200
    assert resp_qa.json()["assignee_ids"] == [42]
    assert resp_qa.json()["reviewer_ids"] == [41]
    assert resp_qa.json()["actor_is_reporter"] is True
    assert "测试-张三" in resp_qa.json()["summary_markdown"]


def test_feishu_group_reporter_allow_all_and_role_parsing(tmp_path, monkeypatch):
    import json
    from app import product_runtime
    from app.feishu_intake import parse_binding_role

    assert parse_binding_role("[ROLE:group_reporter][LABEL:测试与运营团队] 群内全员提单") == ("group_reporter", "测试与运营团队")
    assert parse_binding_role("[ROLE:reporter][LABEL:测试-张三] 单人提单") == ("reporter", "测试-张三")
    assert parse_binding_role("普通研发绑定") == ("developer", "")

    monkeypatch.setattr(product_runtime, "ROOT", tmp_path)
    (tmp_path / "db").mkdir(parents=True)
    for role in ("worker", "supervisor", "broker"):
        (tmp_path / role).mkdir(parents=True, exist_ok=True)
        (tmp_path / role / f"{role}_git_identity").write_text("dummy-private-key\n", encoding="utf-8")
        (tmp_path / role / f"{role}_git_identity.pub").write_text(f"ssh-ed25519 AAAA dummy-{role}\n", encoding="utf-8")
    product_runtime.initialize()
    product_runtime.save_settings({
        "gitlab_read_token": "dummy-gitlab-token-4",
        "feishu_app_id": "cli_testapp999",
        "feishu_app_secret": "feishu-secret-test",
        "feishu_allowed_chats": "oc_group999",
        "feishu_allowed_users": "",
        "feishu_allow_all_chat_members": True,
        "feishu_runtime_json": json.dumps({"feishu_intake_enabled": True}),
    })
    fb = product_runtime.read_role("feishu-bridge")
    assert fb["enabled"] is True
    assert fb["allow_chat"] == "oc_group999"
    assert fb["allow_from"] == "*"
    feishu_role = product_runtime.read_role("feishu")
    assert feishu_role["ai_router"]["enabled"] is True
    assert feishu_role["ai_router"]["model"] == "gpt-4o"


def test_ai_semantic_routing_with_anti_hallucination_and_fallback(monkeypatch):
    from app import module_router

    modules = [
        {
            "key": "front_form",
            "name": "表单与交互逻辑",
            "description": "负责输入校验、表单提交与后端接口联动",
            "ownership_mode": "exclusive",
            "path_prefixes": ["form.js"],
            "keywords": ["表单", "提交"],
            "owner": {"id": 42, "username": "dev_a"},
            "reviewer": {"id": 41, "username": "fde_reviewer_front"},
        },
        {
            "key": "front_ui",
            "name": "页面结构与样式",
            "description": "负责界面配色、字体大小、视觉排版与按钮外观",
            "ownership_mode": "exclusive",
            "path_prefixes": ["index.html", "styles.css"],
            "keywords": ["页面", "样式"],
            "owner": {"id": 43, "username": "dev_b"},
            "reviewer": {"id": 41, "username": "fde_reviewer_front"},
        },
        {
            "key": "front_common",
            "name": "公共文档与兜底",
            "ownership_mode": "shared",
            "path_prefixes": ["README.md", "."],
            "keywords": ["文档"],
            "owner": {"id": 42, "username": "dev_a"},
            "reviewer": {"id": 41, "username": "fde_reviewer_front"},
            "is_default": True,
        },
    ]

    # Mock LLM returning <think> block + markdown fenced JSON + 1 hallucinated key
    def fake_llm(cfg, sys_prompt, user_prompt, *, timeout=8.0):
        return (
            "<think>用户反馈文字太淡属于视觉样式，手机号未提醒属于输入校验。</think>\n"
            "```json\n"
            '{"module_keys":["front_ui","front_form","fake_nonexistent"],"confidence":"high",'
            '"reasons":{"front_ui":"字体太淡属于视觉配色","front_form":"手机号格式提醒属于校验逻辑"}}\n'
            "```"
        )

    monkeypatch.setattr(module_router, "_call_ai_router_http", fake_llm)
    ai_cfg = {"base_url": "https://example.com/v1", "model": "Xing4.1-Preview", "key": "k", "api_style": "auto"}

    # Plain natural language that matches NO keywords -> triggers AI semantic routing
    res = module_router.resolve_mr_assignment(
        modules,
        title="输入手机号填错没红字提醒，而且文字颜色太淡看不清",
        actor_is_reporter=True,
        reporter_label="运营-小李",
        ai_model_config=ai_cfg,
        ai_mode="auto",
    )
    assert res["stage"] == "ai_semantic"
    assert res["ai_routing"]["used"] is True
    assert res["ai_routing"]["confidence"] == "high"
    # Hallucinated key filtered out; both real modules matched
    assert [m["key"] for m in res["matched_modules"]] == ["front_ui", "front_form"]
    assert set(res["assignee_ids"]) == {42, 43}
    assert res["reviewer_ids"] == [41]
    assert "AI 语义判断" in res["summary_markdown"]
    assert "运营-小李" in res["summary_markdown"]

    # When AI raises timeout/network error -> graceful fallback to default module
    def broken_llm(cfg, sys_prompt, user_prompt, *, timeout=8.0):
        raise TimeoutError("simulated timeout")

    monkeypatch.setattr(module_router, "_call_ai_router_http", broken_llm)
    res_fb = module_router.resolve_mr_assignment(
        modules,
        title="文字颜色太淡看不清",
        ai_model_config=ai_cfg,
        ai_mode="auto",
    )
    assert res_fb["stage"] == "default_module"
    assert res_fb["primary_module_key"] == "front_common"
    assert res_fb["ai_routing"]["attempted"] is True
    assert res_fb["ai_routing"]["used"] is False
    assert "TimeoutError" in res_fb["ai_routing"]["error"]


def test_product_runtime_supervisor_bridge_key_not_shadowed_by_feishu_bridge(tmp_path, monkeypatch):
    import json
    from app import product_runtime

    monkeypatch.setattr(product_runtime, "ROOT", tmp_path)
    (tmp_path / "db").mkdir(parents=True)
    for role in ("worker", "supervisor", "broker"):
        (tmp_path / role).mkdir(parents=True, exist_ok=True)
        (tmp_path / role / f"{role}_git_identity").write_text("dummy-private-key\n", encoding="utf-8")
        (tmp_path / role / f"{role}_git_identity.pub").write_text(f"ssh-ed25519 AAAA dummy-{role}\n", encoding="utf-8")
    product_runtime.initialize()
    product_runtime.save_settings({
        "gitlab_read_token": "dummy-gitlab-token-2",
        "feishu_app_id": "cli_testapp123",
        "feishu_app_secret": "feishu-secret-do-not-leak",
        "feishu_allowed_chats": "oc_chat123",
        "feishu_allowed_users": "ou_user123",
        "feishu_runtime_json": json.dumps({"feishu_intake_enabled": True}),
    })
    sup = product_runtime.read_role("supervisor")
    fb = product_runtime.read_role("feishu-bridge")
    assert isinstance(sup["bridge_key"], str)
    assert sup["bridge_key"].endswith("bridge_key")
    assert "feishu-secret-do-not-leak" not in json.dumps(sup)
    assert fb["enabled"] is True
    assert fb["app_id"] == "cli_testapp123"
