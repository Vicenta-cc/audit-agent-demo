"""Partial pages remain evidence, never an excuse to replay known work."""
import json
import subprocess

import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_local_wait_runner import local, local_freeze
from tests.test_crawler_adapter_output_handoff import handoff
from backend.audit_agent.crawler_adapter import CrawlOutput, MediaCrawlerAdapter, CrawlerVerificationError
from backend.audit_agent.crawler_read_operation import CrawlerReadError, bind_read_operation
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred

EMPTY_PAGE = ('empty_output', 'unknown', 'search', 'COLLECTION_EMPTY_OUTPUT')
SEARCH_TIMEOUT = ('search_timeout', 'unknown', 'search', 'READ_TIMEOUT')


def partial_producer(s, failure=EMPTY_PAGE):
    call = producer(s, [failure, failure, SUCCESS])
    def read(claimed, route, directory):
        try:
            output = call(claimed, route, directory)
        except CrawlerReadError as error:
            error.partial_output = CrawlOutput('dy', [
                {'aweme_id': 'first', 'collection_route_provenance': {'account_id': claimed.account['id']}},
            ], [{'comment_id': 'comment-first', 'aweme_id': 'first'}], directory)
            raise
        output.contents = [{'aweme_id': 'first'}, {'aweme_id': 'next'}]
        return output
    return read


@pytest.mark.parametrize('failure', [EMPTY_PAGE, SEARCH_TIMEOUT])
def test_partial_empty_page_rotates_preserves_sources_and_reuses_completed(local, failure):
    s = local
    output = s.runner.read('unit', 'search', {}, partial_producer(s, failure))
    assert [i['aweme_id'] for i in output.contents] == ['first', 'next']
    assert output.contents[0]['collection_route_provenance']['account_id'] == s.calls[0]
    assert s.calls[0] == s.calls[1] != s.calls[2]
    assert output.comments[0]['comment_id'] == 'comment-first'
    rebuilt = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, wait_policy='claim_local_v1')
    assert rebuilt.read('unit', 'search', {}, partial_producer(s, failure)).contents == output.contents
    assert len(s.calls) == 3 and s.recovery.snapshot()['launches'] == 3


@pytest.mark.parametrize('failure', [EMPTY_PAGE, SEARCH_TIMEOUT])
def test_partial_merge_retains_frozen_candidate_limit(local, failure):
    s = local
    output = s.runner.read('unit', 'search', {'configuration': {'candidate_count': 1}}, partial_producer(s, failure))
    assert [i['aweme_id'] for i in output.contents] == ['first']


@pytest.mark.parametrize('failure', [EMPTY_PAGE, SEARCH_TIMEOUT])
def test_partial_artifact_tamper_blocks_reuse_without_new_collection(local, failure):
    s = local
    s.runner.read('unit', 'search', {}, partial_producer(s, failure))
    first = min(s.recovery.snapshot()['attempts'].values(), key=lambda a: a['sequence'])
    from pathlib import Path
    Path(first['read_result']['output_ref']).write_text('{}')
    with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED'):
        s.runner.read('unit', 'search', {}, partial_producer(s, failure))
    assert len(s.calls) == 3


@pytest.mark.parametrize('kind', ['empty', 'auth', 'unknown', 'network', 'detail_timeout', 'shared_timeout'])
def test_real_adapter_only_exports_known_empty_search_partial(handoff, monkeypatch, kind):
    item = handoff
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler', subprocess.Popen)
    worker = item.tmp_path / 'worker.py'
    expression = {'empty': 'EmptyOutputError()', 'auth': 'AuthenticationRejected()',
                  'unknown': "RuntimeError('uncertain')",
                  'network': "ReadFailure('NETWORK_ERROR','network','unknown')",
                  'detail_timeout': "ReadFailure('READ_TIMEOUT','search_timeout','unknown')",
                  'shared_timeout': "ReadFailure('READ_TIMEOUT','search_timeout','shared')"}[kind]
    source = worker.read_text().replace('os._exit(7 if',
        'from tools.read_result import publish, EmptyOutputError, AuthenticationRejected, ReadFailure, set_phase\n'
        + 'set_phase(' + repr('detail' if kind == 'detail_timeout' else 'search') + ')\n'
        + 'publish(' + expression + ', cleanup_complete=True)\nos._exit(7 if')
    worker.write_text(source)
    adapter = MediaCrawlerAdapter()
    monkeypatch.setattr(adapter, '_run_command_impl', lambda **kw: item.run(save_root=kw['save_root']))
    with bind_read_operation(operation_token='intent', attempt_id='attempt', payload_hash='hash',
            account_id=item.bundle.snapshot.account_id, phase='search') as operation:
        with pytest.raises(CrawlerReadError) as caught:
            adapter._run_command(save_root=item.tmp_path/'published', platform='dy')
        partial = getattr(caught.value, 'partial_output', None)
        if kind == 'empty':
            assert [row['aweme_id'] for row in partial.contents] == ['output-one']
        else:
            assert partial is None
        assert operation.receipt is None
        assert item.bundle.close()
        operation.confirm_safe_end()
        assert operation.receipt['kind'] == {'empty':'empty_output','auth':'auth_invalid','unknown':'unknown_result',
                                             'network':'network','detail_timeout':'search_timeout','shared_timeout':'search_timeout'}[kind]


