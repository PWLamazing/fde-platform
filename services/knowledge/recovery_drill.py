"""Prepare or verify a disposable P7 recovery fixture. Uses synthetic data only."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .service import Denied, KnowledgeStore, Principal, StaleEvidence, digest, encode


PROJECT = 100
OWNER, READER, REVIEWER = (Principal(i, f'synthetic-{i}') for i in range(1, 4))
SOURCES = {
    'public.md': ('Delivery: manual approval', [1, 2, 3], True),
    'restricted.md': ('Delivery: automatic approval', [1, 3], True),
    'draft.md': ('Delivery: hidden draft', [1, 2, 3], False),
}
FILES = ('state.sqlite', *SOURCES)
TABLES = ('documents', 'answers', 'product_decisions', 'audit_events')


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def rejects(error, operation):
    try:
        operation()
    except error:
        return True
    return False


def store_at(directory, roles):
    return KnowledgeStore(directory / 'state.sqlite', roots={'fixture': directory},
                          project_roots={PROJECT: {'fixture'}},
                          authorization=lambda actor, project: roles.get(actor.user_id, 0) if project == PROJECT else 0)


def fingerprints(db):
    require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'SQLite integrity check failed')
    require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'SQLite foreign key check failed')
    return {table: digest(encode(db.execute(f'SELECT * FROM {table} ORDER BY id').fetchall()).encode())
            for table in TABLES}


def prepare(bundle):
    bundle.mkdir()
    with TemporaryDirectory(prefix='fde-p7-source-') as temp:
        source = Path(temp)
        store = store_at(source, {1: 50, 2: 20, 3: 40})
        document_ids = {}
        for name, (content, readers, published) in SOURCES.items():
            (source / name).write_text(content, encoding='utf-8')
            document_ids[name] = store.register(OWNER, project=PROJECT, root='fixture', path=name,
                                                version='fixture-v1', acl=readers, published=published)
            shutil.copyfile(source / name, bundle / name)
        reader = store.answer(READER, project=PROJECT, question='Delivery')
        conflict = store.answer(OWNER, project=PROJECT, question='Delivery')
        pending = store.enqueue(OWNER, answer_id=conflict['id'], reviewer=REVIEWER.user_id)
        with closing(sqlite3.connect(source / 'state.sqlite')) as original, \
             closing(sqlite3.connect(bundle / 'state.sqlite')) as copy:
            original.backup(copy)
            tables = fingerprints(original)
            require(fingerprints(copy) == tables, 'backup differs from source')
        manifest = {'files': {name: digest((bundle / name).read_bytes()) for name in FILES},
                    'tables': tables, 'reader': reader, 'conflict': conflict, 'pending': pending,
                    'document_ids': document_ids, 'source_platform': sys.platform,
                    'source_sqlite_version': sqlite3.sqlite_version}
        raw = encode(manifest).encode('utf-8')
        (bundle / 'manifest.json').write_bytes(raw)
    return {'manifest_sha256': digest(raw), 'source_workspace_removed': not source.exists()}


def verify(bundle, expected_manifest):
    raw = (bundle / 'manifest.json').read_bytes()
    require(digest(raw) == expected_manifest, 'manifest digest mismatch')
    manifest = json.loads(raw)
    with TemporaryDirectory(prefix='fde-p7-recovered-') as temp:
        destination = Path(temp)
        for name in FILES:
            data = (bundle / name).read_bytes()
            require(digest(data) == manifest['files'][name], f'backup file digest mismatch: {name}')
            (destination / name).write_bytes(data)
        with closing(sqlite3.connect(destination / 'state.sqlite')) as db:
            require(fingerprints(db) == manifest['tables'], 'restored table fingerprints differ')
            require(rejects(sqlite3.IntegrityError, lambda: db.execute('DELETE FROM audit_events')),
                    'restored audit records are mutable')

        roles = {1: 50, 2: 20, 3: 40}
        store = store_at(destination, roles)
        reader = store.replay(READER, manifest['reader']['id'])
        require(reader == manifest['reader'] and reader['classification'] == 'evidence'
                and [item['path'] for item in reader['citations']] == ['public.md'], 'reader evidence differs')
        conflict = store.replay(OWNER, manifest['conflict']['id'])
        require(conflict == manifest['conflict'] and conflict['classification'] == 'conflict'
                and {item['path'] for item in conflict['citations']} == {'public.md', 'restricted.md'},
                'conflict evidence differs')
        queue = store.queue(REVIEWER, PROJECT)
        require(len(queue) == 1 and queue[0]['id'] == manifest['pending'] and queue[0]['state'] == 'pending'
                and queue[0]['version'] == 1, 'pending review differs')
        require(not store.queue(READER, PROJECT), 'unrelated reader sees pending review')
        require(rejects(Denied, lambda: store.answer(READER, project=PROJECT + 1, question='Delivery')),
                'cross-project question accepted')
        roles[2] = 0
        require(rejects(Denied, lambda: store.replay(READER, reader['id'])), 'revoked reader replay accepted')
        roles[2] = 20
        store.set_acl(OWNER, manifest['document_ids']['public.md'], [1, 3])
        require(rejects(Denied, lambda: store.replay(READER, reader['id'])), 'removed ACL replay accepted')
        (destination / 'restricted.md').write_text('Delivery: modified', encoding='utf-8')
        require(rejects(StaleEvidence, lambda: store.replay(OWNER, conflict['id'])),
                'changed source replay accepted')
        require(not store.queue(REVIEWER, PROJECT), 'stale citations appeared in the review queue')
        with store.connect() as db:
            decision = db.execute('SELECT state,version FROM product_decisions').fetchone()
            require(tuple(decision) == ('pending', 1), 'recovery exercise modified the decision')
    return {'mode': 'synthetic-p7-recovery', 'source_platform': manifest['source_platform'],
            'source_sqlite_version': manifest['source_sqlite_version'], 'restore_platform': sys.platform,
            'restore_sqlite_version': sqlite3.sqlite_version, 'manifest_sha256': expected_manifest,
            'integrity_verified': True, 'tables_verified': list(TABLES), 'immutable_audit_verified': True,
            'citation_paths_and_versions_verified': True, 'pending_decisions_restored': 1,
            'confirmed_decisions': 0, 'cross_project_denied': True, 'revoked_member_denied': True,
            'removed_document_acl_denied': True, 'changed_source_replay_denied': True,
            'stale_review_hidden': True, 'restored_workspace_removed': not destination.exists()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--verify-manifest', help='Verify a fixture rather than preparing a new one')
    args = parser.parse_args()
    result = verify(args.bundle, args.verify_manifest) if args.verify_manifest else prepare(args.bundle)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
