"""Optional authenticated internal route. Registering it never enables intake."""
import base64
from urllib.parse import quote

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .feishu_intake import IntakeError, PostgresIntake, parse_signed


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

    @app.post('/internal/feishu/messages')
    async def intake(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务收件未启用')
        try:
            relay,message,journal=await journal_for(request)
            return await run_in_threadpool(journal.accept,relay,message)
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/status')
    async def status(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务状态查询未启用')
        try:
            relay,message,journal=await journal_for(request)
            return await run_in_threadpool(journal.status,relay,message)
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/cancel')
    async def cancel(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务取消未启用')
        try:
            relay,message,journal=await journal_for(request)
            return await run_in_threadpool(journal.cancel,relay,message)
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None

    @app.post('/internal/feishu/result')
    async def result(request: Request):
        settings=app.state.settings
        if settings.get('feishu_intake_enabled') is not True:
            raise HTTPException(404,'飞书任务结果查询未启用')
        try:
            relay,message,journal=await journal_for(request)
            return await run_in_threadpool(journal.result,relay,message)
        except IntakeError as exc:raise HTTPException(exc.status,exc.code) from None
