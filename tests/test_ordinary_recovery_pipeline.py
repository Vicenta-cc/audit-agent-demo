"""Ordinary business integration with real recovery ledger/pool and private typed READs."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from backend.audit_agent import pipeline as module
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.crawler_adapter import CrawlOutput, CrawlerCollectionIncompleteError, CrawlerVerificationError
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.ordinary_recovery_progress import OrdinaryRecoveryProgress
from backend.audit_agent.triage import CandidateScore


@pytest.fixture
def business(setup, tmp_path, monkeypatch):
    s = setup
    s.events, s.scoring, s.deliveries, s.refs = [], [], [], []
    s.search_failures, s.detail_failures, s.empty = [], [], False
    s.unknown_receipt, s.close_unknown, s.callback_fail = False, False, False
    contract = dict(terms=['词A'], mode='select', per_keyword=1, candidate_count=10,
        candidate_comments=0, detail_comments=2, collect_comments=True, collect_media=True,
        get_sub_comment=False, max_items_per_minute=5, search_sort='general', library_ids=[],
        lexicon_category='', prompt_profile_snapshot={}, official_verify_patterns=[], scoring_settings={})
    s.progress = OrdinaryRecoveryProgress((tmp_path/'progress').resolve(), 'run', 'job', s.health, contract)
    s.contract = contract
    @contextmanager
    def route(account_id):
        s.events.append(('open', account_id))
        with s.route(account_id) as value:
            yield value
        if s.close_unknown:
            raise RuntimeError('close outcome unknown')
        s.events.append(('close', account_id))
    s.runner.route_factory = route

    class Crawler:
        def read(self, phase, kwargs, key='one'):
            account = kwargs['account_id']
            word = kwargs.get('keyword', kwargs.get('source_keyword'))
            s.calls.append((phase, account, word))
            s.events.append(('read', account))
            operation = current_read_operation()
            assert operation.identity.account_id == account
            assert kwargs['route_context'].snapshot.operation_id == 'route-' + account
            operation.environment(account)
            failures = s.search_failures if phase == 'search' else s.detail_failures
            kind = failures.pop(0) if failures else 'empty'
            if not s.unknown_receipt:
                record = dict(version=1, identity=asdict(operation.identity),
                    status='success' if kind == 'empty' else 'failed', kind=kind,
                    scope='unknown' if kind in {'empty', 'search_timeout'} else 'account',
                    code={'empty':'READ_COMPLETE', 'auth_invalid':'ACCOUNT_AUTH_INVALID',
                          'empty_output':'COLLECTION_EMPTY_OUTPUT',
                          'search_timeout':'READ_TIMEOUT',
                          'verification':'PLATFORM_VERIFICATION_REQUIRED'}[kind],
                    cleanup_complete=True, producer_phase=phase, internal_startup_retries=0, effect='read')
                os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            if s.unknown_receipt:
                raise RuntimeError('missing terminal receipt')
            if kind != 'empty':
                error = CrawlerReadError(operation)
                if (kind == 'empty_output' or (kind == 'verification' and getattr(s, 'verification_partial', False))) and phase == 'search':
                    error.partial_output = CrawlOutput('dy', [{'aweme_id':'partial',
                        'source_keyword':word, 'collection_route_provenance':{'account_id':account}}],
                        [], Path(kwargs['save_root']))
                raise error
            contents = [] if s.empty else [{'aweme_id':key, 'desc':'candidate' if phase=='search' else 'full',
                                           'source_keyword':word}]
            comments = [] if phase == 'search' or not contents else [{'comment_id':'c1', 'aweme_id':key, 'content':'evidence'}]
            return CrawlOutput('dy', contents, comments, Path(kwargs['save_root']))
        def run_search(self, **kwargs):
            return self.read('search', kwargs)
        def run_detail(self, platform, key, **kwargs):
            assert kwargs['stream_items'] is False and kwargs['content_callback'] is None
            return self.read('detail', kwargs, key)

    class Engine:
        def terms_for(self, ids):return []
        def score(self, key, rank, *args, **kwargs):
            s.scoring.append(key)
            return CandidateScore(key, rank, 300, 'high', 'known test candidate')
    class Ingestion:
        db_path = tmp_path/'unused-ingestion.db'
        def analyzed_content_keys(self, platform, keys):
            return {r['content_key'] for r in s.refs if r['analyze_status']=='completed'} & set(keys)
        def validated_refs_for_task(self, task):return list(s.refs)
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id, p.crawler, p.ingestion, p._triage_engine = 'job', Crawler(), Ingestion(), Engine()
    p._execution_health = s.health
    def media(output, **kwargs):
        account = kwargs['route'].snapshot.operation_id.removeprefix('route-')
        assert s.events[-1] == ('read', account)
        s.events.append(('media', account))
        output.contents[0]['media_ready'] = True
        output.contents[0]['media_binding'] = kwargs['route'].snapshot.operation_id
    p._prepare_triage_delivery = media
    monkeypatch.setattr(module.job_store, 'log', lambda *args, **kwargs: None)
    s.pipeline = p
    def callback(contents, comments):
        s.deliveries.append((contents, comments))
        if s.callback_fail:
            s.callback_fail = False
            raise RuntimeError('ingestion write failed')
        for item in contents:
            if not any(r['content_key']==item['aweme_id'] for r in s.refs):
                s.refs.append(dict(content_key=item['aweme_id'], analyze_status='completed', comments=comments))
    s.invoke = lambda: p._run_triaged_search(request=SimpleNamespace(), save_root=tmp_path/'crawl',
        start_page=1, max_total_notes=1, crawler_concurrency=1, account_auth_state=None,
        crawler_account_id=s.ids[0], content_callback=callback, stream_items=True,
        stop_checker=lambda:False, started_callback=None, progress_callback=None,
        recovery_runner=s.runner, recovery_progress=s.progress, recovery_contract=s.contract)
    return s


def test_auth_a_b_c_continues_keyword_then_detail_and_resume_without_read_or_score(business):
    s=business;s.search_failures=['auth_invalid','auth_invalid']
    first=s.invoke()
    assert [phase for phase,_,_ in s.calls] == ['search','search','search','detail']
    assert s.calls[0][1] == s.ids[0]
    # Backup ordering is pool-selected (timestamps/IDs), not fixture insertion order.
    assert {account for _,account,_ in s.calls[:3]} == set(s.ids)
    assert s.calls[3][1] == s.calls[2][1]
    assert {word for _,_,word in s.calls}=={'词A'}
    assert len(first.contents)==1 and first.contents[0]['media_ready']
    assert s.progress.load_keyword(1,'词A')['completed'] and s.scoring==['one']
    second=s.invoke()
    assert second.contents==first.contents and second.comments==first.comments
    assert len(s.calls)==4 and s.scoring==['one'] and len(s.deliveries)==1
    assert s.recovery.snapshot()['auth_failures']==2


def test_extracted_detail_keeps_41163e4_work_identity_and_descriptor(business):
    s = business
    captured = []
    original = s.runner.read

    def read(work_id, phase, descriptor, *args):
        if phase == 'detail':
            captured.append((work_id, descriptor))
        return original(work_id, phase, descriptor, *args)

    s.runner.read = read
    s.invoke()
    # Literal identity generated by the pinned implementation, including its
    # default JSON Unicode escaping and separators. Do not recompute in this test.
    work_id = 'ordinary:detail:43fcaa2d946b571d5e905a8c1fe689c4debf745dd18eb6eb44faef503e5521d0'
    assert captured == [(work_id, {'keyword': '词A', 'content_key': 'one',
                                  'configuration': s.contract})]
    before = s.recovery.snapshot()
    s.invoke()
    assert s.recovery.snapshot() == before
    assert len(s.calls) == 2 and len(s.deliveries) == 1


@pytest.fixture
def creator_business(business, tmp_path):
    s = business
    s.contract = dict(creator_id='MS4wLjABfixture', creator_url='https://www.douyin.com/user/MS4wLjABfixture',
        max_total_notes=3, page_limit=4, no_progress_page_limit=3, detail_comments=2,
        collect_comments=True, collect_media=True, get_sub_comment=False, crawler_concurrency=1,
        max_items_per_minute=5)
    s.page_failures, s.checkpoint, s.committed = [], {}, set()
    s.pages = {'': dict(version=1, creator_id=s.contract['creator_id'], cursor='',
                        next_cursor='', exhausted=True, ids=['1', '2', '3'])}
    s.fail_delivery, s.commit_then_fail, s.stopped = '', False, False
    s.delivered_ids, s.commits = [], []

    def page(**kwargs):
        account, cursor = kwargs['account_id'], kwargs['resume_cursor']
        assert not kwargs['collect_comments'] and not kwargs['collect_media']
        assert not kwargs['stream_items'] and kwargs['content_callback'] is None
        s.calls.append(('creator', account, cursor))
        s.events.append(('read', account))
        op = current_read_operation()
        assert op.identity.phase == 'creator'
        op.environment(account)
        kind = s.page_failures.pop(0) if s.page_failures else 'empty'
        os.write(op.pass_fds[0], json.dumps(dict(version=1, identity=asdict(op.identity),
            status='success' if kind == 'empty' else 'failed', kind=kind, scope='unknown',
            code='READ_COMPLETE' if kind == 'empty' else 'COLLECTION_EMPTY_OUTPUT',
            cleanup_complete=True, producer_phase='creator', internal_startup_retries=0, effect='read')).encode())
        op.capture_after_drain()
        op._adapter_returned = True
        if kind != 'empty':
            raise CrawlerReadError(op)
        return CrawlOutput('dy', [], [], kwargs['save_root'], creator_page=dict(s.pages[cursor]),
                           creators=[dict(user_id=s.contract['creator_id'], nickname='fixture')] if not cursor else [])

    def refresh():
        s.committed.clear()
        s.committed.update(ref['content_key'] for ref in s.refs)

    def deliver(contents, comments):
        assert current_read_operation() is None
        key = contents[0]['aweme_id']
        if key == s.fail_delivery and not s.commit_then_fail:
            s.fail_delivery = ''
            raise RuntimeError('delivery interrupted before commit')
        if not any(ref['content_key'] == key for ref in s.refs):
            s.refs.append(dict(content_key=key, analyze_status='completed'))
            s.delivered_ids.append(key)
        if key == s.fail_delivery:
            s.fail_delivery = ''
            raise RuntimeError('commit succeeded but acknowledgement lost')

    def commit(cursor, exhausted):
        assert current_read_operation() is None
        s.commits.append((cursor, exhausted))
        s.checkpoint.update(cursor=cursor, exhausted=exhausted)

    s.pipeline.crawler.run_creator = page
    s.invoke_creator = lambda: s.pipeline._run_creator_with_recovery(
        save_root=tmp_path/'creator', recovery_runner=s.runner, recovery_contract=s.contract,
        committed_ids=s.committed, checkpoint=dict(s.checkpoint), target=s.contract['max_total_notes'],
        commit_page=commit, content_callback=deliver, refresh_committed=refresh,
        stop_checker=lambda: s.stopped)
    return s


def test_creator_empty_profile_rotates_after_bounded_retry_and_reuses_details(creator_business):
    s = creator_business
    s.page_failures = ['empty_output', 'empty_output']
    output = s.invoke_creator()
    assert output.creators == [dict(user_id=s.contract['creator_id'], nickname='fixture')]
    pages = [call for call in s.calls if call[0] == 'creator']
    assert len(pages) == 3 and pages[0][1] == pages[1][1] != pages[2][1]
    assert s.delivered_ids == ['1', '2', '3'] and s.commits == [('', True)]
    assert len([call for call in s.calls if call[0] == 'detail']) == 3
    # Every account handoff follows completion of the preceding Route.
    for index, event in enumerate(s.events):
        if event[0] == 'open' and index:
            assert s.events[index - 1][0] == 'close'
    before = s.recovery.snapshot()
    s.invoke_creator()
    assert s.recovery.snapshot() == before and len(s.calls) == 6


@pytest.mark.parametrize('after_commit', [False, True])
def test_creator_midpage_delivery_restart_never_recollects_or_reingests(creator_business, after_commit):
    s = creator_business
    s.fail_delivery, s.commit_then_fail = '2', after_commit
    with pytest.raises(RecoveryDeferred) as pending:
        s.invoke_creator()
    assert pending.value.reason == 'creator_delivery_reconciliation_required'
    assert not s.commits
    assert len(s.calls) == 3  # page plus details 1 and 2
    # A new invocation reconstructs progress from durable membership, not RAM.
    s.committed.clear()
    output = s.invoke_creator()
    assert len(s.calls) == 4 and s.delivered_ids == ['1', '2', '3']
    assert output.creators[0]['nickname'] == 'fixture'
    assert s.commits == [('', True)]


def test_creator_valid_empty_last_page_is_success_without_rotation(creator_business):
    s = creator_business
    s.pages['']['ids'] = []
    s.invoke_creator()
    assert len(s.calls) == 1 and not s.delivered_ids
    assert s.commits == [('', True)]
    attempt, = s.recovery.snapshot()['attempts'].values()
    assert attempt['read_result'].get('empty_output') is not True


def test_creator_detail_failure_uses_shared_rotation_without_rereading_page(creator_business):
    s = creator_business
    s.detail_failures = ['empty', 'empty_output', 'empty_output']
    s.invoke_creator()
    assert len([c for c in s.calls if c[0] == 'creator']) == 1
    assert len([c for c in s.calls if c[0] == 'detail']) == 5
    assert s.delivered_ids == ['1', '2', '3'] and s.commits == [('', True)]


def test_creator_empty_pool_exhaustion_does_not_refill_on_resume(creator_business):
    s = creator_business
    s.page_failures = ['empty_output'] * 20
    with pytest.raises(RecoveryDeferred):
        s.invoke_creator()
    before = len(s.calls)
    assert before == 6 and len({c[1] for c in s.calls}) == 3
    with pytest.raises(RecoveryDeferred):
        s.invoke_creator()
    assert len(s.calls) == before and not s.commits and not s.delivered_ids


def test_creator_stop_does_not_start_read(creator_business):
    s = creator_business
    s.stopped = True
    with pytest.raises(module.CollectionRouteError):
        s.invoke_creator()
    assert not s.calls and not s.commits


def test_creator_no_progress_bound_survives_resume(creator_business):
    s = creator_business
    s.pages = {str(i) if i else '': dict(version=1, creator_id=s.contract['creator_id'],
        cursor=str(i) if i else '', next_cursor=str(i+1), exhausted=False, ids=[]) for i in range(4)}
    with pytest.raises(CrawlerCollectionIncompleteError, match='分页未取得新作品'):
        s.invoke_creator()
    assert len(s.calls) == 3 and s.checkpoint['cursor'] == '2'
    with pytest.raises(CrawlerCollectionIncompleteError, match='分页未取得新作品'):
        s.invoke_creator()
    assert len(s.calls) == 3  # no fresh page or reset of the no-progress count


def test_creator_quota_inside_page_keeps_cursor_and_never_fetches_extra_details(creator_business):
    s = creator_business
    s.contract['max_total_notes'] = 2
    s.invoke_creator()
    assert s.delivered_ids == ['1', '2'] and not s.commits
    before = s.recovery.snapshot()
    s.invoke_creator()
    assert s.recovery.snapshot() == before


def test_creator_later_page_empty_retry_keeps_committed_prefix(creator_business):
    s = creator_business
    s.pages[''].update(ids=['1'], next_cursor='next', exhausted=False)
    s.pages['next'] = dict(s.pages[''], cursor='next', next_cursor='', exhausted=True, ids=['2', '3'])
    s.page_failures = ['empty', 'empty_output', 'empty_output']
    output = s.invoke_creator()
    assert [c[2] for c in s.calls if c[0] == 'creator'] == ['', 'next', 'next', 'next']
    assert len([c for c in s.calls if c[0] == 'detail']) == 3
    assert s.delivered_ids == ['1', '2', '3']
    assert s.commits == [('next', False), ('', True)]
    assert output.creators[0]['nickname'] == 'fixture'


def test_creator_page_budget_survives_restart(creator_business):
    s = creator_business
    s.contract['page_limit'] = 1
    s.pages[''].update(ids=['1'], next_cursor='next', exhausted=False)
    for _ in range(2):
        with pytest.raises(CrawlerCollectionIncompleteError, match='分页预算'):
            s.invoke_creator()
    assert len(s.calls) == 2 and s.delivered_ids == ['1']
    assert s.checkpoint == dict(cursor='next', exhausted=False)


def test_single_post_without_recovery_authority_never_enters_search_or_account_loop(tmp_path, monkeypatch):
    from backend.audit_agent.job_store import JobStore
    jobs = JobStore(tmp_path / 'jobs.sqlite3')
    jobs.create(job_id='blocked-detail', platform='dy', crawl_mode='detail')
    monkeypatch.setattr(module, 'job_store', jobs)
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'blocked-detail'
    p.crawler = SimpleNamespace()  # No collection method may be reached.
    request = SimpleNamespace(platform='dy', crawl_mode='detail', run_crawler=True)
    with pytest.raises(RecoveryDeferred) as error:
        p.run(request)
    assert error.value.reason == 'single_post_recovery_not_enabled'
    assert jobs.get(p.job_id)['control']['collection_recovery_reason'] == error.value.reason


def test_empty_recovers_with_bounded_rotation_without_completing_keyword(business):
    s = business
    s.empty = True
    with pytest.raises(RecoveryDeferred):
        s.invoke()
    state = s.progress.load_keyword(1, '词A')
    assert state is None  # No successful search was delivered or marked complete.
    assert len(s.calls) == 6 and len({account for _, account, _ in s.calls}) == 3
    assert not s.scoring and not s.deliveries
    before = len(s.calls)
    with pytest.raises(RecoveryDeferred):
        s.invoke()
    assert len(s.calls) == before
    assert s.recovery.snapshot()['auth_failures'] == 0


def test_callback_failure_replays_verified_detail_artifact_without_read_or_rescore(business):
    s=business;s.callback_fail=True
    with pytest.raises(CrawlerCollectionIncompleteError):s.invoke()
    state=s.progress.load_keyword(1,'词A')
    assert not state['completed'] and state['failed_picks']==set() and state['scored']==1
    assert len(s.calls)==2 and len(s.deliveries)==1
    result=s.invoke()
    assert result.contents[0]['media_ready'] and result.comments[0]['content']=='evidence'
    assert len(s.calls)==2 and s.scoring==['one'] and len(s.deliveries)==2
    assert s.progress.load_keyword(1,'词A')['completed']


def test_media_precedes_route_close_and_final_artifact_retains_account_binding(business):
    s=business;s.invoke()
    account=s.calls[-1][1]
    assert s.events[-3:]==[('read',account),('media',account),('close',account)]
    detail=next(a for a in s.recovery.snapshot()['attempts'].values() if a['phase']=='detail')
    record=json.loads(Path(detail['read_result']['output_ref']).read_text())
    assert record['account_id']==account and record['route_id']=='route-'+account
    assert record['output']['contents'][0]['media_binding']==record['route_id']
    assert record['output']['contents'][0]['media_ready']
    assert not record['delivery_pending']


@pytest.mark.parametrize('phase', ['search', 'detail'])
def test_verification_a_b_c_preserves_keyword_and_completed_delivery(business, phase):
    s = business
    setattr(s, phase + '_failures', ['verification', 'verification'])
    output = s.invoke()
    assert len(output.contents) == 1
    assert len(s.calls) == 4
    failures = [a for a in s.recovery.snapshot()['attempts'].values()
                if a['read_result']['receipt']['kind'] == 'verification']
    assert len(failures) == 2 and all(a['status'] == 'settled' for a in failures)
    assert all(s.accounts.get(a['account_id'])['pause_reason'] == 'ACCOUNT_CHALLENGE' for a in failures)
    assert s.scoring == ['one'] and len(s.deliveries) == 1
    assert s.progress.load_keyword(1, '词A')['completed']
    assert s.invoke().contents == output.contents
    assert len(s.calls) == 4


@pytest.mark.parametrize('unknown',['receipt','close'])
def test_unknown_original_operation_blocks_second_invocation_without_read(business,unknown):
    s=business
    s.unknown_receipt=unknown=='receipt';s.close_unknown=unknown=='close'
    for _ in range(2):
        with pytest.raises(RecoveryDeferred):s.invoke()
    assert len(s.calls)==1 and not s.scoring and not s.deliveries
    assert s.progress.load_keyword(1,'词A') is None
    assert next(iter(s.recovery.snapshot()['attempts'].values()))['status']=='pending'


def test_corrupted_completed_detail_never_reenters_delivery_or_platform_read(business):
    s=business;s.callback_fail=True
    with pytest.raises(CrawlerCollectionIncompleteError):s.invoke()
    detail=next(a for a in s.recovery.snapshot()['attempts'].values() if a['phase']=='detail')
    Path(detail['read_result']['output_ref']).write_text('{}')
    with pytest.raises(RecoveryDeferred) as stopped:s.invoke()
    assert stopped.value.reason=='output_reconciliation_required'
    assert len(s.calls)==2 and s.scoring==['one'] and len(s.deliveries)==1


@pytest.mark.parametrize('live_mode',['select','off'])
@pytest.mark.parametrize('verification', [False, True])
def test_full_run_marked_admission_uses_recovery_factory_without_preleasing(setup, tmp_path, monkeypatch, live_mode, verification):
    from tests.test_triage_account_rotation import _run_pipeline, RotationCrawler
    from backend.audit_agent import ordinary_collection_recovery as factory_module
    from backend.task_admission.execution import execution_context
    s=setup
    s.health.checkpoint_once = lambda **kw: s.health.checkpoint()
    from backend.audit_agent.job_store import JobStore
    original_update = JobStore.update
    completions = []
    def atomic_completion(jobs, job_id, **fields):
        if fields.get('status') == 'completed':
            assert fields['collection_recovery']['version'] == 1
            completions.append(job_id)
        return original_update(jobs, job_id, **fields)
    monkeypatch.setattr(JobStore, 'update', atomic_completion)
    with s.admission.connect() as db:
        db.execute("UPDATE task_admissions SET job_id=?,payload_json=? WHERE task_id='run'",
                   ('job-rot', json.dumps({'platform':'dy','crawl_mode':'search','collection_recovery_protocol':1})))
    monkeypatch.setattr(module,'crawler_account_store',s.accounts)
    monkeypatch.setattr(module,'auth_state_cipher',s.pool.cipher)
    calls=[]
    runner,progress=s.runner,object()
    s.pool.job_id = "job-rot"
    contract={'start_page':3,'max_total_notes':2,'crawler_concurrency':1}
    def factory(pipeline, request, root, **kwargs):
        kwargs['check']()
        calls.append(('factory',root,kwargs))
        assert pipeline._ordinary_recovery_enabled
        assert pipeline._execution_health is s.health
        runner.on_verification = kwargs['on_verification']
        return runner,progress,contract
    def sweep(pipeline, **kwargs):
        calls.append(('sweep',kwargs))
        assert kwargs['recovery_runner'] is runner and kwargs['recovery_progress'] is progress
        assert kwargs['recovery_contract'] is contract
        assert kwargs['start_page']==3 and kwargs['max_total_notes']==2
        if verification:
            from tests.test_collection_recovery_runner import producer, SUCCESS
            runner.read('keyword', 'search', {}, producer(s, [
                ('verification', 'unknown', 'search', 'HTTP_403'),
                ('verification', 'account', 'search', 'PLATFORM_VERIFICATION_REQUIRED'), SUCCESS]))
        pipeline.triage_found_nothing=True
        return CrawlOutput('dy',[],[],kwargs['save_root'])
    def rotation(*args,**kwargs):pytest.fail('marked ordinary entry must not prelease backup accounts')
    monkeypatch.setattr(factory_module,'create_ordinary_recovery',factory)
    monkeypatch.setattr(module.AuditPipeline,'_run_triaged_search',sweep)
    monkeypatch.setattr(module.AuditPipeline,'_triage_account_rotation',rotation)
    original_run=module.AuditPipeline.run
    def run(pipeline,request,*args,**kwargs):
        pipeline._execution_health=s.health
        monkeypatch.setattr(module.settings,'triage_mode',live_mode)
        return original_run(pipeline,request,*args,**kwargs)
    monkeypatch.setattr(module.AuditPipeline,'run',run)
    with execution_context(s.admission,'run','claim'):
        job=_run_pipeline(SimpleNamespace(tmp=tmp_path),monkeypatch,RotationCrawler(),s.accounts.get(s.ids[0]),
            auto_analyze=True, analyze_limit=2, max_total_notes=2, collect_media=False)
    assert [call[0] for call in calls]==['factory','sweep'], job.get('error')
    assert calls[0][1]==calls[1][1]['save_root']
    assert calls[0][1].name=='crawler'
    assert calls[0][2]['preferred_id']==s.ids[0]
    if verification:
        assert len(set(s.calls)) == 3 and s.recovery.snapshot()['launches'] == 3
    assert job['status']=='completed' and job['control']['no_suspicious_content'] is True
    assert completions == ['job-rot']
    assert job['control']['collection_recovery']['version'] == 1
    assert s.recovery.snapshot()['launches'] == (3 if verification else 0)


def test_candidate_write_and_collected_marker_hold_claim_against_independent_process(business, monkeypatch):
    import subprocess
    import sys
    s=business
    observed=[]
    contender='''import sqlite3,sys
with sqlite3.connect(sys.argv[1],timeout=0) as db:
 try:db.execute('BEGIN IMMEDIATE')
 except sqlite3.OperationalError as error:
  assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
 else:raise AssertionError('candidate publisher did not hold execution claim lock')
'''
    for name in ('write_candidates_file','mark_candidates_collected'):
        original=getattr(module,name)
        def guarded(*args,_name=name,_original=original,**kwargs):
            result=subprocess.run([sys.executable,'-c',contender,str(s.health.store.db_path)],
                capture_output=True,text=True,timeout=5)
            assert result.returncode==0,result.stderr
            observed.append(_name)
            return _original(*args,**kwargs)
        monkeypatch.setattr(module,name,guarded)
    assert s.invoke().contents
    assert observed==['write_candidates_file','mark_candidates_collected']


def test_claim_replaced_after_score_journal_blocks_candidate_publication(business, monkeypatch):
    import sqlite3
    from backend.investigation_creation.errors import LeaseLostError
    s=business
    save=s.progress.save_keyword
    saved=[]
    def replace_after_save(*args,**kwargs):
        result=save(*args,**kwargs)
        saved.append(True)
        with sqlite3.connect(s.health.store.db_path,timeout=0) as db:
            db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id='run'")
        return result
    publications=[]
    original=module.write_candidates_file
    def writer(*args,**kwargs):
        publications.append(True)
        return original(*args,**kwargs)
    monkeypatch.setattr(s.progress,'save_keyword',replace_after_save)
    monkeypatch.setattr(module,'write_candidates_file',writer)
    with pytest.raises(LeaseLostError):s.invoke()
    assert saved==[True] and publications==[]
    assert len(s.calls)==1 and s.calls[0][0]=='search'
    assert s.scoring==['one'] and not s.deliveries
    persisted=json.loads((s.progress.root/'keyword-1.json').read_text())
    assert persisted['state']['scored']==1 and not persisted['state']['completed']


@pytest.mark.parametrize('failure', ['empty_output', 'verification'])
def test_partial_page_recovery_reaches_ordinary_scoring_delivery_and_resume(business, failure):
    s = business
    s.search_failures = [failure, failure] if failure == 'empty_output' else [failure]
    s.verification_partial = failure == 'verification'
    original_score = s.pipeline._triage_engine.score
    def score(key, rank, *args, **kwargs):
        original_score(key, rank, *args, **kwargs)
        return CandidateScore(key, rank, 400 if key == 'partial' else 300, 'high', 'known test candidate')
    s.pipeline._triage_engine.score = score
    output = s.invoke()
    assert s.scoring == ['partial', 'one']
    search_accounts = [account for phase, account, _ in s.calls if phase == 'search']
    if failure == 'empty_output':
        assert search_accounts[0] == search_accounts[1] != search_accounts[2]
    else:
        assert len(search_accounts) == 2 and search_accounts[0] != search_accounts[1]
    assert output.contents[0]['aweme_id'] == 'partial'
    assert s.progress.load_keyword(1, '词A')['completed']
    before = len(s.calls)
    assert s.invoke().contents == output.contents
    assert len(s.calls) == before and len(s.deliveries) == 1


def test_empty_whole_search_retries_a_b_then_c_before_business_completion(business):
    s = business
    original = s.pipeline.crawler.run_search
    def read(**kwargs):
        s.empty = len([call for call in s.calls if call[0] == 'search']) < 4
        return original(**kwargs)
    s.pipeline.crawler.run_search = read
    output = s.invoke()
    accounts = [account for phase, account, _ in s.calls if phase == 'search']
    assert len(accounts) == 5 and accounts[0] == accounts[1] and accounts[2] == accounts[3]
    assert len(set(accounts)) == 3 and output.contents
    assert s.scoring == ['one'] and len(s.deliveries) == 1
