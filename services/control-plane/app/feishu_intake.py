"""Explicit task intake from an authenticated SDK relay, no model or writes outside PG.

HMAC authenticates the relay's transport. It is not a Feishu platform signature:
the relay must populate identity from authenticated SDK events, never user text.
"""
import hashlib
import hmac
import json
import re
import time
import uuid
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from psycopg.types.json import Jsonb


class IntakeError(ValueError):
    def __init__(self,status,code):
        super().__init__(code);self.status=status;self.code=code


REPOSITORY_FIELD = re.compile(r'(?<!\S)仓库[：:][ \t]*([^\s]*)')
REPOSITORY_TOKEN = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*')


def select_project(projects, title, description, default_id):
    def matches(selector):
        key = selector.casefold()
        return {p['id'] for p in projects if p['path'].casefold() == key
                or '/' not in key and p['path'].rsplit('/', 1)[-1].casefold() == key}

    explicit = REPOSITORY_FIELD.findall(description)
    if len(explicit) > 1:
        raise IntakeError(422, 'multiple-repository-hints')
    title_matches = [ids for token in REPOSITORY_TOKEN.findall(title) if (ids := matches(token))]
    if explicit:
        selection = matches(explicit[0])
        if not selection:
            raise IntakeError(403, 'project-not-registered')
        # A full path can disambiguate a shared short name, but not a different project.
        if len(selection) != 1 or any(selection.isdisjoint(ids) for ids in title_matches):
            raise IntakeError(422, 'ambiguous-repository-hint')
    else:
        selection = set().union(*title_matches) if title_matches else {default_id}
    if len(selection) != 1:
        raise IntakeError(422, 'ambiguous-repository-hint')
    for project in projects:
        if project['id'] in selection:
            return project
    raise IntakeError(403, 'project-not-registered')


class MessageEnvelope(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True,frozen=True)
    schema_version: int = Field(ge=1,le=1)
    app_id: str = Field(pattern=r'^cli_[A-Za-z0-9_-]{3,100}$')
    event_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,120}$')
    message_id: str = Field(pattern=r'^om_[A-Za-z0-9_-]{3,120}$')
    chat_id: str = Field(pattern=r'^oc_[A-Za-z0-9_-]{3,120}$')
    sender_open_id: str = Field(pattern=r'^ou_[A-Za-z0-9_-]{3,120}$')
    bot_open_id: str = Field(pattern=r'^ou_[A-Za-z0-9_-]{3,120}$')
    sender_type: str = Field(pattern=r'^user$')
    chat_type: str = Field(pattern=r'^group$')
    message_type: str = Field(pattern=r'^text$')
    bot_mentioned: bool
    created_at_ms: int = Field(gt=0)
    root_id: str = Field(default='',pattern=r'^(om_[A-Za-z0-9_-]{3,120})?$')
    thread_id: str = Field(default='',pattern=r'^(omt_[A-Za-z0-9_-]{3,120})?$')
    text: str = Field(min_length=1,max_length=8100)


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()


def transport_signature(body,*,key,relay_id,timestamp):
    if not isinstance(key,bytes) or len(key)<32:raise IntakeError(503,'relay-key-unavailable')
    material=b'fde-feishu-v1\n'+relay_id.encode()+b'\n'+str(timestamp).encode()+b'\n'+hashlib.sha256(body).hexdigest().encode()
    return hmac.new(key,material,hashlib.sha256).hexdigest()


