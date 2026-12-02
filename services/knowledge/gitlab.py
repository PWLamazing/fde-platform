"""Read-only GitLab identity and per-project authorization for P7."""
from datetime import date, datetime, timezone
import ipaddress
import json
import re
from urllib.parse import urlsplit

import httpx

from .service import Denied, Principal


_AUTOMATION = frozenset(('fde-bot', 'fde-ci'))
_REPOSITORY = r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+'
_USERNAME = r'[A-Za-z0-9_.-]{1,100}'


def project_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError('invalid GitLab project ID')
    return value


def _origin(value, allow_internal_http):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError('invalid GitLab origin')
    url = urlsplit(value)
    if (url.scheme not in ('https', 'http') or not url.hostname
            or url.username is not None or url.password is not None
            or value != f'{url.scheme}://{url.netloc}' or url.port == 0):
        raise ValueError('invalid GitLab origin')
    if url.scheme == 'http':
        local = url.hostname in ('localhost', 'host.docker.internal')
        try:
            local = local or ipaddress.ip_address(url.hostname).is_loopback
        except ValueError:
            pass
        if allow_internal_http is not True or not local:
            raise ValueError('plain HTTP requires an explicitly enabled loopback or Docker host origin')
    return value


class GitLabSession:
    """A caller-owned credential, never stored in the index or shared across commands."""

    def __init__(self, origin, *, token, projects, allow_internal_http=False,
                 denied_usernames=(), transport=None):
        self.origin = _origin(origin, allow_internal_http)
        if not isinstance(token, str) or not re.fullmatch(r'[!-~]{1,4096}', token):
            raise Denied('a GitLab access credential is required')
        self.projects = {project_id(key): value for key, value in projects.items()}
        if not self.projects or any(not isinstance(value, str) or not re.fullmatch(_REPOSITORY, value)
                                    for value in self.projects.values()):
            raise ValueError('explicit GitLab project paths required')
        if not isinstance(denied_usernames, (tuple, list)) or any(
            not isinstance(name, str) or not re.fullmatch(_USERNAME, name) for name in denied_usernames
        ):
            raise ValueError('invalid automation account list')
        self.denied = _AUTOMATION | {name.casefold() for name in denied_usernames}
        self.client = httpx.Client(timeout=5, follow_redirects=False, trust_env=False, transport=transport,
                                   headers={'Authorization': 'Bearer '+token, 'Accept': 'application/json'})
        self.principal = None

    def __enter__(self):
        try:
            user = self._get('/api/v4/user')
            username = user.get('username')
            if (type(user.get('id')) is not int or not 0 < user['id'] < 2**63
                    or not isinstance(username, str) or not re.fullmatch(_USERNAME, username)
                    or user.get('state') != 'active' or user.get('bot') is not False
                    or username.casefold() in self.denied
                    or user.get('user_type') in ('service_account','project_bot','group_bot')):
                raise Denied('an active human GitLab account is required')
            self.principal = Principal(user['id'], username)
            return self
        except Exception:
            self.client.close()
            raise

    def __exit__(self, *_):
        self.principal = None
        self.client.close()

    def _get(self, route):
        try:
            with self.client.stream('GET', self.origin+route) as response:
                if response.status_code != 200:
                    raise Denied('current GitLab identity or project access is unavailable')
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=8192):
                    if len(body)+len(chunk) > 128*1024:
                        raise Denied('GitLab identity response exceeds its bound')
                    body.extend(chunk)
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError('expected GitLab object')
            return value
        except (httpx.HTTPError, ValueError):
            raise Denied('current GitLab authorization is unavailable') from None

    def access_level(self, principal, project):
        if principal is not self.principal or self.principal is None:
            raise Denied('GitLab-authenticated identity required')
        path = self.projects.get(project_id(project))
        if path is None:
            raise Denied('project is not registered for knowledge access')
        prefix = f'/api/v4/projects/{project}'
        repository = self._get(prefix)
        if (type(repository.get('id')) is not int or repository['id'] != project
                or repository.get('path_with_namespace') != path or repository.get('archived') is not False):
            raise Denied('GitLab project identity differs from registration')
        member = self._get(prefix+f'/members/all/{principal.user_id}')
        level = member.get('access_level')
        if (type(member.get('id')) is not int or member['id'] != principal.user_id
                or member.get('username') != principal.username or member.get('state') != 'active'
                or member.get('membership_state', 'active') != 'active' or member.get('bot', False) is not False
                or type(level) is not int or not 0 <= level <= 50):
            raise Denied('current GitLab membership is not valid')
        expiry = member.get('expires_at')
        if expiry is not None:
            try:
                if date.fromisoformat(expiry) > datetime.now(timezone.utc).date():
                    return level
            except (TypeError, ValueError):
                pass
            raise Denied('GitLab membership has expired')
        return level
