"""Single-post task evidence must not become or borrow global content evidence."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

import pytest

from backend.audit_agent.ingestion import IngestionStore, SelectedContentPayloadUnavailableError
from test_triage_media_ingestion import prepared, ingest, source


def scoped(tmp_path, *tasks):
    store = IngestionStore(tmp_path / 'ingestion.sqlite3')
    for task in tasks:
        store.bind_task_scope(task, 'dy', '42')
    return store


def shared(store):
    with store._connect() as db:
        row = db.execute('SELECT * FROM contents WHERE platform="dy" AND content_key="42"').fetchone()
        return dict(row) if row else None


def test_two_independent_jobs_keep_distinct_comments_and_results(tmp_path):
    store = scoped(tmp_path, 'first', 'second')
    [first] = ingest(store, tmp_path, 'first', prepared('first', desc='old'), comment='old')
    original = Path(first['raw_item_path']).read_bytes()
    identity = shared(store)
    assert identity['collection_status'] != 'complete' and not identity['raw_item_path']
    assert not identity['result_path'] and not store.reusable_content_keys('dy', ['42'])
    assert store.claim_content_for_analysis('first', 'dy', '42') is True
    store.mark_content_status('dy', '42', 'completed', 'first-result', task_id='first', audit_result_id=1)
    [second] = ingest(store, tmp_path, 'second', prepared('second', desc='new'), comment='new')
    assert second['comments'][0]['content'] == 'new'
    assert store.claim_content_for_analysis('second', 'dy', '42') is True
    store.mark_content_status('dy', '42', 'completed', 'second-result', task_id='second', audit_result_id=2)
    assert Path(first['raw_item_path']).read_bytes() == original
    assert shared(store) == identity
    for task, comment, result in [('first', 'old', 'first-result'), ('second', 'new', 'second-result')]:
        [ref] = store.validated_refs_for_task(task)
        assert ref['comments'][0]['content'] == comment and ref['result_path'] == result
    assert store.validated_selection_for_task('first', complete_only=True)[0]


@pytest.mark.parametrize('order', [('single', 'ordinary'), ('ordinary', 'single')])
def test_ordinary_and_single_post_do_not_publish_each_others_evidence(tmp_path, order):
    store = scoped(tmp_path, 'single')
    outputs = {}
    for task in order:
        item = prepared(task) if task == 'single' else dict(aweme_id='42', desc='ordinary', collection_route_provenance=source(task))
        outputs[task], = ingest(store, tmp_path, task, item, comment=task)
    content = shared(store)
    assert content['collection_status'] == 'complete'
    assert json.loads(Path(content['raw_item_path']).read_text())['task_id'] == 'ordinary'
    before = dict(content)
    assert store.claim_content_for_analysis('single', 'dy', '42')
    store.mark_content_status('dy', '42', 'failed', task_id='single')
    store.reset_analyzing_for_task('single')
    assert shared(store) == before
    assert store.validated_refs_for_task('ordinary')[0]['comments'][0]['content'] == 'ordinary'
    assert store.validated_refs_for_task('single')[0]['comments'][0]['content'] == 'single'
    assert store.claim_content_for_analysis('ordinary', 'dy', '42')
    store.mark_content_status('dy', '42', 'completed', 'ordinary-result', task_id='ordinary')
    assert shared(store)['analyze_status'] == 'completed'


@pytest.mark.parametrize('damage', ['missing_path', 'missing_file', 'foreign_task', 'missing_binding', 'foreign_comment', 'foreign_media_source'])
def test_missing_or_foreign_task_evidence_cannot_use_shared_fallback(tmp_path, damage):
    store = scoped(tmp_path, 'single')
    ingest(store, tmp_path, 'ordinary', dict(aweme_id='42', desc='old'), comment='historical')
    [ref] = ingest(store, tmp_path, 'single', prepared('single'), comment='current')
    path = Path(ref['raw_item_path'])
    if damage == 'missing_path':
        with store._connect() as db:
            db.execute("UPDATE task_contents SET raw_item_path='' WHERE task_id='single'")
    elif damage == 'missing_file':
        path.unlink()
    else:
        payload = json.loads(path.read_text())
        if damage == 'foreign_task': payload['task_id'] = 'ordinary'
        if damage == 'missing_binding': payload['item'].pop('triage_media_binding')
        if damage == 'foreign_comment': payload['comments'][0]['aweme_id'] = 'wrong'
        if damage == 'foreign_media_source':
            with store._connect() as db:
                db.execute("UPDATE task_contents SET use_context_json=? WHERE task_id='single'", (json.dumps({'media_source_task_id': 'ordinary'}),))
        path.write_text(json.dumps(payload))
    for reader in (store.pending_for_task, store.refs_for_task, store.validated_refs_for_task):
        with pytest.raises(SelectedContentPayloadUnavailableError):
            reader('single')
    assert store.validated_refs_for_task('ordinary')[0]['comments'][0]['content'] == 'historical'


def test_scope_rejects_mismatched_target_or_foreign_preparation_before_ingest(tmp_path):
    store = scoped(tmp_path, 'single')
    with pytest.raises(ValueError): store.bind_task_scope('single', 'dy', '43')
    with pytest.raises(ValueError): store.claim_content_for_analysis('single', 'dy', '43')
    assert store.claim_content_for_analysis('single', 'dy', '42') is False
    with pytest.raises((ValueError, SelectedContentPayloadUnavailableError)):
        ingest(store, tmp_path, 'single', prepared('ordinary'), media_source_task_id='ordinary')
    assert shared(store) is None
    with pytest.raises((ValueError, SelectedContentPayloadUnavailableError)):
        ingest(store, tmp_path, 'single', dict(aweme_id='42'), batch='unprepared')
    assert shared(store) is None


def test_concurrent_ordinary_and_single_capture_preserve_task_and_shared_sources(tmp_path):
    store = scoped(tmp_path, 'single')
    peer = IngestionStore(store.db_path)
    barrier = threading.Barrier(2)
    def collect(task):
        barrier.wait()
        return ingest(store if task == 'single' else peer, tmp_path, task,
                      prepared(task) if task == 'single' else dict(aweme_id='42', desc=task), comment=task)
    with ThreadPoolExecutor(2) as executor:
        list(executor.map(collect, ['single', 'ordinary']))
    assert store.validated_refs_for_task('single')[0]['comments'][0]['content'] == 'single'
    assert peer.validated_refs_for_task('ordinary')[0]['comments'][0]['content'] == 'ordinary'
    assert json.loads(Path(shared(store)['raw_item_path']).read_text())['task_id'] == 'ordinary'


def test_separate_store_claims_one_task_atomically_and_bindings_are_task_specific(tmp_path):
    store = scoped(tmp_path, 'single')
    ingest(store, tmp_path, 'single', prepared('single'))
    peer = IngestionStore(store.db_path)
    peer.bind_task_scope('single', 'dy', '42')
    before = shared(store)
    barrier = threading.Barrier(2)
    def claim(instance):
        barrier.wait()
        return instance.claim_content_for_analysis('single', 'dy', '42')
    with ThreadPoolExecutor(2) as executor:
        assert sorted(executor.map(claim, [store, peer])) == [False, True]
    assert shared(store) == before
    assert store.claim_content_for_analysis('ordinary', 'dy', '43') is None


def test_existing_shared_risk_result_is_neither_reused_nor_overwritten(tmp_path):
    store = scoped(tmp_path, 'single')
    [ordinary] = ingest(store, tmp_path, 'ordinary', dict(aweme_id='42', desc='old'), comment='old')
    assert store.claim_content_for_analysis('ordinary', 'dy', '42') is True
    store.mark_content_status('dy', '42', 'completed', 'old-risk-result', task_id='ordinary', audit_result_id=17)
    original = shared(store)
    original_bytes = Path(ordinary['raw_item_path']).read_bytes()
    [current] = ingest(store, tmp_path, 'single', prepared('single', desc='new'), comment='new')
    restored = IngestionStore(store.db_path)
    restored.bind_task_scope('single', 'dy', '42')
    assert restored.pending_for_task('single')[0]['comments'] == current['comments']
    assert restored.claim_content_for_analysis('single', 'dy', '42') is True
    restored.mark_content_status('dy', '42', 'completed', 'new-risk-result', task_id='single', audit_result_id=18)
    assert shared(store) == original
    assert Path(ordinary['raw_item_path']).read_bytes() == original_bytes
    assert restored.validated_refs_for_task('single')[0]['audit_result_id'] == 18
    assert restored.validated_refs_for_task('ordinary')[0]['audit_result_id'] == 17


@pytest.mark.parametrize('status', ['analyzing', 'completed', 'skipped'])
def test_later_capture_cannot_replace_already_claimed_task_evidence(tmp_path, status):
    store = scoped(tmp_path, 'single')
    [first] = ingest(store, tmp_path, 'single', prepared('single'), comment='first')
    store.mark_task_content_status('single', 'dy', '42', status, result_path='first-result')
    original = Path(first['raw_item_path']).read_bytes()
    before = store.validated_selection_for_task('single')
    assert ingest(store, tmp_path, 'single', prepared('single', desc='changed', attempt='new'),
                  batch='later', comment='changed') == []
    assert store.validated_selection_for_task('single') == before
    assert Path(first['raw_item_path']).read_bytes() == original