@pytest.mark.parametrize('failure', [('verification', 'account', 'ACCOUNT_VERIFY'), ('search_timeout', 'unknown', 'READ_TIMEOUT'),
    ('network', 'shared', 'PROXY_TRANSPORT_FAILED'), ('network', 'shared', 'PROXY_CONNECTION_REFUSED')])
@pytest.mark.parametrize('marker', ['exact', 'foreign', 'missing', 'broken', 'missing_content', 'load_error'])
def test_verification_partial_requires_exact_completed_page_evidence(handoff, monkeypatch, marker, failure):
    item = handoff
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler', subprocess.Popen)
    worker = item.tmp_path/'worker.py'
    evidence = r"""
from tools.read_result import publish, ReadFailure, IDENTITY_ENV, set_phase
set_phase('search')
identity=json.loads(os.environ[IDENTITY_ENV])
if MARKER=='foreign': identity['attempt_id']='another-attempt'
if MARKER!='missing':
    status=root/'douyin/collection_status';status.mkdir()
    record=dict(stage='search',status='complete',content_id='output-one',read_identity=identity)
    if MARKER=='missing_content':record['content_id']='missing-row'
    (status/'search-proof.json').write_text('{}' if MARKER=='broken' else json.dumps(record))
# This unconfirmed row must never be promoted with the completed page.
with (root/'douyin/jsonl/search_contents_fixture.jsonl').open('a') as f:
    f.write('\n'+json.dumps({'aweme_id':'unfinished'}))
publish(ReadFailure(FAILURE_CODE,FAILURE_KIND,FAILURE_SCOPE),cleanup_complete=True)
""".replace('MARKER',repr(marker)).replace('FAILURE_KIND', repr(failure[0])).replace('FAILURE_SCOPE', repr(failure[1])).replace('FAILURE_CODE', repr(failure[2]))
    worker.write_text(worker.read_text().replace('os._exit(7 if', evidence+'\nos._exit(7 if'))
    adapter=MediaCrawlerAdapter()
    monkeypatch.setattr(adapter,'_run_command_impl',lambda **kw:item.run(save_root=kw['save_root']))
    if marker == 'load_error':
        def unreadable(*args):raise OSError('offline unreadable output')
        monkeypatch.setattr(adapter, '_load_platform_output', unreadable)
    with bind_read_operation(operation_token='intent',attempt_id='attempt',payload_hash='hash',
            account_id=item.bundle.snapshot.account_id,phase='search') as operation:
        with pytest.raises(CrawlerReadError) as caught:
            adapter._run_command(save_root=item.tmp_path/'published',platform='dy')
        if marker in {'broken', 'missing_content', 'load_error'}:
            assert caught.value.partial_output_unknown
        else:
            assert [i['aweme_id'] for i in caught.value.partial_output.contents] == (['output-one'] if marker=='exact' else [])
        assert operation.receipt is None
        assert item.bundle.close()
        operation.confirm_safe_end()
        assert operation.receipt['kind']==failure[0]


@pytest.mark.parametrize('failure', [('verification','account','search','ACCOUNT_VERIFY'), SEARCH_TIMEOUT])
def test_unreadable_verification_partial_blocks_new_read(local, failure):
    s=local
    call=producer(s,[failure,SUCCESS])
    def read(*args):
        try:return call(*args)
        except CrawlerReadError as error:
            error.partial_output_unknown=True
            raise
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('unit','search',{},read)
    assert caught.value.reason=='delivery_pending_original_account'
    assert len(s.calls)==1
    state=s.recovery.snapshot()
    assert next(iter(state['attempts'].values()))['status']!='settled'
    with pytest.raises((RecoveryDeferred, CrawlerVerificationError)):s.runner.read('unit','search',{},read)
    assert len(s.calls)==1
