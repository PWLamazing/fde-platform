"""Operator entry point for registering a disabled project in the existing P3 schema."""

import argparse
from datetime import date, datetime, timezone
from getpass import getpass
import json
from pathlib import Path, PurePosixPath
import re
import sys
from urllib.parse import quote, urlsplit

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .container_transport import read_config, validate_project_remote
from .execution_guard import ResourcePolicy
from .project_catalog import spec
from .project_credential_mounts import compose_override


class RegistrationError(ValueError):
    pass


class Registration(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    gitlab_project_id: int = Field(gt=0, lt=2**63)
    repository: str
    default_branch: str
    work_dir: str
    command: tuple[str, ...] = Field(min_length=1, max_length=32)
    allowed_paths: tuple[str, ...] = Field(min_length=1, max_length=20)
    model_paths: tuple[str, ...] = Field(min_length=1, max_length=20)
    worker_id: str
    image_digest: str
    timeout_seconds: int
    owner_id: int = Field(gt=0, lt=2**63)
    reviewer_id: int = Field(gt=0, lt=2**63)
    label: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=240)

    def policies(self):
        raw = self.model_dump()
        project = spec(raw)
        resource = ResourcePolicy(project_id=self.gitlab_project_id, repository=self.repository,
            default_branch=self.default_branch, work_dir=self.work_dir, worker_id=self.worker_id,
            owner_id=self.owner_id, reviewer_id=self.reviewer_id, allowed_paths=project['allowed_paths'],
            command=project['command'], timeout_seconds=self.timeout_seconds, image_digest=self.image_digest, revision=1)
        for text in (self.label, self.reason):
            if not text.strip() or text.strip() != text or any(ord(c) < 32 for c in text):
                raise RegistrationError('label and reason must be nonempty single lines')
        return project, resource


