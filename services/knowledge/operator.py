"""Local P7 commands using the caller's own GitLab read-only credential."""
import argparse
from getpass import getpass
import json
from pathlib import Path
import re
import sqlite3
import sys

from .gitlab import GitLabSession, project_id
from .service import Denied, KnowledgeStore


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate configuration key')
        result[key] = value
    return result


def load_config(path, *, allow_empty=False):
    path = Path(path).resolve(strict=True)
    with path.open('rb') as stream:
        raw = stream.read(65537)
    if not 0 < len(raw) <= 65536:
        raise ValueError('bounded knowledge configuration required')
    cfg = json.loads(raw, object_pairs_hook=_unique)
    required = {'gitlab_origin', 'database', 'projects'}
    if (not isinstance(cfg, dict) or not required <= cfg.keys()
            or cfg.keys()-required-{'allow_internal_http','denied_usernames'}):
        raise ValueError('invalid knowledge configuration keys')
    if type(cfg.get('allow_internal_http', False)) is not bool:
        raise ValueError('explicit HTTP flag must be Boolean')
    if not isinstance(cfg['database'], str) or not cfg['database']:
        raise ValueError('separate knowledge database path required')
    database = (path.parent/cfg['database']).resolve()
    if database == path or not database.parent.is_dir() or (database.exists() and not database.is_file()):
        raise ValueError('invalid knowledge database location')
    if not isinstance(cfg['projects'], dict) or (not cfg['projects'] and not allow_empty):
        raise ValueError('explicit knowledge projects required')
    projects, roots = {}, {}
    for key, project in cfg['projects'].items():
        if not re.fullmatch('[1-9][0-9]{0,18}', key) or not isinstance(project, dict):
            raise ValueError('invalid knowledge project registration')
        pid = project_id(int(key))
        if set(project) != {'repository','reviewer_id','roots'}:
            raise ValueError('explicit repository, reviewer, and document roots required')
        if project['reviewer_id'] is not None:
            project_id(project['reviewer_id'])
        if not isinstance(project['roots'], dict) or not project['roots']:
            raise ValueError('dedicated document root required')
        for name, source in project['roots'].items():
            if (not re.fullmatch('[a-zA-Z0-9_-]{1,80}', name) or name in roots
                    or not isinstance(source, str) or not source):
                raise ValueError('document root name is invalid or duplicated')
            folder = (path.parent/source).resolve(strict=True)
            if (not folder.is_dir() or database.is_relative_to(folder)
                    or any(folder.is_relative_to(other) or other.is_relative_to(folder) for other in roots.values())):
                raise ValueError('document roots must be separate from one another and the database')
            roots[name] = folder
        projects[pid] = project
    return cfg, database, projects, roots


def _object_id(value):
    if not re.fullmatch('[a-f0-9]{32}', value):
        raise argparse.ArgumentTypeError('expected a knowledge record ID')
    return value


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--config', required=True, type=Path)
    cli.add_argument('--token-stdin', action='store_true', help='read a single credential line from standard input')
    commands = cli.add_subparsers(dest='command', required=True)
    for name in ('ask', 'queue', 'enqueue', 'register', 'decide'):
        command = commands.add_parser(name)
        command.add_argument('--project', type=int, required=True)
        if name == 'ask':
            command.add_argument('question')
        if name == 'enqueue':
            command.add_argument('answer_id', type=_object_id)
        if name == 'register':
            command.add_argument('--root', required=True)
            command.add_argument('--path', required=True)
            command.add_argument('--version', required=True)
            command.add_argument('--reader', type=int, action='append', required=True)
            command.add_argument('--publish', action='store_true')
        if name == 'decide':
            command.add_argument('decision_id', type=_object_id)
            command.add_argument('--version', required=True, type=int)
            command.add_argument('--decision', required=True, choices=('confirm','reject'))
            command.add_argument('--text', required=True)
    commands.add_parser('replay').add_argument('answer_id', type=_object_id)
    commands.add_parser('withdraw').add_argument('document_id', type=_object_id)
    acl = commands.add_parser('set-acl')
    acl.add_argument('document_id', type=_object_id)
    acl.add_argument('--reader', type=int, action='append', default=[])
    return cli


def dispatch(store, who, projects, args):
    name = args.command
    if hasattr(args, 'project') and args.project not in projects:
        raise Denied('project is not registered for knowledge access')
    if name == 'ask':
        return store.answer(who, project=args.project, question=args.question)
    if name == 'replay':
        return store.replay(who, args.answer_id)
    if name == 'queue':
        assigned = who.user_id == projects[args.project]['reviewer_id']
        return {'decisions': store.queue(who, args.project, allow_assigned_review=assigned)}
    if name == 'enqueue':
        reviewer = projects[args.project]['reviewer_id']
        if reviewer is None:
            raise Denied('product confirmation is not enabled for this project')
        return {'decision_id': store.enqueue(who, project=args.project, answer_id=args.answer_id, reviewer=reviewer)}
    if name == 'decide':
        if who.user_id != projects[args.project]['reviewer_id']:
            raise Denied('current project reviewer required')
        return {'state': store.decide(who, project=args.project, decision_id=args.decision_id,
                                      expected_version=args.version, text=args.text,
                                      confirmed=args.decision == 'confirm')}
    if name == 'register':
        return {'document_id': store.register(who, project=args.project, root=args.root, path=args.path,
                                              version=args.version, acl=args.reader, published=args.publish)}
    if name == 'withdraw':
        store.withdraw(who, args.document_id)
        return {'state':'withdrawn'}
    store.set_acl(who, args.document_id, args.reader)
    return {'state':'acl-updated'}


def run_authenticated(cfg, database, projects, roots, token, args):
    with GitLabSession(cfg['gitlab_origin'], token=token,
                       projects={pid: item['repository'] for pid,item in projects.items()},
                       allow_internal_http=cfg.get('allow_internal_http', False),
                       denied_usernames=cfg.get('denied_usernames', ())) as session:
        store = KnowledgeStore(database, roots=roots, authorization=session.access_level,
                               project_roots={pid:item['roots'] for pid,item in projects.items()})
        return dispatch(store, session.principal, projects, args)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        cfg, database, projects, roots = load_config(args.config)
        if args.token_stdin:
            token = sys.stdin.readline(4098).rstrip('\r\n')
        elif sys.stdin.isatty():
            token = getpass('GitLab access token: ')
        else:
            raise Denied('use the hidden credential prompt or --token-stdin')
        result = run_authenticated(cfg, database, projects, roots, token, args)
        print(json.dumps(result))
        return 0
    except Denied:
        print('P7 access denied. Verify the current GitLab account and project access.', file=sys.stderr)
        return 3
    except (OSError, ValueError, sqlite3.Error):
        print('P7 command rejected. Verify the configuration, record version, and document state.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
