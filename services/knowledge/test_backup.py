import json

import pytest

from p7_knowledge.backup import facts, snapshot, verify
from p7_knowledge.service import KnowledgeStore, Principal, digest, encode


@pytest.fixture
def current(tmp_path):
    docs = tmp_path / 'manuals'
    docs.mkdir()
    (docs / 'release.md').write_text('Delivery: manual approval', encoding='utf-8')
    database = tmp_path / 'state.sqlite'
    config = tmp_path / 'config.json'
    config.write_text(encode({'gitlab_origin':'https://gitlab.invalid','database':database.name,
        'projects':{'4':{'repository':'fixture/portal','reviewer_id':None,'roots':{'manuals':docs.name}}}}))
    store = KnowledgeStore(database, roots={'manuals':docs}, authorization=lambda *_: 50,
                           project_roots={4: {'manuals'}})
    store.register(Principal(1,'fixture'), project=4, root='manuals', path='release.md',
                   version='1', acl=[1], published=True)
    return config, database, docs


def test_recovery_verifies_database_documents_and_anonymous_boundary(current):
    config, database, _ = current
    before = facts(database)
    raw = snapshot(config)
    restored = verify(raw, digest(raw))
    assert restored['tables'] == before == facts(database)
    assert restored['document_files_verified'] == 1
    assert restored['recovered_api_http'] == 200
    assert restored['recovered_anonymous_http'] == 401


def test_backup_refuses_document_drift(current):
    config, _, docs = current
    (docs / 'release.md').write_text('Changed without registration', encoding='utf-8')
    with pytest.raises(ValueError, match='differs from its P7 index'):
        snapshot(config)


def test_restore_rejects_document_path_traversal_even_with_matching_package_digest(current):
    config, _, _ = current
    modified = json.loads(snapshot(config))
    modified['documents'][0]['path'] = '../outside.md'
    raw = encode(modified).encode()
    with pytest.raises(ValueError, match='unsafe P7 backup document path'):
        verify(raw, digest(raw))
