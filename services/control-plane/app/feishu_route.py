"""Optional authenticated internal route. Registering it never enables intake."""
import base64
import hashlib
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import product_runtime
from .feishu_intake import (
    IntakeError,
    PostgresIntake,
    REPOSITORY_FIELD,
    command,
    parse_binding_role,
    parse_signed,
    result_command,
    status_command,
)


def register(app,git_request):
    def signed_message(request):
        settings=app.state.settings
        if request.headers.get('content-encoding'):
            raise HTTPException(415,'不支持压缩收件请求')
        if request.headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
            raise HTTPException(415,'需要JSON收件请求')
        body=bytearray()
        async def read_body():
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body)>32768:raise HTTPException(413,'收件内容过大')
            try:
                keys={k:base64.b64decode(v,validate=True) for k,v in settings.get('feishu_relay_keys',{}).items()}
                identity_key=base64.b64decode(settings.get('feishu_identity_key',''),validate=True)
            except (ValueError,TypeError):raise HTTPException(503,'收件密钥配置不可用') from None
            try:
                relay,message=parse_signed(bytes(body),request.headers,keys=keys)
            except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None
            return relay,message,identity_key
        return read_body()

    async def journal_for(request):
        relay,message,identity_key=await signed_message(request)
        settings=app.state.settings
        token=settings.get('feishu_gitlab_read_token','')
        if not isinstance(token,str) or len(token)<16:raise HTTPException(503,'gitlab-read-identity-unavailable')
        def registered(project_id):
            with app.state.pool.connection() as conn:
                project=conn.execute("""
                    SELECT p.gitlab_project_id,p.path,
                           COALESCE(r.config#>>'{project,default_branch}',r.config->>'default_branch') AS branch
                      FROM projects p
                 LEFT JOIN project_config_heads h ON h.project_id=p.id
                 LEFT JOIN project_config_revisions r ON r.project_id=h.project_id AND r.version=h.version
                     WHERE p.id=%s
                """,(project_id,)).fetchone()
            if not project:
                raise IntakeError(403,'project-mapping-changed')
            return project

        def member(project_id,user_id):
            scope=registered(project_id)
            gitlab_id=scope['gitlab_project_id']
            project=git_request('GET',f'/api/v4/projects/{gitlab_id}',token)
            if (project.get('id')!=gitlab_id or project.get('path_with_namespace')!=scope['path']
                    or project.get('archived') is True):
                raise IntakeError(403,'project-mapping-changed')
            return git_request('GET',f'/api/v4/projects/{gitlab_id}/members/all/{user_id}',token)

        def baseline(project_id):
            scope=registered(project_id)
            branch_name=scope['branch'] or ('main' if project_id==1 and scope['gitlab_project_id']==2 else None)
            if not branch_name:
                raise IntakeError(403,'project-branch-unavailable')
            branch=git_request('GET',f"/api/v4/projects/{scope['gitlab_project_id']}/repository/branches/{quote(branch_name,safe='')}",token)
            if branch.get('name')!=branch_name or branch.get('protected') is not True:
                raise IntakeError(403,'default-branch-protection-changed')
            return branch.get('commit',{}).get('id')
        return relay,message,PostgresIntake(app.state.pool,identity_key=identity_key,
            member_provider=member,baseline_provider=baseline,
            ai_router_config=settings.get('ai_router'))

    def _v2_internal_headers(settings):
        ikey = str(settings.get('feishu_identity_key') or '').strip()
        if not ikey:
            return None
        tok = hashlib.sha256(('fde-internal-v2:' + ikey).encode('utf-8')).hexdigest()
        return {'Host': 'fde-product-console:18095', 'X-FDE-Internal-Auth': tok}

    def _try_v2_feishu_intake(settings, relay, message, journal):
        if not product_runtime.enabled():
            return None
        headers = _v2_internal_headers(settings)
        if not headers:
            return None
        title, description = command(message)
        reporter_name = '飞书群成员'
        with app.state.pool.connection() as conn:
            try:
                _, binding = journal._resolve_binding(conn, relay, message)
                role, reporter_label = parse_binding_role(binding.get('reason'))
                reporter_name = reporter_label or str(binding.get('gitlab_username') or '飞书群成员')
            except IntakeError:
                ag_row = conn.execute(
                    "SELECT code, name FROM app_groups WHERE enabled = true AND feishu_chat_ids ? %s LIMIT 1",
                    (message.chat_id,),
                ).fetchone()
                if not ag_row:
                    raise
                reporter_name = f"{ag_row['name']}({ag_row['code']})群成员"
            projects = conn.execute('SELECT id, path FROM projects ORDER BY id').fetchall()

        # Only pin a single project if the message explicitly wrote `仓库：xxx`
        explicit_pids = []
        explicit_hints = REPOSITORY_FIELD.findall(description)
        if explicit_hints:
            for hint in explicit_hints:
                key = hint.strip().casefold()
                for p in projects:
                    if p['path'].casefold() == key or ('/' not in key and p['path'].rsplit('/', 1)[-1].casefold() == key):
                        if int(p['id']) not in explicit_pids:
                            explicit_pids.append(int(p['id']))

        clean_title = title[9:].strip() if title.startswith('FDE-AUTO ') else title
        payload = {
            'title': clean_title or title,
            'description': description,
            'chat_id': message.chat_id,
            'message_id': message.message_id,
            'sender_open_id': message.sender_open_id,
            'reporter_name': reporter_name,
            'explicit_project_ids': explicit_pids,
        }
        try:
            with httpx.Client(timeout=9.5, follow_redirects=False, trust_env=False) as client:
                resp = client.post(
                    'http://fde-product-console:18095/internal/v2/feishu-requirement',
                    json=payload,
                    headers=headers,
                )
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            return None
        return None

    def _extract_v2_code_arg(text, prefix):
        raw = str(text or '').strip()
        if not raw.startswith(prefix):
            return None
        val = raw[len(prefix):].strip().split()[0] if raw[len(prefix):].strip() else ''
        if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{1,15}-\d{8}-\d{3,}', val):
            return val.upper()
        return None

    def _try_v2_status(settings, task_id):
        if not product_runtime.enabled():
            return None
        headers = _v2_internal_headers(settings)
        if not headers:
            return None
        try:
            with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
                resp = client.get(
                    f'http://fde-product-console:18095/internal/v2/feishu-requirement/{task_id}/status',
                    headers=headers,
                )
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            return None
        return None

    def _try_v2_cancel(settings, task_id, actor_name='飞书群成员', reason='通过飞书群指令取消作废'):
        if not product_runtime.enabled():
            return None
        headers = _v2_internal_headers(settings)
        if not headers:
            return None
        try:
            with httpx.Client(timeout=10.0, follow_redirects=False, trust_env=False) as client:
                resp = client.post(
                    f'http://fde-product-console:18095/internal/v2/feishu-requirement/{task_id}/cancel',
                    json={'actor_name': actor_name, 'reason': reason},
                    headers=headers,
                )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 409:
                detail = ''
                try:
                    detail = str(resp.json().get('detail') or '')
                except Exception:
                    pass
                raise IntakeError(409, detail or 'cannot-cancel-requirement')
        except IntakeError:
            raise
        except Exception:
            return None
        return None

    def _try_v2_feishu_qa(settings, message, sender_name='群成员'):
        if not product_runtime.enabled():
            return None
        headers = _v2_internal_headers(settings)
        if not headers:
            return None
        payload = {
            'question': str(message.text or '').strip(),
            'chat_id': message.chat_id,
            'sender_open_id': message.sender_open_id,
            'sender_name': sender_name,
        }
        try:
            with httpx.Client(timeout=58.0, follow_redirects=False, trust_env=False) as client:
                resp = client.post(
                    'http://fde-product-console:18095/internal/v2/feishu-qa',
                    json=payload,
                    headers=headers,
                )
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            return None
        return None

    @app.post('/internal/feishu/ask')
    async def ask_readonly(request: Request):
        settings = app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404, '飞书问答未启用')
        try:
            relay, message, identity_key = await signed_message(request)
            sender_name = '群成员'
            try:
                from .feishu_intake import route_key, group_route_key
                with app.state.pool.connection() as conn:
                    row = conn.execute(
                        'SELECT gitlab_username, reason FROM feishu_bindings WHERE binding_key=%s AND enabled=true',
                        (route_key(message, identity_key=identity_key),),
                    ).fetchone()
                    if not row:
                        row = conn.execute(
                            'SELECT gitlab_username, reason FROM feishu_bindings WHERE binding_key=%s AND enabled=true',
                            (group_route_key(message, identity_key=identity_key),),
                        ).fetchone()
                if row:
                    _, label = parse_binding_role(row.get('reason'))
                    sender_name = label or str(row.get('gitlab_username') or '群成员')
            except Exception:
                pass
            qa_res = await run_in_threadpool(_try_v2_feishu_qa, settings, message, sender_name)
            if qa_res is None or not qa_res.get('answer'):
                raise HTTPException(503, '项目只读问答服务暂不可用')
            return qa_res
        except IntakeError as exc:
            raise HTTPException(exc.status, exc.code) from None

    @app.post('/internal/feishu/messages')
    async def intake(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务收件未启用')
        try:
            relay,message,journal=await journal_for(request)
            v2_res = await run_in_threadpool(_try_v2_feishu_intake, settings, relay, message, journal)
            if v2_res is not None:
                return v2_res
            return await run_in_threadpool(journal.accept,relay,message)
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/status')
    async def status(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务状态查询未启用')
        try:
            relay,message,journal=await journal_for(request)
            v2_code = _extract_v2_code_arg(message.text, 'FDE 查询任务 ')
            if v2_code:
                v2_st = await run_in_threadpool(_try_v2_status, settings, v2_code)
                if v2_st is not None:
                    return v2_st
            try:
                return await run_in_threadpool(journal.status,relay,message)
            except IntakeError as exc:
                if exc.status == 404:
                    tid = status_command(message)
                    v2_st = await run_in_threadpool(_try_v2_status, settings, str(tid))
                    if v2_st is not None:
                        return v2_st
                raise
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/cancel')
    async def cancel(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务取消未启用')
        try:
            relay,message,journal=await journal_for(request)
            v2_code = _extract_v2_code_arg(message.text, 'FDE 取消任务 ')
            if v2_code:
                v2_res = await run_in_threadpool(_try_v2_cancel, settings, v2_code, message.sender_open_id or '飞书群成员')
                if v2_res is not None:
                    return v2_res
            try:
                return await run_in_threadpool(journal.cancel,relay,message)
            except IntakeError as exc:
                if exc.status == 404:
                    from .feishu_intake import cancel_command
                    tid = cancel_command(message)
                    v2_res = await run_in_threadpool(_try_v2_cancel, settings, str(tid), message.sender_open_id or '飞书群成员')
                    if v2_res is not None:
                        return v2_res
                raise
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/result')
    async def result(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务结果查询未启用')
        try:
            relay,message,journal=await journal_for(request)
            v2_code = _extract_v2_code_arg(message.text, 'FDE 任务结果 ')
            if v2_code:
                v2_st = await run_in_threadpool(_try_v2_status, settings, v2_code)
                if v2_st is not None:
                    return v2_st
            try:
                return await run_in_threadpool(journal.result,relay,message)
            except IntakeError as exc:
                if exc.status == 404:
                    tid = result_command(message)
                    v2_st = await run_in_threadpool(_try_v2_status, settings, str(tid))
                    if v2_st is not None:
                        return v2_st
                raise
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None