def parse_signed(body,headers,*,keys,now=None):
    if not isinstance(body,bytes) or not 0<len(body)<=32768:raise IntakeError(413,'envelope-size')
    relay=headers.get('x-fde-relay-id','')
    raw_time=headers.get('x-fde-relay-time','')
    signature=headers.get('x-fde-relay-signature','')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',relay) or not re.fullmatch(r'[0-9]{10}',raw_time):
        raise IntakeError(401,'invalid-relay-auth')
    key=keys.get(relay)
    if not key or not re.fullmatch(r'[0-9a-f]{64}',signature):raise IntakeError(401,'invalid-relay-auth')
    timestamp=int(raw_time);current=time.time() if now is None else now
    if not -5<=current-timestamp<=60:raise IntakeError(401,'expired-relay-auth')
    expected=transport_signature(body,key=key,relay_id=relay,timestamp=timestamp)
    if not hmac.compare_digest(signature,expected):raise IntakeError(401,'invalid-relay-auth')
    def unique_object(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('duplicate JSON key')
            result[key]=value
        return result
    try:
        data=json.loads(body,object_pairs_hook=unique_object)
        message=MessageEnvelope.model_validate(data)
    except (ValueError,ValidationError,RecursionError):raise IntakeError(422,'invalid-envelope') from None
    if not message.bot_mentioned or message.sender_open_id==message.bot_open_id:
        raise IntakeError(403,'explicit-human-mention-required')
    if not -5000<=current*1000-message.created_at_ms<=900000:
        raise IntakeError(403,'stale-message')
    return relay,message


def command(message):
    prefix='FDE 创建缺陷 '
    if not message.text.startswith(prefix):raise IntakeError(422,'explicit-task-command-required')
    content=message.text[len(prefix):].replace('\r\n','\n')
    title,separator,description=content.partition('\n')
    if not separator:
        # Copying a structured task from a client can collapse line breaks
        # with or without spaces before field labels.
        field=re.search(r'\s*(?=(?:仓库|复现|期望|描述)[：:])',content)
        if field and field.start()>0:title,description=content[:field.start()],content[field.end():]
    title=title.strip();description=description.strip()
    if description:
        description=re.sub(r'(?<!\n)\s*(?=(?:仓库|复现|期望|描述)[：:])','\n',description).strip()
    title=re.sub(r'^(?:(?:FDE\s+)?(?:创建缺陷|创建任务|提单)\s+)+','',title,flags=re.I)
    title=re.sub(r'^\[FDE-AUTO\]\s+','FDE-AUTO ',title)
    if not 1<=len(title)<=160:raise IntakeError(422,'task-title-size')
    if len(description)>8000:raise IntakeError(422,'task-description-size')
    if any(ord(c)<32 and c not in '\n\t' for c in content):raise IntakeError(422,'invalid-task-text')
    return title,description


def status_command(message):
    """Parse the explicit, read-only Feishu task status command."""
    prefix='FDE 查询任务 '
    if not message.text.startswith(prefix):
        raise IntakeError(422,'explicit-status-command-required')
    value=message.text[len(prefix):].strip()
    try:
        task_id=uuid.UUID(value)
    except (ValueError,AttributeError):
        raise IntakeError(422,'invalid-task-id') from None
    if str(task_id) != value.lower():
        raise IntakeError(422,'invalid-task-id')
    return task_id


def cancel_command(message):
    """Parse the explicit Feishu task cancellation command."""
    prefix='FDE 取消任务 '
    if not message.text.startswith(prefix):
        raise IntakeError(422,'explicit-cancel-command-required')
    value=message.text[len(prefix):].strip()
    try:
        task_id=uuid.UUID(value)
    except (ValueError,AttributeError):
        raise IntakeError(422,'invalid-task-id') from None
    if str(task_id) != value.lower():
        raise IntakeError(422,'invalid-task-id')
    return task_id


def result_command(message):
    """Parse the explicit, read-only Feishu task result command."""
    prefix='FDE 任务结果 '
    if not message.text.startswith(prefix):
        raise IntakeError(422,'explicit-result-command-required')
    value=message.text[len(prefix):].strip()
    try:
        task_id=uuid.UUID(value)
    except (ValueError,AttributeError):
        raise IntakeError(422,'invalid-task-id') from None
    if str(task_id) != value.lower():
        raise IntakeError(422,'invalid-task-id')
    return task_id


def route_key(message,*,identity_key):
    if not isinstance(identity_key,bytes) or len(identity_key)<32:raise IntakeError(503,'identity-key-unavailable')
    return hmac.new(identity_key,canonical([message.app_id,message.chat_id,message.sender_open_id]),hashlib.sha256).hexdigest()


def group_route_key(message,*,identity_key):
    if not isinstance(identity_key,bytes) or len(identity_key)<32:raise IntakeError(503,'identity-key-unavailable')
    return hmac.new(identity_key,canonical([message.app_id,message.chat_id,'*']),hashlib.sha256).hexdigest()


def parse_binding_role(reason):
    """Parse structured reporter role metadata from binding reason without breaking schema."""
    text=str(reason or '').strip()
    role='developer'
    label=''
    m_role=re.search(r'\[ROLE:(group_reporter|reporter|developer)\]',text)
    if m_role:
        role=m_role.group(1)
    m_lbl=re.search(r'\[LABEL:([^\]]{1,80})\]',text)
    if m_lbl:
        label=m_lbl.group(1).strip()
    return role,label


def ref_hash(app_id,identifier):
    return hashlib.sha256(canonical([app_id,identifier])).hexdigest()


class PostgresIntake:
    def __init__(self,pool,*,identity_key,member_provider,baseline_provider,ai_router_config=None):
        self.pool=pool;self.identity_key=identity_key
        self.member_provider=member_provider;self.baseline_provider=baseline_provider
        self.ai_router_config=ai_router_config if isinstance(ai_router_config,dict) else None

    def _audit_denial(self,relay,code,message_key=None):
        # No group text, raw user IDs, secrets, auth headers or model content.
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data) VALUES(0,'feishu-intake',1,'feishu.intake','denied',%s)",
                (Jsonb({'relay_id':relay,'reason':code,'message_key':message_key}),))

    def accept(self,relay,message):
        message_key=ref_hash(message.app_id,message.message_id)
        try:
            return self._accept(relay,message,message_key)
        except IntakeError as exc:
            self._audit_denial(relay,exc.code,message_key)
            raise

    @staticmethod
    def _resolve_project_actor(conn, binding, project_id):
        role, _ = parse_binding_role(binding.get('reason'))
        if role in ('group_reporter', 'reporter') and int(project_id) != int(binding['project_id']):
            rev = conn.execute(
                'SELECT r.config FROM project_config_heads h '
                'JOIN project_config_revisions r ON r.project_id=h.project_id AND r.version=h.version '
                'WHERE h.project_id=%s',
                (project_id,),
            ).fetchone()
            mods = (rev['config'].get('modules') or []) if rev and isinstance(rev.get('config'), dict) else []
            default_mod = next((m for m in mods if isinstance(m, dict) and m.get('is_default')), None)
            if default_mod is None and mods:
                default_mod = mods[0]
            owner = (default_mod or {}).get('owner') or {}
            oid, uname = owner.get('id'), owner.get('username')
            if isinstance(oid, int) and oid > 0 and isinstance(uname, str) and uname:
                return oid, uname
        return binding['gitlab_user_id'], binding['gitlab_username']

    @staticmethod
    def _task_scope(conn,task_id,binding):
        role, _ = parse_binding_role(binding.get('reason'))
        allow_cross_project = role in ('group_reporter', 'reporter')
        row=conn.execute("""
            SELECT t.project_id,p.id AS parent_id,p.creator_id,p.creator_name
              FROM tasks t
         LEFT JOIN intake_execution_links l ON l.task_id=t.id
              JOIN tasks p ON p.id=CASE WHEN t.source='feishu-intake' THEN t.id ELSE l.parent_id END
                           AND p.project_id=t.project_id AND p.source='feishu-intake'
              JOIN feishu_receipts r ON r.task_id=p.id AND r.binding_key=%s
             WHERE t.id=%s AND (%s OR p.creator_id=%s)
               AND t.source IN ('feishu-intake','feishu-linked-execution')
        """,(binding['binding_key'],task_id,allow_cross_project,binding['gitlab_user_id'])).fetchone()
        if not row:
            raise IntakeError(404,'task-not-found-or-not-visible')
        return row

    def _check_member(self,binding,project_id,*,actor_id=None,actor_username=None):
        uid=actor_id if actor_id is not None else binding['gitlab_user_id']
        uname=actor_username if actor_username is not None else binding['gitlab_username']
        member=self.member_provider(project_id,uid)
        if (not isinstance(member,dict) or member.get('id')!=uid
                or member.get('username')!=uname
                or member.get('state')!='active' or member.get('bot',False)
                or member.get('username') in ('fde-bot','fde-ci')
                or type(member.get('access_level')) is not int or member['access_level']<30):
            raise IntakeError(403,'gitlab-member-ineligible')

    def _resolve_binding(self,conn,relay,message):
        personal_key=route_key(message,identity_key=self.identity_key)
        binding=conn.execute('SELECT * FROM feishu_bindings WHERE binding_key=%s',(personal_key,)).fetchone()
        if binding and binding['enabled']:
            self._binding(binding,relay,message)
            return personal_key,binding
        wildcard_key=group_route_key(message,identity_key=self.identity_key)
        group_binding=conn.execute('SELECT * FROM feishu_bindings WHERE binding_key=%s',(wildcard_key,)).fetchone()
        if group_binding and group_binding['enabled']:
            self._binding(group_binding,relay,message)
            return wildcard_key,group_binding
        self._binding(binding,relay,message)
        return personal_key,binding

    def _authorized_task(self,relay,message,task_id):
        with self.pool.connection() as conn:
            _,binding=self._resolve_binding(conn,relay,message)
            scope=self._task_scope(conn,task_id,binding)
        self._check_member(binding,scope['project_id'],actor_id=scope['creator_id'],actor_username=scope['creator_name'])
        return binding,scope

    def status(self,relay,message):
        task_id=status_command(message)
        binding,scope=self._authorized_task(relay,message,task_id)
        parent_id,project_id=scope['parent_id'],scope['project_id']
        with self.pool.connection() as conn:
            current=conn.execute('SELECT * FROM feishu_bindings WHERE binding_key=%s',
                                 (binding['binding_key'],)).fetchone()
            if current!=binding or self._task_scope(conn,task_id,binding)!=scope:
                raise IntakeError(404,'task-not-found-or-not-visible')
            parent=conn.execute('SELECT id,state,version,execution_id,created_at,updated_at FROM tasks WHERE id=%s AND project_id=%s',
                                (parent_id,project_id)).fetchone()
            child=conn.execute('''
                SELECT t.id,t.state,t.version,t.execution_id,e.status AS execution_status,
                       e.result AS execution_result,wl.status AS lease_status,wl.finished_at AS lease_finished_at
                  FROM intake_execution_links l JOIN tasks t ON t.id=l.task_id
             LEFT JOIN executions e ON e.id=t.execution_id AND e.task_id=t.id
             LEFT JOIN worker_leases wl ON wl.execution_id=e.id AND wl.task_id=t.id
                 WHERE l.parent_id=%s AND t.project_id=%s AND t.source='feishu-linked-execution'
                 ORDER BY wl.issued_at DESC NULLS LAST LIMIT 1
            ''',(parent_id,project_id)).fetchone()
        if not parent:
            raise IntakeError(404,'task-not-found-or-not-visible')
        def public_row(value):
            if not value:return None
            allowed=('id','state','version','execution_id','execution_status','lease_status','created_at','updated_at','lease_finished_at')
            return {k:(str(value[k]) if k in ('id','execution_id','created_at','updated_at','lease_finished_at') and value[k] is not None else value[k]) for k in allowed if k in value}
        if not child:
            state='received' if parent['state']=='new' else 'cancelled' if parent['state']=='cancelled' else parent['state']
        elif child['state']=='cancelled' or parent['state']=='cancelled':
            state='cancelled'
        elif child['state']=='ready':
            state='queued'
        elif child['state']=='simulating':
            state='executing'
        elif child['state']=='review':
            result=child['execution_result'] or {}
            state='failed' if result.get('success') is False else 'awaiting_review'
        else:
            state=child['state']
        return {'task_id':str(task_id),'status':state,'parent':public_row(parent),'execution':public_row(child),'mode':'read-only-status'}

    def cancel(self,relay,message):
        task_id=cancel_command(message)
        binding,scope=self._authorized_task(relay,message,task_id)
        role,_=parse_binding_role(binding.get('reason'))
        if role in ('reporter','group_reporter'):
            with self.pool.connection() as conn:
                parent_row=conn.execute('SELECT policy FROM tasks WHERE id=%s',(scope['parent_id'],)).fetchone()
            origin_sender=((parent_row or {}).get('policy') or {}).get('origin',{}).get('sender_open_id')
            if origin_sender != message.sender_open_id:
                raise IntakeError(403,'reporter-cannot-cancel-others')
        event_key=ref_hash(message.app_id,message.event_id)
        with self.pool.connection() as conn:
            args=(scope['creator_id'],event_key,binding['binding_key'],binding['version'])
            if scope['project_id']==1:
                row=conn.execute('SELECT * FROM feishu_cancel_task(%s,%s::bigint,%s,%s,%s::integer)',
                                 (task_id,*args)).fetchone()
            else:
                installed=conn.execute("""
                    SELECT to_regprocedure('public.feishu_cancel_project_task(uuid,integer,bigint,text,text,integer)')
                        IS NOT NULL AS installed
                """).fetchone()
                if not installed['installed']:
                    raise IntakeError(409,'project-cancel-unavailable')
                row=conn.execute('SELECT * FROM public.feishu_cancel_project_task(%s,%s::integer,%s::bigint,%s,%s,%s::integer)',
                                 (task_id,scope['project_id'],*args)).fetchone()
        if not row:
            raise IntakeError(503,'cancel-function-unavailable')
        if row.get('error_code'):
            raise IntakeError(int(row['error_status']),row['error_code'])
        return {'task_id':str(task_id),'status':row['status'],'replayed':bool(row['replayed']),'mode':'cancel'}

    def result(self,relay,message):
        """Return a bounded result summary without exposing candidate content."""
        task_id=result_command(message)
        status_message=message.model_copy(update={'text':'FDE 查询任务 '+str(task_id)})
        current=self.status(relay,status_message)
        execution=current.get('execution') or {}
        execution_id=execution.get('execution_id')
        safe=None
        if execution_id:
            with self.pool.connection() as conn:
                row=conn.execute('SELECT result FROM executions WHERE id=%s AND task_id=%s',
                                 (execution_id,execution['id'])).fetchone()
            raw=row.get('result') if row else None
            if isinstance(raw,dict):
                payload=raw.get('payload') if isinstance(raw.get('payload'),dict) else {}
                safe={}
                for key in ('success','base_sha','patch_digest','result_digest','receipt_digest'):
                    value=raw.get(key)
                    if key=='success' and type(value) is bool:safe[key]=value
                    elif key=='base_sha' and isinstance(value,str) and re.fullmatch(r'[0-9a-f]{40}',value):safe[key]=value
                    elif key in ('patch_digest','result_digest','receipt_digest') and isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value):safe[key]=value
                for key in ('phase','independent_tests','request_id','head_sha'):
                    value=payload.get(key)
                    if isinstance(value,str) and len(value)<=200:safe[key]=value
                changed=payload.get('changed_paths')
                if isinstance(changed,list) and all(isinstance(value,str) and len(value)<=240 for value in changed[:64]):
                    safe['changed_path_count']=len(changed)
        return {**current,'mode':'read-only-result','result':safe}

    @staticmethod
    def _project(conn,title,description,default_id):
        projects=conn.execute("""
            SELECT p.id,p.path,p.gitlab_project_id,h.version
              FROM projects p JOIN project_config_heads h ON h.project_id=p.id
        """).fetchall()
        return select_project(projects,title,description,default_id)

    def _accept(self,relay,message,message_key):
        title,description=command(message)
        with self.pool.connection() as conn:
            key,binding=self._resolve_binding(conn,relay,message)
            project=self._project(conn,title,description,binding['project_id'])
            actor_id,actor_username=self._resolve_project_actor(conn,binding,project['id'])
        project_id=project['id']
        self._check_member(binding,project_id,actor_id=actor_id,actor_username=actor_username)
        baseline=self.baseline_provider(project_id)
        if not isinstance(baseline,str) or not re.fullmatch(r'[0-9a-f]{40}',baseline):
            raise IntakeError(503,'baseline-unavailable')
        semantic=message.model_dump(exclude={'event_id'})
        semantic_digest=hashlib.sha256(canonical(semantic)).hexdigest()
        event_key=ref_hash(message.app_id,message.event_id)
        # External reads above never occur while holding database locks.
        with self.pool.connection() as conn:
            control=conn.execute('SELECT * FROM feishu_lock_control()').fetchone()
            if not control or control['frozen']:raise IntakeError(423,'intake-frozen')
            current=conn.execute('SELECT * FROM feishu_lock_binding(%s)',(key,)).fetchone()
            self._binding(current,relay,message)
            if dict(current)!=dict(binding):raise IntakeError(409,'binding-changed-during-authorization')
            # All intake locks in a stable order: control -> binding -> config -> advisory.
            if project_id==1:
                conn.execute('SELECT version FROM feishu_lock_config()').fetchone()
            if self._project(conn,title,description,current['project_id'])!=project:
                raise IntakeError(409,'project-changed-during-authorization')
            if self._resolve_project_actor(conn,current,project_id)!=(actor_id,actor_username):
                raise IntakeError(409,'binding-changed-during-authorization')
            revision=conn.execute('SELECT * FROM project_config_revisions WHERE project_id=%s AND version=%s',(project_id,project['version'])).fetchone()
            if (not revision or revision['config'].get('gitlab_project_id')!=project['gitlab_project_id']
                    or revision['config'].get('repository')!=project['path']):
                raise IntakeError(409,'project-mapping-changed')
            if not revision['config']['enabled']:raise IntakeError(423,'project-disabled')
            cfg_modules=revision['config'].get('modules') or []
            matched_keys={m['key'] for m in cfg_modules if isinstance(m,dict) and m.get('key')}
            fallback_module_key=current['module_key']
            if fallback_module_key not in matched_keys:
                if fallback_module_key=='default' and cfg_modules:
                    default_mod=next((m for m in cfg_modules if m.get('is_default')),cfg_modules[0])
                    fallback_module_key=default_mod['key']
                else:
                    raise IntakeError(403,'module-mapping-invalid')
            locks=sorted(set(int.from_bytes(bytes.fromhex(v)[:8],'big',signed=True) for v in (message_key,event_key)))
            for lock in locks:conn.execute('SELECT pg_advisory_xact_lock(%s)',(lock,))
            old_event=conn.execute('SELECT * FROM feishu_event_ids WHERE event_key=%s',(event_key,)).fetchone()
            if old_event and old_event['message_key']!=message_key:raise IntakeError(409,'event-id-conflict')
            previous=conn.execute('SELECT * FROM feishu_receipts WHERE message_key=%s',(message_key,)).fetchone()
            if previous:
                if (previous['semantic_digest']!=semantic_digest or previous['binding_key']!=key
                        or previous['binding_version']!=current['version']
                        or previous['control_generation']!=control['generation']):
                    raise IntakeError(409,'stale-or-conflicting-message')
                task=conn.execute('SELECT state,project_id FROM tasks WHERE id=%s',(previous['task_id'],)).fetchone()
                if not task or task['project_id']!=project_id:
                    raise IntakeError(409,'previous-message-project-mismatch')
                if task['state'] in ('frozen','cancelled'):raise IntakeError(423,'task-no-longer-active')
                conn.execute('INSERT INTO feishu_event_ids(event_key,message_key) VALUES(%s,%s) ON CONFLICT DO NOTHING',(event_key,message_key))
                self._audit(conn,current,project_id,'replay',previous['task_id'],message_key)
                return {'task_id':str(previous['task_id']),'replayed':True,'mode':'intake-only','execution_started':False}
            task_id=uuid4()
            origin={k:getattr(message,k) for k in ('app_id','message_id','chat_id','sender_open_id','root_id','thread_id','created_at_ms')}
            reporter_role,parsed_label=parse_binding_role(current.get('reason'))
            is_reporter=reporter_role in ('reporter','group_reporter')
            reporter_label=parsed_label or (f'群内非研发提单人({message.sender_open_id[:10]}...)' if is_reporter else '')
            from .module_router import resolve_mr_assignment
            actor_info={'id':actor_id,'username':actor_username,'feishu_open_id':message.sender_open_id}
            ai_enabled=bool(self.ai_router_config and self.ai_router_config.get('enabled'))
            routing=resolve_mr_assignment(
                cfg_modules,
                title=title,
                description=description,
                actor=actor_info,
                actor_is_reporter=is_reporter,
                reporter_label=reporter_label,
                ai_model_config=self.ai_router_config if ai_enabled else None,
                ai_mode='auto' if ai_enabled else 'off',
                ai_timeout=6.0,
            )
            selected_module=routing['primary_module_key'] if routing['stage'] in ('issue_text','ai_semantic') and routing['primary_module_key'] in matched_keys else fallback_module_key
            policy={**revision['config'],'version':revision['version'],'module_key':selected_module,
                # `project_id` is the internal FDE registry key; GitLab uses
                # the external project id stored in the selected revision.
                'gitlab_project_id':revision['config']['gitlab_project_id'],
                    'mode':'feishu-intake-only','external_execution':False,
                    'feishu_binding_key':key,'feishu_binding_version':current['version'],
                    'reporter_role':reporter_role,
                    'reporter_label':reporter_label,
                    'routed_modules':routing['matched_modules'],
                    'routed_owners':routing['owners'],
                    'routed_reviewers':routing['reviewers'],
                    'routed_feishu_mentions':routing['feishu_mentions'],
                    'origin':origin}
            conn.execute("INSERT INTO tasks(id,project_id,creator_id,creator_name,title,description,state,base_sha,source,policy) VALUES(%s,%s,%s,%s,%s,%s,'new',%s,'feishu-intake',%s)",
                (task_id,project_id,actor_id,actor_username,title,description,baseline,Jsonb(policy)))
            conn.execute('INSERT INTO feishu_receipts(message_key,semantic_digest,binding_key,binding_version,control_generation,task_id,source_created_at_ms) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (message_key,semantic_digest,key,current['version'],control['generation'],task_id,message.created_at_ms))
            conn.execute('INSERT INTO feishu_event_ids(event_key,message_key) VALUES(%s,%s)',(event_key,message_key))
            conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,new_state,version,data) VALUES(%s,%s,%s,%s,%s,'feishu.create','new',1,%s)",
                (task_id,'feishu-'+message_key,semantic_digest,actor_id,actor_username,Jsonb({'source':'feishu-intake','message_key':message_key,'execution_started':False,'module_key':selected_module,'reporter_role':reporter_role})))
            self._audit(conn,{**current,'gitlab_user_id':actor_id,'gitlab_username':actor_username},project_id,'created',task_id,message_key)
            compact_modules=[
                {
                    'key':m.get('key',''),
                    'name':m.get('name',''),
                    'ownership_mode':m.get('ownership_mode','exclusive'),
                    'reasons':[str(r)[:120] for r in (m.get('reasons') or [])[:2]],
                }
                for m in (routing.get('matched_modules') or [])[:5]
            ]
            return {
                'task_id':str(task_id),
                'replayed':False,
                'mode':'intake-only',
                'execution_started':False,
                'repository':project['path'],
                'auto_repair':title.startswith('FDE-AUTO '),
                'routing_stage':routing.get('stage','default_module'),
                'module_key':selected_module,
                'reporter_role':reporter_role,
                'routed_modules':compact_modules,
                'routed_owners':routing['owners'],
                'routed_reviewers':routing['reviewers'],
                'routed_feishu_mentions':routing.get('feishu_mentions',[]),
            }

    @staticmethod
    def _binding(binding,relay,message):
        if (not binding or not binding['enabled'] or binding['relay_id']!=relay
                or binding['expected_bot_open_id']!=message.bot_open_id or int(binding['project_id'] or 0)<1):
            raise IntakeError(403,'route-not-authorized')

    @staticmethod
    def _audit(conn,binding,project_id,result,task_id,message_key):
        conn.execute("INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) VALUES(%s,%s,%s,%s,'feishu.intake','ok',%s)",
            (binding['gitlab_user_id'],binding['gitlab_username'],project_id,task_id,
             Jsonb({'result':result,'message_key':message_key,'binding_version':binding['version']})))
