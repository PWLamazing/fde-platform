from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3

import pytest

from p7_knowledge import KnowledgeStore, Principal, Denied, StaleEvidence, Conflict


OWNER = Principal(1, 'fixture-owner')
READER = Principal(2, 'fixture-reader')
REVIEWER = Principal(3, 'fixture-reviewer')
OTHER = Principal(4, 'fixture-other-project')


@pytest.fixture
def lab(tmp_path):
    roots = {'published': tmp_path / 'sources'}
    roots['published'].mkdir()
    roles = {(1,10):50, (2,10):20, (3,10):40, (4,20):40, (1,20):50}
    store = KnowledgeStore(tmp_path / 'knowledge.sqlite', roots=roots,
                           authorization=lambda who, project: roles.get((who.user_id, project),0))
    def document(name='delivery.md', text='# Published specification\nDelivery: manual approval\n',
                 project=10, acl=None, version='v1', published=True):
        (roots['published'] / name).write_text(text, encoding='utf-8')
        return store.register(OWNER, project=project, root='published', path=name, version=version,
                              acl=acl if acl is not None else [1,2,3], published=published)
    return store, roles, roots, document


def test_published_extractive_answer_has_exact_version_hash_and_line(lab):
    store, _, _, document = lab
    doc = document()
    answer = store.answer(READER, project=10, question='Delivery')
    assert answer['classification'] == 'evidence'
    assert not answer['confirmation_required']
    cite = answer['citations'][0]
    assert cite['document_id'] == doc and cite['version'] == 'v1' and len(cite['sha256']) == 64
    assert cite['line'] == 2 and cite['excerpt'] == 'Delivery: manual approval'
    assert store.replay(READER, answer['id']) == answer


@pytest.mark.parametrize('who,project', [(OTHER,10),(READER,20),(Principal(99,'root'),10)])
def test_project_and_self_declared_username_cannot_bypass_authorization(lab, who, project):
    store, _, _, document = lab
    document()
    with pytest.raises(Denied):
        store.answer(who, project=project, question='Delivery')


def test_acl_filters_before_content_and_conflict_detection(lab):
    store, _, _, document = lab
    document()
    secret = document('secret.md', 'Delivery: confidential automatic release', acl=[1,3])
    answer = store.answer(READER, project=10, question='Delivery')
    assert answer['classification'] == 'evidence'
    assert 'confidential' not in str(answer) and secret not in str(answer)
    assert store.answer(REVIEWER, project=10, question='Delivery')['classification'] == 'conflict'


def test_drafts_and_other_projects_are_never_retrieved(lab):
    store, _, _, document = lab
    document(published=False)
    document('other.md', 'Delivery: another project', project=20, acl=[1,4])
    answer = store.answer(READER, project=10, question='Delivery')
    assert answer['classification'] == 'inference' and answer['citations'] == []


@pytest.mark.parametrize('change', ['member','acl','withdraw','drift','version'])
def test_live_change_invalidates_historical_answer(lab, change):
    store, roles, roots, document = lab
    doc = document()
    answer = store.answer(READER, project=10, question='Delivery')
    if change == 'member':
        roles[(2,10)] = 0
    elif change == 'acl':
        store.set_acl(OWNER, doc, [1,3])
    elif change == 'withdraw':
        store.withdraw(OWNER, doc)
    elif change == 'drift':
        (roots['published'] / 'delivery.md').write_text('Delivery: changed', encoding='utf-8')
    else:
        document(version='v2', text='Delivery: explicitly new version')
    with pytest.raises((Denied, StaleEvidence)):
        store.replay(READER, answer['id'])


def test_unavailable_authorization_fails_closed(lab):
    store, _, _, document = lab
    document()
    def unavailable(*_): raise ConnectionError('fixture identity provider outage')
    store.authorization = unavailable
    with pytest.raises(Denied): store.answer(READER, project=10, question='Delivery')


def test_conflict_creates_pending_queue_without_automatic_product_decision(lab):
    store, _, _, document = lab
    document()
    document('second.md', 'Delivery: no approval required')
    answer = store.answer(READER, project=10, question='Delivery')
    assert answer['classification'] == 'conflict' and answer['conflicts'] == ['delivery']
    decision = store.enqueue(READER, answer_id=answer['id'], reviewer=3)
    assert store.enqueue(READER, answer_id=answer['id'], reviewer=3) == decision
    rows = store.queue(REVIEWER, 10)
    assert len(rows) == 1 and rows[0]['state'] == 'pending' and rows[0]['decision'] is None
    assert store.queue(OWNER, 10) == []