def human(record, user_id):
    username = record.get('username')
    if (type(record.get('id')) is not int or record['id'] != user_id or not 0 < user_id < 2**63
            or not isinstance(username, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', username)
            or username.casefold() in ('fde-bot', 'fde-ci') or record.get('state') != 'active'
            or record.get('bot', False) is not False
            or record.get('user_type') in ('service_account', 'project_bot', 'group_bot')):
        raise RegistrationError('current human GitLab identity required')
    return username


def verify_gitlab(config, get):
    user = get('/api/v4/user')
    if user.get('bot') is not False:
        raise RegistrationError('GitLab user endpoint must confirm a human account')
    actor_id = user.get('id')
    actor_name = human(user, actor_id)
    prefix = f'/api/v4/projects/{config.gitlab_project_id}'
    project = get(prefix)
    if (project.get('id') != config.gitlab_project_id or project.get('path_with_namespace') != config.repository
            or project.get('default_branch') != config.default_branch or project.get('archived') is not False):
        raise RegistrationError('GitLab repository or default branch differs')
    branch = get(prefix + '/repository/branches/' + quote(config.default_branch, safe=''))
    sha = (branch.get('commit') or {}).get('id')
    if branch.get('name') != config.default_branch or branch.get('protected') is not True or not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{40}', sha):
        raise RegistrationError('protected default branch and exact commit required')
    members = {}
    for uid, minimum in ((actor_id, 40), (config.owner_id, 30), (config.reviewer_id, 40)):
        if uid not in members:
            members[uid] = get(prefix + f'/members/all/{uid}')
        member = members[uid]
        username = human(member, uid)
        level = member.get('access_level')
        expiry = member.get('expires_at')
        if (type(level) is not int or not minimum <= level <= 50 or member.get('membership_state', 'active') != 'active'
                or expiry is not None and (not isinstance(expiry, str) or date.fromisoformat(expiry) <= datetime.now(timezone.utc).date())
                or uid == actor_id and username != actor_name):
            raise RegistrationError('current project membership does not authorize registration')
    # Names and roles come from GitLab. Persist only stable identity fields.
    return actor_id, actor_name, sha, {uid: {'id': uid, 'username': value['username']}
                                     for uid, value in members.items()}


def register(conn, config, get, *, apply=False, expected_database):
    project, resource = config.policies()
    actor_id, actor_name, sha, members = verify_gitlab(config, get)
    policy = dict(project, enabled=False, mode='registered-execution-disabled', external_execution=False,
                  model='gpt-6.1-sol', model_reasoning_effort='xhigh',
                  modules=[{'key':'default','name':config.label,'path_prefix':'.',
                            'owner':members[config.owner_id],'reviewer':members[config.reviewer_id]}])
    policy = json.loads(json.dumps(policy))
    with conn.transaction():
        if not apply:
            conn.execute('SET TRANSACTION READ ONLY')
        observed = conn.execute('SELECT current_database() AS name').fetchone()['name']
        if observed != expected_database:
            raise RegistrationError('database identity differs from requested target')
        if apply:
            conn.execute("SET LOCAL lock_timeout='5s'")
            control = conn.execute('SELECT frozen FROM control_settings WHERE id=1 FOR SHARE').fetchone()
            if not control or control['frozen']:
                raise RegistrationError('project registration is frozen')
            conn.execute('LOCK TABLE projects IN SHARE ROW EXCLUSIVE MODE')
        rows = conn.execute("""
            SELECT p.id,p.gitlab_project_id,p.path,p.label,h.version,r.config
            FROM projects p LEFT JOIN project_config_heads h ON h.project_id=p.id
            LEFT JOIN project_config_revisions r ON r.project_id=h.project_id AND r.version=h.version
        """).fetchall()
        existing = [row for row in rows if row['gitlab_project_id'] == config.gitlab_project_id
                    or row['path'].casefold() == config.repository.casefold()]
        if existing:
            if (len(existing) != 1 or existing[0]['gitlab_project_id'] != config.gitlab_project_id
                    or existing[0]['path'] != config.repository or existing[0]['label'] != config.label
                    or existing[0]['version'] != 1 or existing[0]['config'] != policy):
                raise RegistrationError('project already exists with different settings')
            project_id, status = existing[0]['id'], 'already-registered'
        else:
            directory = PurePosixPath(config.work_dir)
            for row in rows:
                saved = row['config'] or {}
                registered = saved.get('project', saved)
                if not isinstance(registered, dict):
                    raise RegistrationError('existing project settings are invalid')
                work_dir = registered.get('work_dir')
                if work_dir:
                    other = PurePosixPath(work_dir)
                    if directory == other or directory in other.parents or other in directory.parents:
                        raise RegistrationError('project work directory overlaps an existing project')
            project_id = max((row['id'] for row in rows), default=0) + 1
            status = 'ready-to-register'
            if apply:
                conn.execute('INSERT INTO projects(id,gitlab_project_id,path,label) VALUES(%s,%s,%s,%s)',
                             (project_id, config.gitlab_project_id, config.repository, config.label))
                conn.execute("""
                    INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason)
                    VALUES(%s,1,%s,%s,%s,%s)
                """, (project_id, Jsonb(policy), actor_id, actor_name, config.reason))
                conn.execute('INSERT INTO project_config_heads(project_id,version) VALUES(%s,1)', (project_id,))
                conn.execute("""
                    INSERT INTO audit_logs(actor_id,actor_name,project_id,action,result,data)
                    VALUES(%s,%s,%s,'project.register','ok',%s)
                """, (actor_id, actor_name, project_id, Jsonb({'version':1,'gitlab_project_id':config.gitlab_project_id,
                      'default_branch_sha':sha,'reason':config.reason,'execution_enabled':False})))
                status = 'registered-disabled'
    return {'status':status,'project_id':project_id,'gitlab_project_id':config.gitlab_project_id,
            'repository':config.repository,'default_branch':config.default_branch,'observed_branch_sha':sha,
            'config_version':1,'execution_enabled':False,'database_changed':status=='registered-disabled',
            'resource_draft':{str(project_id):resource.model_dump(mode='json')}}


def gitlab_get(client, origin, path):
    try:
        with client.stream('GET', origin + path) as response:
            if response.status_code != 200:
                raise RegistrationError('current GitLab authorization unavailable')
            raw = bytearray()
            for block in response.iter_bytes(chunk_size=8192):
                if len(raw) + len(block) > 128 * 1024:
                    raise RegistrationError('GitLab response exceeds its bound')
                raw.extend(block)
        result = json.loads(raw)
        if isinstance(result, dict):
            return result
    except (httpx.HTTPError, json.JSONDecodeError):
        pass
    raise RegistrationError('current GitLab response unavailable')


def prepare_wiring(config, path, secret_dir):
    wiring = read_config(path)
    if set(wiring) != {'git_remote', 'ssh_files'} or not isinstance(wiring['ssh_files'], dict):
        raise RegistrationError('explicit SSH repository and files required')
    remote = wiring['git_remote']
    validate_project_remote(remote, config.repository)
    if set(wiring['ssh_files']) != {'worker', 'supervisor', 'broker'}:
        raise RegistrationError('distinct worker, supervisor and Draft publication SSH files required')
    key = str(config.gitlab_project_id)
    mounts = compose_override({key: wiring['ssh_files']}, secret_dir)
    targets = {role: '/run/secrets/' + service['secrets'][0]['target']
               for role, service in mounts['services'].items()}
    git = {'remote': remote, 'branch': config.default_branch, 'known_hosts': '/run/secrets/git_known_hosts'}
    return {
        'worker': {'git_sources': {key: {**git, 'identity': targets['worker']}}},
        'supervisor': {'git_sources': {key: {**git, 'identity': targets['supervisor']}}},
        'broker': {'projects': {key: {'repository': config.repository, 'default_branch': config.default_branch,
            'git_remote': remote, 'known_hosts': git['known_hosts'], 'identity': targets['broker']}}},
        'compose_override': mounts,
    }


def wiring_draft(result, wiring):
    registered = result['status'] in ('registered-disabled', 'already-registered')
    activation = None
    enabled_version = None
    if registered:
        # The maintainer's enablement is a new configuration revision.
        enabled_version = result['config_version'] + 1
        resources = {key: {**resource, 'revision': enabled_version}
                     for key, resource in result['resource_draft'].items()}
        activation = {'resident': {'resources': resources}}
    return {**wiring, 'status': 'registered-disabled' if registered else 'registration-required',
            'gateway_activation_draft': activation, 'required_enabled_config_version': enabled_version,
            'required_before_enablement': ['project publication API token and bot ID',
                                           'runtime preflight and project enablement']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    parser.add_argument('--gitlab-origin', required=True)
    parser.add_argument('--expect-database', required=True)
    parser.add_argument('--allow-loopback-http', action='store_true')
    parser.add_argument('--token-stdin', action='store_true')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--wiring', type=Path, help='Draft wiring for a project that will run the full flow')
    parser.add_argument('--secret-dir', type=Path, help='Protected directory holding the project SSH files')
    args = parser.parse_args()
    if (args.wiring is None) != (args.secret_dir is None):
        parser.error('--wiring and --secret-dir must be used together')
    try:
        origin = urlsplit(args.gitlab_origin)
        if (args.gitlab_origin != f'{origin.scheme}://{origin.netloc}' or not origin.hostname
                or origin.username is not None or origin.password is not None or origin.port == 0
                or (origin.scheme != 'https' and not (args.allow_loopback_http and origin.scheme == 'http'
                    and origin.hostname in ('127.0.0.1', 'localhost', '::1')))):
            raise RegistrationError('GitLab origin must be HTTPS or explicitly allowed loopback HTTP')
        with args.config.open('rb') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise RegistrationError('registration config exceeds its bound')
        config = Registration.model_validate_json(raw)
        config.policies()
        wiring = prepare_wiring(config, args.wiring, args.secret_dir) if args.wiring else None
        token = sys.stdin.readline(4098).strip() if args.token_stdin else getpass('GitLab read credential: ')
        if not re.fullmatch(r'[!-~]{1,4096}', token):
            raise RegistrationError('valid GitLab read credential required')
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False, headers={
                'Authorization':'Bearer ' + token,'Accept':'application/json'}) as client, \
                psycopg.connect(row_factory=dict_row, connect_timeout=5) as conn:
            result = register(conn, config, lambda path: gitlab_get(client,args.gitlab_origin,path),
                              apply=args.apply, expected_database=args.expect_database)
        if wiring is not None:
            result['wiring_draft'] = wiring_draft(result, wiring)
    except (OSError, ValueError, psycopg.Error):
        # Validation and database exceptions can contain user-supplied values.
        print('Project registration denied. Check project identity, permissions and database target.', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
