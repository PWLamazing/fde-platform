"""Restricted GitLab HTTP port. Not installed into a live API or Worker."""

from urllib.parse import quote, urlsplit
import re

import httpx

from .gitlab_mr import (BranchEvidence, MRAdapter, MRConflict, MREvidence,
                        ReconciliationRequired, TaskRevoked)
from .patch_plan import TreeEntry, verify_change_plan
from .patch_validation import MAX_FILE_BYTES


class GitLabUnavailable(RuntimeError):
    pass


class RestrictedGitLab:
    def __init__(self, *, origin, token, project_id=2,
                 project_path='fde-pilot/sample-api', default_branch='main', writes_enabled=False,
                 authorize=None, transport=None, public_origin=None, write_token=None):
        parsed = urlsplit(origin)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('', '/') or origin.endswith('/')
                or type(project_id) is not int or project_id < 1
                or not isinstance(project_path, str) or not project_path or not isinstance(default_branch, str)
                or not default_branch or not token):
            raise ValueError('invalid server-side GitLab project/origin configuration')
        self.origin = origin
        web_origin = origin if public_origin is None else public_origin
        web = urlsplit(web_origin)
        if (web.scheme not in ('http', 'https') or not web.hostname or web.username
                or web.password or web.query or web.fragment or web.path or web_origin.endswith('/')):
            raise ValueError('invalid configured GitLab public origin')
        self.public_origin = web_origin
        self.project_id = project_id
        self.project_path = project_path
        self.default_branch = default_branch
        self.writes_enabled = writes_enabled
        self.authorize = authorize
        # TLS verification stays on; no proxies, redirects or automatic retries.
        self._client = httpx.Client(transport=transport, trust_env=False,
                                    follow_redirects=False, timeout=8,
                                    headers={'Authorization': 'Bearer ' + token,
                                             'Accept': 'application/json'})
        self._write_client = self._client if write_token is None else httpx.Client(
            transport=transport,trust_env=False,follow_redirects=False,timeout=8,
            headers={'Authorization':'Bearer '+write_token,'Accept':'application/json'})

    def close(self):
        if self._write_client is not self._client:
            self._write_client.close()
        self._client.close()

    def preflight_publication(self, *, expected_user_id, project_bot=False):
        """Read token metadata before reserving any uncertain remote write."""
        try:
            result=self._write_client.get(self.origin+'/api/v4/personal_access_tokens/self')
            if result.status_code!=200 or len(result.content)>16384:
                raise TaskRevoked('publication credential metadata unavailable')
            value=result.json()
            if (type(expected_user_id) is not int or value.get('user_id')!=expected_user_id
                    or value.get('active') is not True or value.get('revoked') is not False
                    or not isinstance(value.get('scopes'),list) or 'api' not in value['scopes']):
                raise TaskRevoked('dedicated publication API credential scope or identity rejected')
            if project_bot:
                identity_response = self._write_client.get(self.origin + '/api/v4/user')
                identity = identity_response.json() if identity_response.status_code == 200 else {}
                if (identity.get('id') != expected_user_id or identity.get('state') != 'active'
                        or identity.get('is_admin') is True or not re.fullmatch(
                            rf'project_{self.project_id}_bot_[A-Za-z0-9]+', identity.get('username') or '')):
                    raise TaskRevoked('publication credential must be a bot for this project')
                member, _ = self._request('GET', '/members/all/' + str(expected_user_id))
                if member.get('id') != expected_user_id or member.get('access_level') != 30:
                    raise TaskRevoked('publication bot must have Developer access only')
        except (httpx.HTTPError,ValueError):
            raise TaskRevoked('publication credential verification unavailable') from None
        return True

    def _request(self, method, suffix, *, params=None, body=None, missing=False, raw=False):
        path = f'/api/v4/projects/{self.project_id}' + suffix
        try:
            client=self._client if method=='GET' else self._write_client
            with client.stream(method, self.origin + path, params=params, json=body) as response:
                if response.status_code == 404 and missing:
                    return None, {}
                if response.status_code in (401, 403):
                    raise PermissionError('GitLab credential lacks required project permission')
                if response.status_code not in (200, 201):
                    if method == 'POST':
                        raise ReconciliationRequired('GitLab write outcome requires reconciliation')
                    raise GitLabUnavailable('GitLab response was not successful')
                limit = MAX_FILE_BYTES if raw else 1024 * 1024
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=8192):
                    if len(data) + len(chunk) > limit:
                        raise GitLabUnavailable('GitLab response exceeds size limit')
                    data.extend(chunk)
                if raw:
                    return bytes(data), dict(response.headers)
                import json
                try:
                    return json.loads(data), dict(response.headers)
                except (ValueError, UnicodeError):
                    raise GitLabUnavailable('GitLab response is invalid') from None
        except httpx.HTTPError:
            if method == 'POST':
                raise ReconciliationRequired('GitLab write response lost; reconcile before retry') from None
            raise GitLabUnavailable('GitLab request unavailable') from None

    def _request_matches(self, request):
        request.validate()
        if request.project_id != self.project_id:
            raise MRConflict('GitLab project mapping mismatch')

    def _project(self):
        project, _ = self._request('GET', '')
        if (not isinstance(project, dict) or project.get('id') != self.project_id
                or project.get('path_with_namespace') != self.project_path
                or project.get('archived') is not False or project.get('default_branch') != self.default_branch):
            raise MRConflict('GitLab project identity or default branch mismatch')

    def _protection(self):
        protection, _ = self._request('GET', '/protected_branches/'+quote(self.default_branch, safe=''))
        if (not isinstance(protection, dict) or protection.get('name') != self.default_branch
                or protection.get('allow_force_push') is not False):
            raise MRConflict('default branch protection is missing or force push is allowed')
        for field, level in (('push_access_levels', 0), ('merge_access_levels', 40)):
            entries = protection.get(field)
            if (not isinstance(entries, list) or not entries
                    or any(not isinstance(entry, dict) or entry.get('access_level') != level
                           or any(entry.get(key) is not None for key in ('user_id', 'group_id', 'deploy_key_id'))
                           for entry in entries)):
                raise MRConflict('default branch requires forbidden push and human maintainer merge')

    def _write_gate(self, request):
        self._request_matches(request)
        if self.writes_enabled is not True:
            raise PermissionError('GitLab writes are disabled')
        if self.authorize is None or self.authorize(request) is not True:
            raise TaskRevoked('trusted current-task authorization is required')
        self._project()
        self._protection()

    def _tree(self, sha):
        entries = []
        for page in range(1, 43):
            values, headers = self._request('GET', '/repository/tree', params={
                'ref': sha, 'recursive': 'true', 'per_page': 100, 'page': page})
            if not isinstance(values, list) or len(values) > 100:
                raise GitLabUnavailable('invalid GitLab tree page')
            for item in values:
                if not isinstance(item, dict):
                    raise GitLabUnavailable('invalid GitLab tree entry')
                if item.get('type') == 'tree' and item.get('mode') == '040000':
                    continue
                if not all(isinstance(item.get(key), str) for key in ('path', 'id', 'mode')):
                    raise GitLabUnavailable('invalid GitLab tree entry')
                entries.append(TreeEntry(item['path'], item['id'], item['mode']))
            if len(entries) > 4096:
                raise GitLabUnavailable('GitLab tree is too large')
            next_page = headers.get('x-next-page')
            if next_page:
                if next_page != str(page + 1):
                    raise GitLabUnavailable('invalid GitLab tree pagination')
            elif next_page is not None or len(values) < 100:
                return entries
            # Without pagination headers request one extra page on a full page.
        raise GitLabUnavailable('GitLab tree pagination limit exceeded')

    def verify_repair(self, request, *, claimed_paths=None, module_prefix='.'):
        self._request_matches(request)
        self._project()
        commit, _ = self._request('GET', '/repository/commits/' + request.head_sha)
        if (not isinstance(commit, dict) or commit.get('id') != request.head_sha
                or commit.get('parent_ids') != [request.base_sha]
                or not isinstance(commit.get('message'), str)
                or commit.get('message', '').splitlines()[-1:] != [request.marker]):
            raise MRConflict('repair commit must have pinned parent and exact action marker')
        def blob(blob_id):
            value, _ = self._request('GET', '/repository/blobs/' + blob_id + '/raw', raw=True)
            return value
        plan = verify_change_plan(base_sha=request.base_sha, head_sha=request.head_sha,
                                  base_tree=self._tree(request.base_sha),
                                  head_tree=self._tree(request.head_sha), read_blob=blob,
                                  claimed_paths=claimed_paths, module_prefix=module_prefix)
        if plan.digest != request.patch_digest:
            raise MRConflict('independently computed repair digest differs from task')
        return plan

    def find_branch(self, request):
        self._request_matches(request)
        branch, _ = self._request('GET', '/repository/branches/' + quote(request.branch, safe=''),
                                  missing=True)
        if branch is None:
            return None
        if (not isinstance(branch, dict) or branch.get('name') != request.branch
                or branch.get('protected') is not False
                or not isinstance(branch.get('commit'), dict)
                or branch['commit'].get('id') != request.head_sha):
            raise MRConflict('feature branch collision or head mismatch')
        self.verify_repair(request)
        return BranchEvidence(self.project_id, request.branch, request.base_sha,
                              request.head_sha, request.patch_digest, request.marker)

    def create_branch(self, request):
        self._write_gate(request)
        self.verify_repair(request)
        # Head must already exist remotely. Uploading or committing arbitrary
        # Worker content is deliberately outside this transport's interface.
        self._request('POST', '/repository/branches', body={'branch': request.branch,
                                                          'ref': request.head_sha})
        branch = self.find_branch(request)
        if branch is None:
            raise ReconciliationRequired('created branch is not visible yet')
        return branch

    def _mr(self, request, value):
        if (not isinstance(value, dict) or value.get('source_project_id') != self.project_id
                or value.get('target_project_id') != self.project_id
                or value.get('project_id') != self.project_id
                or value.get('description') != request.marker):
            raise MRConflict('MR project or action marker mismatch')
        iid = value.get('iid')
        expected_url = f'{self.public_origin}/{self.project_path}/-/merge_requests/{iid}'
        if value.get('web_url') != expected_url:
            raise MRConflict('MR URL does not match configured GitLab project')
        evidence = MREvidence(self.project_id, iid, expected_url,
                              value.get('source_branch'), value.get('target_branch'),
                              value.get('sha'), value.get('description'), value.get('state'))
        MRAdapter._mr(request, evidence, self.default_branch)
        return evidence

    def find_merge_requests(self, request):
        self._request_matches(request)
        values, headers = self._request('GET', '/merge_requests', params={
            'scope': 'all', 'state': 'all', 'source_branch': request.branch,
            'per_page': 100, 'page': 1})
        if not isinstance(values, list) or len(values) > 1 or headers.get('x-next-page'):
            raise MRConflict('ambiguous merge requests require reconciliation')
        return [self._mr(request, value) for value in values]

    def create_merge_request(self, request):
        self._write_gate(request)
        if self.find_branch(request) is None:
            raise MRConflict('verified feature branch is required')
        value, _ = self._request('POST', '/merge_requests', body={
            'source_branch': request.branch, 'target_branch': self.default_branch,
            'title': f'Draft: FDE repair {request.task_id}', 'description': request.marker,
            'remove_source_branch': False, 'squash': False})
        return self._mr(request, value)

    def assign_merge_request(self, iid: int, *, assignee_ids=None, reviewer_ids=None, routing_note=None):
        """Best-effort assign matched module owners/reviewers and post routing note on a Draft MR."""
        if self.writes_enabled is not True:
            return {'assigned': False}
        a_ids = [int(x) for x in (assignee_ids or []) if isinstance(x, int) and x > 0]
        r_ids = [int(x) for x in (reviewer_ids or []) if isinstance(x, int) and x > 0]
        updated = False
        if a_ids or r_ids:
            body = {}
            if a_ids:
                body['assignee_ids'] = a_ids
            if r_ids:
                body['reviewer_ids'] = r_ids
            try:
                self._request('PUT', f'/merge_requests/{int(iid)}', body=body)
                updated = True
            except Exception:
                # GitLab CE free tier may restrict multiple assignees/reviewers; fall back to primary
                fallback = {}
                if a_ids:
                    fallback['assignee_id'] = a_ids[0]
                if r_ids:
                    fallback['reviewer_ids'] = [r_ids[0]]
                try:
                    self._request('PUT', f'/merge_requests/{int(iid)}', body=fallback)
                    updated = True
                except Exception:
                    pass
        note_posted = False
        if routing_note:
            try:
                self._request('POST', f'/merge_requests/{int(iid)}/notes', body={'body': str(routing_note)})
                note_posted = True
            except Exception:
                pass
        return {'assigned': updated, 'assignee_ids': a_ids, 'reviewer_ids': r_ids, 'note_posted': note_posted}
