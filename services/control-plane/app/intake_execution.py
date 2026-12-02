"""Operator-granted execution of one real intake, without rewriting its snapshot."""
import json
import re
from uuid import uuid4

from psycopg.types.json import Jsonb

from .execution_guard import ResourcePolicy, canonical_digest
from .gitlab_mr import TaskRevoked

SOURCE = 'feishu-linked-execution'


def check_link(conn, task):
    if task['source'] != SOURCE:
        return
    link = conn.execute('SELECT * FROM intake_execution_links WHERE task_id=%s', (task['id'],)).fetchone()
    if not link:
        raise TaskRevoked('linked execution has no grant')
    parent = conn.execute('SELECT * FROM tasks WHERE id=%s FOR SHARE', (link['parent_id'],)).fetchone()
    binding = conn.execute('SELECT * FROM feishu_lock_binding(%s)', (link['binding_key'],)).fetchone()
    control = conn.execute('SELECT * FROM control_settings WHERE id=1').fetchone()
    head = conn.execute('SELECT version FROM project_config_heads WHERE project_id=%s',(task['project_id'],)).fetchone()
    if (not parent or parent['source'] != 'feishu-intake' or parent['state'] != 'new'
            or parent['execution_id'] is not None or parent['version'] != link['parent_version']
            or not binding or not binding['enabled'] or binding['version'] != link['binding_version']
            or binding['gitlab_user_id'] != parent['creator_id']
            or binding['gitlab_username'] != parent['creator_name']
            or binding['module_key'] != task['policy'].get('module_key')
            or not control or control['frozen'] or control['generation'] != link['control_generation']
            or not head or head['version'] != link['config_version']
            or task['policy'].get('version') != link['config_version']
            or task['policy'].get('parent_intake_id') != str(parent['id'])
            or task['policy'].get('execution_grant_digest') != canonical_digest(link['grant_data'])
            or any(task[k] != parent[k] for k in ('creator_id','creator_name','title','description','base_sha'))
            or canonical_digest(parent['policy']) != link['grant_data'].get('parent_policy_digest')):
        raise TaskRevoked('intake identity, parent or execution grant changed')