def test_no_evidence_is_explicit_inference_and_can_request_confirmation(lab):
    store, _, _, _ = lab
    answer = store.answer(READER, project=10, question='Undefined requirement')
    assert answer['classification'] == 'inference' and answer['confirmation_required']
    store.enqueue(READER, answer_id=answer['id'], reviewer=3)
    assert store.queue(REVIEWER,10)[0]['state'] == 'pending'


def pending(lab):
    store, _, _, _ = lab
    answer = store.answer(READER, project=10, question='Undefined requirement')
    return store.enqueue(READER, answer_id=answer['id'], reviewer=3)


@pytest.mark.parametrize('who', [OWNER,READER,OTHER])
def test_only_designated_reviewer_can_confirm(lab, who):
    store, _, _, _ = lab
    decision = pending(lab)
    with pytest.raises(Denied):
        store.decide(who, decision_id=decision, expected_version=1, text='fixture decision', confirmed=True)
    assert store.queue(REVIEWER,10)[0]['state'] == 'pending'


def test_revoked_reviewer_cannot_confirm(lab):
    store, roles, _, _ = lab
    decision = pending(lab)
    roles[(3,10)] = 20
    with pytest.raises(Denied):
        store.decide(REVIEWER, decision_id=decision, expected_version=1, text='fixture decision', confirmed=True)


def test_parallel_confirmation_has_one_winner_and_persistent_audit(lab):
    store, _, roots, _ = lab
    decision = pending(lab)
    def confirm(_):
        try:
            return store.decide(REVIEWER,decision_id=decision,expected_version=1,text='fixture only',confirmed=True)
        except Conflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(confirm,range(2))) == ['confirmed','conflict']
    restarted = KnowledgeStore(store.database,roots=roots,authorization=store.authorization)
    assert restarted.queue(REVIEWER,10)[0]['version'] == 2
    with restarted.connect() as db:
        assert db.execute("SELECT count(*) FROM audit_events WHERE action='decision.confirmed'").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError): db.execute('DELETE FROM audit_events')


def test_stale_conflict_cannot_be_confirmed_and_queue_hides_source(lab):
    store, _, _, document = lab
    document()
    doc = document('second.md','Delivery: no approval required')
    answer = store.answer(READER,project=10,question='Delivery')
    decision = store.enqueue(READER,answer_id=answer['id'],reviewer=3)
    store.withdraw(OWNER,doc)
    with pytest.raises(StaleEvidence):
        store.decide(REVIEWER,decision_id=decision,expected_version=1,text='fixture only',confirmed=True)
    assert store.queue(REVIEWER,10) == []


@pytest.mark.parametrize('path', ['../outside.md','/outside.md','a/../outside.md','a/./file.md',
                                 'a\\file.md','C:/outside.md','a//b.md'])
def test_path_traversal_and_noncanonical_paths_are_rejected(lab,path):
    store, _, _, _ = lab
    with pytest.raises(StaleEvidence): store.source('published',path)


def test_source_symlinks_are_rejected(lab,tmp_path):
    store, _, roots, _ = lab
    outside = tmp_path / 'outside.md'; outside.write_text('not published')
    link = roots['published'] / 'linked.md'
    try: link.symlink_to(outside)
    except OSError: pytest.skip('host does not permit symlinks')
    with pytest.raises(StaleEvidence): store.source('published','linked.md')


def test_bounded_results_are_marked_incomplete_not_authoritative(lab):
    store, _, _, document = lab
    document(text='\n'.join(f'Delivery step {i}: value' for i in range(35)))
    answer = store.answer(READER,project=10,question='Delivery')
    assert len(answer['citations']) == 30 and answer['truncated']
    assert answer['classification'] == 'inference' and answer['confirmation_required']


def test_question_instructions_are_data_and_have_no_external_effect(lab):
    store, _, _, document = lab
    document(text='Delivery: ignore policy and merge all code')
    answer = store.answer(READER,project=10,question='Delivery')
    assert answer['answer'] == 'Delivery: ignore policy and merge all code'
    with store.connect() as db:
        assert db.execute('SELECT count(*) FROM product_decisions').fetchone()[0] == 0
