"""Snapshot the P7 SQLite state and its registered documents for isolated recovery."""

import argparse
from base64 import b64decode, b64encode
from contextlib import closing
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

from p7_knowledge.operator import _unique, load_config
from p7_knowledge.service import KnowledgeStore, digest, encode


TABLES = ('documents', 'answers', 'product_decisions', 'audit_events')
MAX_DB = 16 * 1024 * 1024
MAX_DOCS = 24 * 1024 * 1024
MAX_BUNDLE = 56 * 1024 * 1024


def read_only(path):
    return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)


def facts(path):
    result = {}
    with closing(read_only(path)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('P7 database integrity verification failed')
        for table in TABLES:
            sha = hashlib.sha256()
            count = 0
            for row in db.execute(f'SELECT * FROM {table} ORDER BY id'):
                sha.update((encode(row) + '\n').encode())
                count += 1
            result[table] = {'rows': count, 'sha256': sha.hexdigest()}
    return result


def registered_documents(database, projects, roots):
    store = KnowledgeStore(database, roots=roots, authorization=lambda *_: 0,
                           project_roots={pid: project['roots'] for pid, project in projects.items()})
    total = 0
    documents = {}
    with closing(read_only(database)) as db:
        rows = db.execute("SELECT project,root,path,sha FROM documents "
                          "WHERE status IN ('published','draft') ORDER BY project,root,path")
        for project, root, path, sha in rows:
            key = (root, path)
            if key not in documents:
                content = store.source(root, path, project=project)
                total += len(content)
                if total > MAX_DOCS or len(documents) >= 2048:
                    raise ValueError('P7 backup document limit exceeded')
                documents[key] = {'root':root,'path':path,'sha256':digest(content),
                                  'content':b64encode(content).decode('ascii')}
            if root not in projects[project]['roots'] or documents[key]['sha256'] != sha:
                raise ValueError('registered document differs from its P7 index')
    return list(documents.values())


def snapshot(config_path):
    cfg, database, projects, roots = load_config(config_path)
    if not database.is_file():
        raise ValueError('existing P7 database required')
    if database.stat().st_size > MAX_DB:
        raise ValueError('P7 database exceeds backup limit')
    deadline = time.monotonic()+30

    def progress(_status, _remaining, _total):
        if time.monotonic() > deadline:
            raise TimeoutError('P7 SQLite snapshot did not finish')

    with TemporaryDirectory(prefix='fde-p7-backup-') as temp:
        target = Path(temp) / 'knowledge.sqlite'
        with closing(read_only(database)) as source, closing(sqlite3.connect(target)) as copy:
            source.backup(copy, pages=128, progress=progress, sleep=0.05)
        if target.stat().st_size > MAX_DB:
            raise ValueError('P7 database exceeds backup limit')
        tables = facts(target)
        documents = registered_documents(target, projects, roots)
        raw = target.read_bytes()
    relative_cfg = {**cfg, 'database': 'knowledge.sqlite', 'projects': {
        key: {**item, 'roots': {root: 'docs/'+root for root in item['roots']}}
        for key, item in cfg['projects'].items()}}
    return encode({'schema':1, 'config':relative_cfg, 'database_sha256':digest(raw),
                   'database':b64encode(raw).decode('ascii'), 'documents':documents, 'tables':tables}).encode()


def test_client_probe(config):
    from fastapi.testclient import TestClient
    from p7_knowledge.api import create_app

    with TestClient(create_app(config, container_loopback=True), base_url='http://127.0.0.1') as client:
        return client.get('/health').status_code, client.post('/v1/commands', json={}).status_code


def verify(raw, expected, *, probe=test_client_probe):
    if not 0 < len(raw) <= MAX_BUNDLE or digest(raw) != expected:
        raise ValueError('P7 backup package digest or size differs')
    bundle = json.loads(raw, object_pairs_hook=_unique)
    if bundle['schema'] != 1:
        raise ValueError('unsupported P7 backup schema')
    database_bytes = b64decode(bundle['database'], validate=True)
    if len(database_bytes) > MAX_DB or digest(database_bytes) != bundle['database_sha256']:
        raise ValueError('P7 backup database digest or size differs')
    cfg = bundle['config']
    with TemporaryDirectory(prefix='fde-p7-restore-') as temp:
        root = Path(temp)
        for project in cfg['projects'].values():
            for name,path in project['roots'].items():
                if path != 'docs/'+name or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', name):
                    raise ValueError('unsafe P7 recovery document root')
                (root/path).mkdir(parents=True)
        config = root / 'config.json'
        config.write_text(encode({**cfg, 'database':'knowledge.sqlite'}), encoding='utf-8')
        _, database, projects, roots = load_config(config)
        database.write_bytes(database_bytes)
        entries = bundle['documents']
        if not isinstance(entries, list) or len(entries) > 2048:
            raise ValueError('P7 backup document count exceeds its bound')
        total = 0
        for entry in entries:
            path = PurePosixPath(entry['path'])
            if (entry['path'] != path.as_posix() or not path.parts or path.is_absolute()
                    or any(part in ('.','..') for part in path.parts)
                    or any(character in entry['path'] for character in ('\\',':','\0'))):
                raise ValueError('unsafe P7 backup document path')
            target = roots[entry['root']].joinpath(*path.parts)
            content = b64decode(entry['content'], validate=True)
            total += len(content)
            if len(content) > 1024*1024 or total > MAX_DOCS or digest(content) != entry['sha256']:
                raise ValueError('P7 backup document digest or size differs')
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('xb') as stream:
                stream.write(content)

        restored = facts(database)
        if restored != bundle['tables'] or registered_documents(database, projects, roots) != bundle['documents']:
            raise ValueError('P7 recovered state differs from backup manifest')
        health, anonymous = probe(config)
        if health != 200 or anonymous != 401 or facts(database) != restored:
            raise ValueError('P7 recovered API or anonymous boundary differs')
    return {'backup_sha256':expected, 'database_sha256':bundle['database_sha256'], 'tables':restored,
            'document_files_verified':len(bundle['documents']), 'recovered_api_http':health,
            'recovered_anonymous_http':anonymous}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--snapshot', type=Path)
    action.add_argument('--verify-sha256')
    args = parser.parse_args()
    if args.snapshot:
        raw = snapshot(args.snapshot)
        if len(raw) > MAX_BUNDLE:
            raise ValueError('P7 backup exceeds package limit')
        sys.stdout.buffer.write(raw)
    else:
        print(json.dumps(verify(sys.stdin.buffer.read(MAX_BUNDLE+1), args.verify_sha256)))


if __name__ == '__main__':
    main()
