"""Run the real local P7 entry point against a disposable loopback GitLab HTTP fixture."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import socket
import sqlite3
import sys
from threading import Thread
import time

import httpx
import pytest
import uvicorn

from p7_knowledge.api import create_app
from p7_knowledge.gitlab import GitLabSession
from p7_knowledge.operator import load_config, main
from p7_knowledge.service import Denied, Principal


_USERS = {'owner': (1, 'owner'), 'reader': (2, 'reader'), 'reviewer': (3, 'reviewer'),
          'service': (4, 'fde-bot')}
_REPOS = {10: 'lab/manuals', 20: 'lab/support'}


@contextmanager
def gitlab_fixture():
    roles = {(1,10):50,(1,20):50,(2,10):20,(2,20):40,(3,10):40}
    calls = []
    changes = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            identity = self.headers.get('Authorization', '').removeprefix('Bearer ')
            calls.append((identity, self.path))
            user = _USERS.get(identity)
            status, result = 200, {}
            if self.path == '/api/v4/user' and user:
                result = {'id':user[0],'username':user[1],'state':'active','bot':False}
            elif user and self.path.startswith('/api/v4/projects/'):
                parts = self.path.split('/')
                project = int(parts[4])
                if len(parts) == 5 and project in _REPOS:
                    result = {'id':project,'path_with_namespace':_REPOS[project],'archived':False}
                elif len(parts) == 8 and parts[5:7] == ['members','all'] and int(parts[-1]) == user[0]:
                    level = roles.get((user[0], project))
                    status = 200 if level is not None else 404
                    result = {'id':user[0],'username':user[1],'state':'active','access_level':level}
                else:
                    status = 404
            else:
                status = 401
            response = changes.get((identity, self.path), (status, result))
            status, result = response() if callable(response) else response
            self.send_response(status)
            if status == 302:
                self.send_header('Location', '/must-not-follow')
            body = json.dumps(result).encode()
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval':0.05}, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', roles, calls, changes
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def lab(tmp_path, monkeypatch, capsys):
    with gitlab_fixture() as (origin, roles, calls, changes):
        for root in ('manuals','support'):
            (tmp_path/root).mkdir()
        (tmp_path/'manuals'/'delivery.md').write_text('发布：需产品负责人批准\n', encoding='utf-8')
        (tmp_path/'manuals'/'private.md').write_text('发布：保密材料\n', encoding='utf-8')
        (tmp_path/'support'/'support.md').write_text('发布：跨项目材料\n', encoding='utf-8')
        cfg = {'gitlab_origin':origin,'allow_internal_http':True,'database':'knowledge.sqlite',
               'projects':{'10':{'repository':'lab/manuals','reviewer_id':3,'roots':{'manuals':'manuals'}},
                           '20':{'repository':'lab/support','reviewer_id':1,'roots':{'support':'support'}}}}
        config = tmp_path/'config.json'
        config.write_text(json.dumps(cfg), encoding='utf-8')

        def invoke(token, *arguments):
            monkeypatch.setattr(sys, 'stdin', io.StringIO(token+'\n'))
            code = main(['--config',str(config),'--token-stdin',*arguments])
            output = capsys.readouterr()
            return code, json.loads(output.out) if output.out else None, output.err

        def register(project, root, name, readers):
            acl = [arg for reader in readers for arg in ('--reader',str(reader))]
            code, response, _ = invoke('owner','register','--project',str(project),'--root',root,
                                       '--path',name,'--version','fixture-v1','--publish',*acl)
            assert code == 0
            return response['document_id']

        yield invoke, register, roles, calls, changes, tmp_path, config


def test_published_qa_and_revocation_over_actual_loopback_http(lab):
    invoke, register, roles, calls, _, _, _ = lab
    doc = register(10, 'manuals', 'delivery.md', [1,2,3])
    secret = register(10, 'manuals', 'private.md', [1,3])
    register(20, 'support', 'support.md', [1,2])
    status, answer, _ = invoke('reader','ask','--project','10','发布')
    assert status == 0 and answer['classification'] == 'evidence'
    assert answer['citations'][0]['document_id'] == doc and answer['citations'][0]['line'] == 1
    assert answer['citations'][0]['excerpt'] == '发布：需产品负责人批准'
    assert '保密' not in str(answer) and '跨项目' not in str(answer) and secret not in str(answer)
    assert invoke('reader','replay',answer['id'])[1] == answer
    roles.pop((2,10))
    for command in (('replay',answer['id']), ('ask','--project','10','发布')):
        denied, response, error = invoke('reader',*command)
        assert denied == 3 and response is None and '需产品' not in error
    assert ('reader','/api/v4/projects/10/members/all/2') in calls
    assert invoke('reader','ask','--project','20','发布')[0] == 0


def test_no_cross_project_role_or_document_root(lab):
    invoke, _, _, _, _, _, _ = lab
    assert invoke('reader','register','--project','10','--root','manuals',
                  '--path','delivery.md','--version','v2','--reader','2','--publish')[0] == 3
    assert invoke('owner','register','--project','10','--root','support',
                  '--path','support.md','--version','v1','--reader','2','--publish')[0] == 2


def test_queue_uses_the_registered_reviewer_and_stays_pending(lab):
    invoke, _, roles, _, _, _, _ = lab
    _, answer, _ = invoke('reader','ask','--project','10','unresolved')
    assert invoke('reader','enqueue','--project','20',answer['id'])[0] == 3
    result, queued, _ = invoke('reader','enqueue','--project','10',answer['id'])
    assert result == 0
    status, queue, _ = invoke('reviewer','queue','--project','10')
    assert status == 0 and queue['decisions'][0]['id'] == queued['decision_id']
    assert queue['decisions'][0]['state'] == 'pending' and queue['decisions'][0]['reviewer'] == 3
    roles[(3,10)] = 10
    assert invoke('reviewer','queue','--project','10')[0] == 3


@pytest.mark.parametrize('token', ['', 'invalid', 'service'])
def test_denied_credential_never_creates_a_database(lab, token):
    invoke, _, _, calls, _, root, _ = lab
    code, response, _ = invoke(token,'ask','--project','10','发布')
    assert code == 3 and response is None and not (root/'knowledge.sqlite').exists()
    assert all(route == '/api/v4/user' for _,route in calls)


@pytest.mark.parametrize('changespec', [
    ('/api/v4/user', (302, {})),
    ('/api/v4/projects/10', (200, {'id':10,'path_with_namespace':'foreign/manuals','archived':False})),
    ('/api/v4/projects/10/members/all/2', (200, {'id':2,'username':'reader','state':'active',
                                                'access_level':40,'expires_at':'2000-01-01'})),
])
def test_untrusted_identity_responses_fail_closed(lab, changespec):
    invoke, _, _, calls, changes, _, _ = lab
    route, value = changespec
    changes['reader',route] = value
    assert invoke('reader','ask','--project','10','发布')[0] == 3
    assert ('reader','/must-not-follow') not in calls


def test_authorizer_refuses_a_self_declared_principal(lab):
    _, _, _, _, _, _, config = lab
    cfg, *_ = load_config(config)
    with GitLabSession(cfg['gitlab_origin'], token='reader', projects=_REPOS,
                       allow_internal_http=True) as session:
        with pytest.raises(Denied):
            session.access_level(Principal(2,'reader'), 10)


def test_overlapping_project_roots_rejected(lab):
    _, _, _, _, _, _, config = lab
    raw = json.loads(config.read_text())
    raw['projects']['20']['roots']['support'] = 'manuals'
    config.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='separate'):
        load_config(config)


def test_project_without_reviewer_can_answer_but_cannot_enqueue_or_decide(lab):
    invoke, _, _, _, _, _, config = lab
    raw = json.loads(config.read_text())
    raw['projects']['10']['reviewer_id'] = None
    config.write_text(json.dumps(raw))
    code, answer, _ = invoke('reviewer', 'ask', '--project', '10', '尚未登记的规则')
    assert code == 0 and answer['confirmation_required']
    assert invoke('reviewer', 'enqueue', '--project', '10', answer['id'])[0] == 3
    assert invoke('reviewer', 'decide', '--project', '10', 'a'*32,
                  '--version', '1', '--decision', 'confirm', '--text', 'fixture')[0] == 3


@contextmanager
def run_loopback(app):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1',0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None, lifespan='off'))
        worker = Thread(target=server.run, kwargs={'sockets':[listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic()+5
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            yield f'http://127.0.0.1:{port}'
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive()


def test_actual_http_entrypoint_isolates_users_and_rechecks_revocation(lab):
    _, register, roles, _, _, _, config = lab
    register(10, 'manuals', 'delivery.md', [1,2,3])
    register(10, 'manuals', 'private.md', [1,3])
    with run_loopback(create_app(config)) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        route = '/v1/commands'
        ask = {'command':'ask','project':10,'question':'发布'}
        reader = {'Authorization':'Bearer reader'}
        assert client.get('/health').status_code == 200
        assert client.post(route,json=ask).status_code == 401
        assert client.post(route,json=ask,headers={'Authorization':'Bearer service'}).status_code == 403
        assert client.post(route,json={**ask,'user_id':1},headers=reader).status_code == 400
        assert client.post(route,json=ask,headers={**reader,'Origin':'http://foreign.example'}).status_code == 400
        assert client.post(route,content=b'x'*33000,headers={**reader,'Content-Type':'application/json'}).status_code == 413
        response = client.post(route,json=ask,headers=reader)
        assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
        answer = response.json()
        assert [c['excerpt'] for c in answer['citations']] == ['发布：需产品负责人批准']
        replay = {'command':'replay','answer_id':answer['id']}
        assert client.post(route,json=replay,headers={'Authorization':'Bearer reviewer'}).status_code == 403
        assert client.post(route,json=replay,headers=reader).json() == answer
        roles.pop((2,10))
        for command in (ask,replay):
            denied = client.post(route,json=command,headers=reader)
            assert denied.status_code == 403 and '需产品' not in denied.text


def test_container_http_rejects_non_loopback_host_headers(lab):
    _, _, _, _, _, _, config = lab
    with run_loopback(create_app(config, container_loopback=True)) as origin:
        with httpx.Client(base_url=origin, trust_env=False) as client:
            assert client.get('/health').status_code == 200
            assert client.get('/health', headers={'Host': 'external.example'}).status_code == 400


@pytest.mark.parametrize('replacement', [None, 1])
def test_http_review_queue_rechecks_role_and_current_assignment(lab, replacement):
    invoke, register, roles, _, _, _, config = lab
    register(10, 'manuals', 'delivery.md', [1,2,3])
    register(10, 'manuals', 'private.md', [1,2,3])
    _, answer, _ = invoke('reader', 'ask', '--project', '10', '发布')
    assert answer['classification'] == 'conflict'
    _, pending, _ = invoke('reader', 'enqueue', '--project', '10', answer['id'])

    def queue(client, token):
        reply = client.post('/v1/commands', json={'command':'queue','project':10},
                            headers={'Authorization':'Bearer '+token})
        assert reply.status_code == 200
        return reply.json()['decisions']

    with run_loopback(create_app(config)) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        assert queue(client, 'reviewer')[0]['id'] == pending['decision_id']
        roles[(3,10)] = 20
        assert queue(client, 'reviewer') == []
        roles[(3,10)] = 40

    updated = json.loads(config.read_text())
    updated['projects']['10']['reviewer_id'] = replacement
    config.write_text(json.dumps(updated))
    with run_loopback(create_app(config)) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        assert queue(client, 'reviewer') == []
        assert queue(client, 'owner') == []
        assert queue(client, 'reader')[0]['id'] == pending['decision_id']


@pytest.mark.parametrize('decision', ['confirm', 'reject'])
def test_http_decision_rejects_reviewer_demotion_during_evidence_read(lab, decision):
    invoke, register, _, _, changes, root, config = lab
    register(10, 'manuals', 'delivery.md', [1,2,3])
    register(10, 'manuals', 'private.md', [1,2,3])
    _, answer, _ = invoke('reader', 'ask', '--project', '10', '发布')
    assert answer['classification'] == 'conflict' and len(answer['citations']) == 2
    _, pending, _ = invoke('reader', 'enqueue', '--project', '10', answer['id'])
    decision_id = pending['decision_id']
    membership_checks = []

    def change_membership():
        level = 40 if not membership_checks else 20
        membership_checks.append(level)
        return 200, {'id':3,'username':'reviewer','state':'active','access_level':level}

    changes[('reviewer','/api/v4/projects/10/members/all/3')] = change_membership
    with run_loopback(create_app(config)) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        reply = client.post('/v1/commands', headers={'Authorization':'Bearer reviewer'},
                            json={'command':'decide','project':10,'decision_id':decision_id,
                                  'version':1,'decision':decision,'text':'fixture decision'})
    with sqlite3.connect(root / 'knowledge.sqlite') as db:
        row = db.execute('SELECT state,version,decision FROM product_decisions WHERE id=?',
                         (decision_id,)).fetchone()
        audit = db.execute('SELECT action FROM audit_events WHERE object_id=?', (decision_id,)).fetchall()
    assert reply.status_code == 403
    assert membership_checks == [40, 20, 20, 20]
    assert row == ('pending', 1, None)
    assert audit == [('decision.enqueue',)]