class IntakeExecution:
    def __init__(self, pool, *, member_provider, baseline_provider):
        self.pool, self.member_provider, self.baseline_provider = pool, member_provider, baseline_provider

    def create(self, parent_id, *, resource, authorization_ref, generation_mode='supplied'):
        if not isinstance(resource, ResourcePolicy) or not authorization_ref.strip():
            raise TaskRevoked('explicit operator resource grant required')
        if generation_mode not in ('supplied', 'resident'):
            raise TaskRevoked('unknown generation mode')
        with self.pool.connection() as conn:
            parent = conn.execute('SELECT * FROM tasks WHERE id=%s', (parent_id,)).fetchone()
            if not parent or parent['source'] != 'feishu-intake':
                raise TaskRevoked('real intake parent required')
            key = parent['policy'].get('feishu_binding_key')
            before = conn.execute('SELECT * FROM feishu_bindings WHERE binding_key=%s', (key,)).fetchone()
        if not before:
            raise TaskRevoked('identity mapping missing')
        # No network calls while holding database locks.
        for uid, name, level in ((parent['creator_id'],parent['creator_name'],30),
                                 (resource.owner_id,None,30),(resource.reviewer_id,None,40)):
            member = self.member_provider(uid)
            if (not isinstance(member,dict) or member.get('id') != uid
                    or (name is not None and member.get('username') != name)
                    or member.get('state') != 'active' or member.get('bot',False)
                    or member.get('username') in ('fde-bot','fde-ci')
                    or type(member.get('access_level')) is not int or member['access_level'] < level):
                raise TaskRevoked('current human project membership required')
        project_id = int(parent['project_id'])
        try:
            baseline = self.baseline_provider(project_id)
        except TypeError:
            baseline = self.baseline_provider()
        if not isinstance(baseline,str) or not re.fullmatch('[0-9a-f]{40}',baseline) or baseline != parent['base_sha']:
            raise TaskRevoked('intake baseline is no longer main')
        with self.pool.connection() as conn:
            control = conn.execute('SELECT * FROM control_settings WHERE id=1 FOR UPDATE').fetchone()
            current = conn.execute('SELECT * FROM feishu_lock_binding(%s)',(key,)).fetchone()
            head = conn.execute('SELECT version FROM project_config_heads WHERE project_id=%s FOR SHARE',(project_id,)).fetchone()
            if not head: raise TaskRevoked('project configuration is not registered')
            revision = conn.execute('SELECT config FROM project_config_revisions WHERE project_id=%s AND version=%s',(project_id,head['version'])).fetchone()['config']
            locked = conn.execute('SELECT * FROM tasks WHERE id=%s FOR SHARE',(parent_id,)).fetchone()
            receipt = conn.execute('SELECT * FROM feishu_receipts WHERE task_id=%s',(parent_id,)).fetchone()
            module = next((m for m in revision['modules'] if m['key']==before['module_key']),None)
            if (not control or control['frozen'] or current != before or not current['enabled']
                    or current['gitlab_user_id'] != parent['creator_id']
                    or current['gitlab_username'] != parent['creator_name'] or locked != parent
                    or locked['state'] != 'new' or locked['execution_id'] is not None
                    or not receipt or receipt['binding_key'] != key
                    or receipt['binding_version'] != current['version']
                    or receipt['control_generation'] != control['generation']
                    or parent['policy'].get('feishu_binding_version') != current['version']
                    or parent['policy'].get('version') != head['version']
                    or not revision['enabled'] or not module
                    or resource.revision != head['version']
                    or (module.get('owner') or {}).get('id') != resource.owner_id
                    or (module.get('reviewer') or {}).get('id') != resource.reviewer_id):
                raise TaskRevoked('stale intake, mapping or project authorization')
            grant = dict(resource=resource.model_dump(mode='json'),authorization_ref=authorization_ref,
                         provenance=('resident-model-generated-candidate' if generation_mode == 'resident'
                                     else 'operator-supplied-candidate; not resident autonomous generation'),
                         parent_policy_digest=canonical_digest(parent['policy']))
            old = conn.execute('SELECT * FROM intake_execution_links WHERE parent_id=%s',(parent_id,)).fetchone()
            if old:
                if old['grant_data'] != grant:
                    raise TaskRevoked('parent already has a different execution grant')
                task=conn.execute('SELECT * FROM tasks WHERE id=%s',(old['task_id'],)).fetchone()
                check_link(conn,task)
                return {'task_id':str(task['id']),'parent_id':str(parent_id),'replayed':True}
            child=uuid4()
            policy={**revision,'version':head['version'],'module_key':current['module_key'],
                    'mode':('resident-model-repair' if generation_mode == 'resident' else 'controlled-supplied-patch'),'external_execution':True,
                    'parent_intake_id':str(parent_id),'execution_grant_digest':canonical_digest(grant)}
            from .execution_guard import check_resource_context
            check_resource_context(resource,policy,resource.worker_id)
            conn.execute("INSERT INTO tasks(id,project_id,creator_id,creator_name,title,description,state,base_sha,source,policy) VALUES(%s,%s,%s,%s,%s,%s,'ready',%s,%s,%s)",
                (child,project_id,parent['creator_id'],parent['creator_name'],parent['title'],parent['description'],baseline,SOURCE,Jsonb(policy)))
            conn.execute('INSERT INTO intake_execution_links(parent_id,task_id,parent_version,binding_key,binding_version,control_generation,config_version,grant_data) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
                (parent_id,child,parent['version'],key,current['version'],control['generation'],head['version'],Jsonb(grant)))
            data={'parent_intake_id':str(parent_id),'grant_digest':canonical_digest(grant),'authorization_kind':'operator-grant'}
            conn.execute("INSERT INTO task_events(task_id,event_key,payload_hash,actor_id,actor_name,action,new_state,version,data) VALUES(%s,'intake-execution-link',%s,0,'installation-operator','intake.execution.authorize','ready',1,%s)",
                (child,canonical_digest(data),Jsonb(data)))
            conn.execute("INSERT INTO audit_logs(actor_id,actor_name,project_id,task_id,action,result,data) VALUES(0,'installation-operator',%s,%s,'intake.execution.authorize','ok',%s)",(project_id,child,Jsonb(data)))
            return {'task_id':str(child),'parent_id':str(parent_id),'replayed':False}
