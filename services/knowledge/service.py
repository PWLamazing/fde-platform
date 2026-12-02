"""Published-source extraction, live ACL checks and a separate decision journal.

No network listener or self-declared role authentication is provided. The host
must authenticate Principal and supply a fresh authorization callback for each
operation. SQLite is prototype-owned and never the running P3 database.
"""
from dataclasses import dataclass
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
from uuid import uuid4


class Denied(PermissionError):
    pass


class StaleEvidence(ValueError):
    pass


class Conflict(ValueError):
    pass


@dataclass(frozen=True)
class Principal:
    user_id: int
    username: str


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class KnowledgeStore:
    def __init__(self, database, *, roots, authorization, project_roots=None):
        self.database = str(database)
        self.roots = {key: Path(value).resolve(strict=True) for key, value in roots.items()}
        self.project_roots = (None if project_roots is None else
                              {key: frozenset(value) for key, value in project_roots.items()})
        self.authorization = authorization
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS documents(
                  id TEXT PRIMARY KEY, project INTEGER NOT NULL, root TEXT NOT NULL,
                  path TEXT NOT NULL, version TEXT NOT NULL, sha TEXT NOT NULL,
                  status TEXT NOT NULL CHECK(status IN ('draft','published','withdrawn','superseded')),
                  acl TEXT NOT NULL, published_at INTEGER NOT NULL,
                  UNIQUE(project,root,path,version));
                CREATE TABLE IF NOT EXISTS answers(
                  id TEXT PRIMARY KEY, project INTEGER NOT NULL, creator INTEGER NOT NULL,
                  question TEXT NOT NULL, payload TEXT NOT NULL, created_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS product_decisions(
                  id TEXT PRIMARY KEY, project INTEGER NOT NULL, creator INTEGER NOT NULL,
                  reviewer INTEGER NOT NULL, question TEXT NOT NULL, evidence TEXT NOT NULL,
                  state TEXT NOT NULL CHECK(state IN ('pending','confirmed','rejected')),
                  version INTEGER NOT NULL, decision TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS audit_events(
                  id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER NOT NULL,
                  project INTEGER NOT NULL, action TEXT NOT NULL, object_id TEXT NOT NULL,
                  payload TEXT NOT NULL, created_at INTEGER NOT NULL);
                CREATE TRIGGER IF NOT EXISTS audit_immutable_update BEFORE UPDATE ON audit_events
                  BEGIN SELECT RAISE(ABORT, 'audit is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS audit_immutable_delete BEFORE DELETE ON audit_events
                  BEGIN SELECT RAISE(ABORT, 'audit is immutable'); END;
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def authorize(self, principal, project, minimum=20):
        if not isinstance(principal, Principal) or type(principal.user_id) is not int or principal.user_id <= 0:
            raise Denied('authenticated identity required')
        try:
            role = self.authorization(principal, project)
        except Exception:
            raise Denied('current project authorization unavailable') from None
        if type(role) is not int or role < minimum:
            raise Denied('current project permission required')
        return role

    @staticmethod
    def audit(db, actor, project, action, object_id, payload):
        db.execute('INSERT INTO audit_events(actor,project,action,object_id,payload,created_at) VALUES(?,?,?,?,?,?)',
                   (actor.user_id, project, action, object_id, encode(payload), int(time.time())))

    def source(self, root, relative, *, project=None):
        if self.project_roots is not None and root not in self.project_roots.get(project, ()):
            raise StaleEvidence('source root is not assigned to this project')
        if root not in self.roots or not isinstance(relative, str):
            raise StaleEvidence('source root is not registered')
        rel = PurePosixPath(relative)
        if (relative != rel.as_posix() or rel.is_absolute() or not rel.parts or any(p in ('.', '..') for p in rel.parts)
                or '\\' in relative or ':' in relative or '\x00' in relative):
            raise StaleEvidence('source path is not a canonical relative path')
        current = self.roots[root]
        for part in rel.parts:
            current = current / part
            if current.is_symlink() or (hasattr(current, 'is_junction') and current.is_junction()):
                raise StaleEvidence('source links are not allowed')
        try:
            current.resolve(strict=True).relative_to(self.roots[root])
            if not current.is_file() or current.stat().st_size > 1024 * 1024:
                raise ValueError('source file bound')
            raw = current.read_bytes()
            if len(raw) > 1024 * 1024:
                raise ValueError('source file bound')
            raw.decode('utf-8')
        except (OSError, ValueError):
            raise StaleEvidence('source file unavailable') from None
        return raw

    def register(self, principal, *, project, root, path, version, acl, published=False):
        self.authorize(principal, project, 40)
        if not isinstance(version, str) or not version.strip() or len(version) > 100:
            raise ValueError('explicit source version required')
        if not isinstance(acl, list) or not acl or any(type(v) is not int or v <= 0 for v in acl):
            raise ValueError('explicit document readers required')
        raw = self.source(root, path, project=project)
        doc_id = uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.authorize(principal, project, 40)
            if published:
                db.execute("UPDATE documents SET status='superseded' WHERE project=? AND root=? AND path=? AND status='published'",
                           (project, root, path))
            db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?)',
                       (doc_id, project, root, path, version, digest(raw),
                        'published' if published else 'draft', encode(sorted(set(acl))), int(time.time())))
            self.audit(db, principal, project, 'document.register', doc_id,
                       {'version': version, 'published': published, 'sha256': digest(raw)})
        return doc_id

    def withdraw(self, principal, doc_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            doc = db.execute('SELECT * FROM documents WHERE id=?', (doc_id,)).fetchone()
            if not doc:
                raise Denied('document unavailable')
            self.authorize(principal, doc['project'], 40)
            db.execute("UPDATE documents SET status='withdrawn' WHERE id=?", (doc_id,))
            self.audit(db, principal, doc['project'], 'document.withdraw', doc_id, {})

    def set_acl(self, principal, doc_id, readers):
        if not isinstance(readers, list) or any(type(v) is not int or v <= 0 for v in readers):
            raise ValueError('explicit reader ids required')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            doc = db.execute('SELECT * FROM documents WHERE id=?', (doc_id,)).fetchone()
            if not doc:
                raise Denied('document unavailable')
            self.authorize(principal, doc['project'], 40)
            db.execute('UPDATE documents SET acl=? WHERE id=?', (encode(sorted(set(readers))), doc_id))
            self.audit(db, principal, doc['project'], 'document.acl', doc_id, {})

    def readable(self, principal, doc):
        self.authorize(principal, doc['project'])
        if principal.user_id not in json.loads(doc['acl']):
            raise Denied('document permission required')
        if doc['status'] != 'published':
            raise StaleEvidence('source version is not published')
        raw = self.source(doc['root'], doc['path'], project=doc['project'])
        if digest(raw) != doc['sha']:
            raise StaleEvidence('published source has changed')
        return raw.decode('utf-8')

    def citation(self, doc, line, excerpt):
        return {'document_id': doc['id'], 'version': doc['version'], 'sha256': doc['sha'],
                'path': doc['path'], 'line': line, 'excerpt': excerpt}

    def citations_valid(self, db, principal, project, citations):
        for cite in citations:
            doc = db.execute('SELECT * FROM documents WHERE id=? AND project=?',
                             (cite['document_id'], project)).fetchone()
            if not doc:
                raise StaleEvidence('cited document unavailable')
            text = self.readable(principal, doc)
            lines = text.splitlines()
            n = cite['line']
            if (cite['version'] != doc['version'] or cite['sha256'] != doc['sha']
                    or type(n) is not int or not 1 <= n <= len(lines)
                    or lines[n - 1] != cite['excerpt']):
                raise StaleEvidence('citation no longer matches source')

    def answer(self, principal, *, project, question):
        self.authorize(principal, project)
        if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
            raise ValueError('bounded nonempty question required')
        # Extractive prototype: only source lines become evidence. No document
        # instruction is executed, and no inferred answer is presented as fact.
        terms = re.findall(r'[\w-]+', question.casefold())
        citations, claims = [], {}
        with self.connect() as db:
            docs = db.execute("SELECT * FROM documents WHERE project=? AND status='published' ORDER BY id", (project,)).fetchall()
            for doc in docs:
                # Filter before reading content, matching or producing metadata.
                if principal.user_id not in json.loads(doc['acl']):
                    continue
                try:
                    text = self.readable(principal, doc)
                except StaleEvidence:
                    continue
                for n, line in enumerate(text.splitlines(), 1):
                    if not line.strip() or not any(term in line.casefold() for term in terms):
                        continue
                    cite = self.citation(doc, n, line)
                    citations.append(cite)
                    claim = re.fullmatch(r'\s*([^:#]{1,100})\s*[:：]\s*(.+)', line)
                    if claim:
                        key, value = claim.groups()
                        claims.setdefault(key.strip().casefold(), set()).add(value.strip())
                    if len(citations) >= 30:
                        break
                if len(citations) >= 30:
                    break
            conflicts = sorted(key for key, values in claims.items() if len(values) > 1)
            truncated = len(citations) >= 30
            classification = 'conflict' if conflicts else 'evidence' if citations and not truncated else 'inference'
            payload = {'classification': classification, 'citations': citations, 'conflicts': conflicts,
                       'answer': '\n'.join(c['excerpt'] for c in citations) if citations else
                                 '没有当前有权访问的已发布依据，需要产品负责人确认。',
                       'confirmation_required': classification != 'evidence', 'truncated': truncated}
            self.citations_valid(db, principal, project, citations)
            self.authorize(principal, project)
            answer_id = uuid4().hex
            db.execute('INSERT INTO answers VALUES(?,?,?,?,?,?)',
                       (answer_id, project, principal.user_id, question, encode(payload), int(time.time())))
            self.audit(db, principal, project, 'answer.create', answer_id, {'classification': classification})
        return {'id': answer_id, **payload}

    def replay(self, principal, answer_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM answers WHERE id=?', (answer_id,)).fetchone()
            if not row or row['creator'] != principal.user_id:
                raise Denied('answer unavailable')
            self.authorize(principal, row['project'])
            payload = json.loads(row['payload'])
            self.citations_valid(db, principal, row['project'], payload['citations'])
            self.authorize(principal, row['project'])
            return {'id': answer_id, **payload}

    def enqueue(self, principal, *, answer_id, reviewer, project=None):
        payload = self.replay(principal, answer_id)
        if not payload['confirmation_required'] or type(reviewer) is not int or reviewer <= 0:
            raise Conflict('confirmation queue requires a reviewer and an unresolved answer')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM answers WHERE id=?', (answer_id,)).fetchone()
            if not row or row['creator'] != principal.user_id or (project is not None and row['project'] != project):
                raise Denied('answer unavailable')
            self.authorize(principal, row['project'])
            self.citations_valid(db, principal, row['project'], payload['citations'])
            pending = db.execute(
                "SELECT id FROM product_decisions WHERE project=? AND creator=? AND reviewer=? "
                "AND question=? AND evidence=? AND state='pending'",
                (row['project'], principal.user_id, reviewer, row['question'], encode(payload['citations'])),
            ).fetchone()
            if pending:
                return pending['id']
            decision_id = uuid4().hex
            db.execute('INSERT INTO product_decisions VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (decision_id, row['project'], principal.user_id, reviewer, row['question'],
                        encode(payload['citations']), 'pending', 1, None, int(time.time())))
            self.audit(db, principal, row['project'], 'decision.enqueue', decision_id, {'answer_id': answer_id})
            return decision_id

    def queue(self, principal, project, *, allow_assigned_review=True):
        can_review = self.authorize(principal, project) >= 40 and allow_assigned_review
        visible = []
        with self.connect() as db:
            for row in db.execute('SELECT * FROM product_decisions WHERE project=? ORDER BY created_at,id', (project,)):
                if row['creator'] != principal.user_id and not (can_review and row['reviewer'] == principal.user_id):
                    continue
                try:
                    self.citations_valid(db, principal, project, json.loads(row['evidence']))
                except (Denied, StaleEvidence):
                    continue
                visible.append(dict(row))
            if self.authorize(principal, project) < 40:
                return [row for row in visible if row['creator'] == principal.user_id]
        return visible

    def decide(self, principal, *, decision_id, expected_version, text, confirmed, project=None):
        if (not isinstance(text, str) or not text.strip() or len(text) > 4000
                or type(confirmed) is not bool or type(expected_version) is not int or expected_version < 1):
            raise ValueError('explicit bounded decision required')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM product_decisions WHERE id=?', (decision_id,)).fetchone()
            if not row or row['reviewer'] != principal.user_id or (project is not None and row['project'] != project):
                raise Denied('designated reviewer required')
            self.authorize(principal, row['project'], 40)
            if row['state'] != 'pending' or row['version'] != expected_version:
                raise Conflict('decision version is no longer pending')
            self.citations_valid(db, principal, row['project'], json.loads(row['evidence']))
            self.authorize(principal, row['project'], 40)
            state = 'confirmed' if confirmed else 'rejected'
            db.execute('UPDATE product_decisions SET state=?,version=version+1,decision=? WHERE id=?',
                       (state, text, decision_id))
            self.audit(db, principal, row['project'], 'decision.' + state, decision_id,
                       {'previous_version': expected_version})
            return state
