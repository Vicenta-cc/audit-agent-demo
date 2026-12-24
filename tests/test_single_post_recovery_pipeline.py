"""Offline single-post entry: real confirmation, admission, Worker, factory and READ ledger."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.audit_agent import pipeline as pipeline_module
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.ingestion import AuditResultStore, IngestionStore
from backend.investigation_creation.contracts import InvestigationTaskParameters
from backend.investigation_creation.worker import InvestigationWorker, _LeaseHeartbeat
from backend.task_admission.execution import execution_context
from backend.task_admission.store import AdmissionStore
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_single_post_freezing import freeze_stack, detail_draft, A
from test_temporary_ruleset_execution import adapter, command
from test_unified_draft_configuration import P
from test_on_demand_accounts import pool_setup


@pytest.fixture
def single_post(freeze_stack, pool_setup, content, tmp_path, monkeypatch):
    stack, pool = freeze_stack, pool_setup
    monkeypatch.setattr('backend.audit_agent.crawler_route.issue_route_execution', lambda route: None)
    accounts = stack['app_service'].resource_service.crawler_account_store
    user = pool.auth.create_user(username='single-post-owner', password='offline test password', activation_mode='created_at')
    with pool.auth._connect() as db:
        db.execute('UPDATE app_users SET id=? WHERE id=?', (P.id, user['id']))
    ids = [account['id'] for account in accounts.available_accounts('dy')]
    for name in ('backup-B', 'backup-C'):
        ids.append(accounts.create(platform='dy', display_name=name)['id'])
    for ident in ids:
        accounts.save_douyin_auth_state(ident, pool.pool.cipher.encrypt({'cookies': []}), 'identity-' + ident)
        with accounts._connect() as db:
            db.execute("UPDATE crawler_accounts SET profile_engine='camoufox',profile_generation=?,auth_source_generation=? WHERE id=?",
                       ('gen-' + ident, 'gen-' + ident, ident))
        pool.auth.register_crawler_account(ident, P.id)
    store = stack['creation_store']
    store.admission = AdmissionStore(store.db_path, auth_db=pool.auth.db_path, account_db=accounts.db_path, enabled=True)
    stack['app_service'].resource_service.task_settings.save(
        InvestigationTaskParameters(collect_media=False, crawler_account_id=ids[0]), 0)
    for name, value in dict(crawler_safety_enabled=True, crawler_proxy_enabled=False,
            crawler_direct_degrade_enabled=False, crawler_proxy_trial_id='', crawler_proxy_default_id='',
            crawler_proxy_pool_ids=()).items():
        monkeypatch.setattr(pipeline_module.settings, name, value)
    monkeypatch.setattr(pipeline_module.settings, 'triage_mode', 'off')
    monkeypatch.setattr(pipeline_module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(pipeline_module, 'crawler_account_store', accounts)
    monkeypatch.setattr(pipeline_module, 'auth_state_cipher', pool.pool.cipher)
    import backend.audit_agent.auth_state_cipher as cipher_module
    monkeypatch.setattr(cipher_module, 'auth_state_cipher', pool.pool.cipher)
    state = SimpleNamespace(stack=stack, store=store, ids=ids, calls=[], pipelines=[], failures=[], replace_claim=False,
        mode='detail', page_calls=[], page_failures=[], pages={})

    class Crawler:
        account_store = accounts
        media_crawler_dir = Path(os.environ['MEDIACRAWLER_DIR'])

        def run_search(self, **kwargs):
            pytest.fail('single-post entry must never search, including triage_mode=off')

        def run_creator(self, platform, creator_id, **kwargs):
            assert state.mode == 'creator'
            assert creator_id == CREATOR_URL
            assert kwargs['stream_items'] is False and kwargs['content_callback'] is None
            assert kwargs['collect_comments'] is False and kwargs['collect_media'] is False
            operation = current_read_operation()
            account, cursor = kwargs['account_id'], kwargs['resume_cursor']
            assert operation.identity.phase == 'creator'
            assert operation.identity.account_id == account
            state.page_calls.append((cursor, account))
            operation.environment(account)
            kind = state.page_failures.pop(0) if state.page_failures else 'empty'
            record = dict(version=1, identity=asdict(operation.identity),
                status='success' if kind == 'empty' else 'failed', kind=kind, scope='unknown',
                code='READ_COMPLETE' if kind == 'empty' else 'COLLECTION_EMPTY_OUTPUT',
                cleanup_complete=True, producer_phase='creator', internal_startup_retries=0, effect='read')
            os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            if kind != 'empty':
                raise CrawlerReadError(operation)
            return CrawlOutput(platform, [], [], Path(kwargs['save_root']), creator_page=state.pages[cursor])

        def run_detail(self, platform, key, **kwargs):
            if state.mode == 'detail':
                assert key == A.rsplit('/', 1)[-1]
            assert kwargs['source_keyword'] == ''
            assert kwargs['stream_items'] is False and kwargs['content_callback'] is None
            operation = current_read_operation()
            account = kwargs['account_id']
            assert operation.identity.account_id == account
            state.calls.append(account)
            operation.environment(account)
            kind = state.failures.pop(0) if state.failures else 'empty'
            record = dict(version=1, identity=asdict(operation.identity), status='success' if kind == 'empty' else 'failed',
                kind=kind, scope='account' if kind == 'auth_invalid' else 'unknown',
                code={'empty': 'READ_COMPLETE', 'auth_invalid': 'ACCOUNT_AUTH_INVALID', 'empty_output': 'COLLECTION_EMPTY_OUTPUT'}[kind],
                cleanup_complete=True, producer_phase='detail', internal_startup_retries=0, effect='read')
            os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            if kind != 'empty':
                raise CrawlerReadError(operation)
            if state.replace_claim:
                with store._connect() as db:
                    db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id=?", (state.run.id,))
            item = dict(aweme_id=key, desc='offline target video', source_keyword='', aweme_type=0,
                        video_download_url='https://example.invalid/video.mp4')
            if kwargs.get('status_callback'):
                kwargs['status_callback']('评论采集中：本次已采集 1 条评论')
            return CrawlOutput(platform, [item], [dict(comment_id='c1', aweme_id=key, content='evidence')], Path(kwargs['save_root']))

    @contextmanager
    def route(account_id):
        yield SimpleNamespace(snapshot=SimpleNamespace(operation_id='route-' + account_id,
            observed_exit_ip='192.0.2.1', exit_generation=1))

    ingestion = IngestionStore(tmp_path / 'ingestion.sqlite3')
    def pipeline_factory(job_id):
        pipeline = pipeline_module.AuditPipeline.__new__(pipeline_module.AuditPipeline)
        pipeline.job_id, pipeline.crawler, pipeline.ingestion = job_id, Crawler(), ingestion
        pipeline.audit_results = AuditResultStore(ingestion.db_path)
        pipeline.qwen = SimpleNamespace(provider_failure='')
        pipeline.prompt_profile_snapshot, pipeline.rule_snapshot = {}, {}
        pipeline.audit_config_revision_id, pipeline.authoritative_m3 = '', False
        pipeline._recovery_route_operation = route
        state.pipelines.append(pipeline)
        return pipeline
    execution = adapter(stack, pipeline_factory=pipeline_factory)
    monkeypatch.setattr(pipeline_module, 'job_store', execution.job_store)
    state.execution, state.ingestion = execution, ingestion

    def confirm(formal=False, *, creator=False, queued_only=False):
        if creator:
            from test_single_post_target_flow import setup, turn, saved
            state.mode = 'creator'
            session, args = setup(stack, content, formal)
            args.pop('post_url')
            args.pop('post_source_quote')
            args['creator_url'] = CREATOR_URL
            result = turn(stack, session, '调查这个博主主页 ' + CREATOR_URL, args)
            draft = saved(stack, result['turn'].public_artifact['draft']['id'])
        else:
            _, draft = detail_draft(stack, content, formal)
        preview = stack['app_service'].get_confirmation_preview(draft.id, principal=P)
        assert preview.can_confirm, preview.blockers
        queued = stack['app_service'].confirm_and_queue(command(draft).model_copy(update={
            'expected_task_settings_revision': preview.task_settings_revision}), principal=P)
        job = execution.ensure_job(queued)
        if queued_only:
            state.run, state.job = queued, job
            execution.job_store.update_control(job, analysis_paused=True)
            return state
        run = store.claim_next('single-post-worker')
        store.admission.start(run.id, run.claim_token)
        store.bind_job(run.id, run.claim_token, job)
        state.run, state.job = store.get_run_for_worker(run.id), job
        payload = json.loads(store.admission.for_task(run.id)['payload_json'])
        assert payload['collection_recovery_protocol'] == 1 and payload['crawl_mode'] == state.mode
        if creator:
            assert payload['creator_url'] == CREATOR_URL and not payload.get('post_url')
        else:
            assert payload['post_url'] == A
        execution.job_store.update_control(job, analysis_paused=True)
        state.configuration = dict(execution.verify_run_job(state.run), _authoritative_m3_contract=True)
        return state

    def invoke():
        worker = InvestigationWorker.__new__(InvestigationWorker)
        worker.store, worker.execution_adapter = store, execution
        with _LeaseHeartbeat(store, state.run.id, state.run.claim_token, interval_seconds=.05) as lease:
            with execution_context(store.admission, state.run.id, state.run.claim_token):
                worker._run_pipeline_with_recovery(state.run, state.job, state.configuration, lease)
        return execution.job_store.get(state.job)
    def summary():
        with _LeaseHeartbeat(store, state.run.id, state.run.claim_token, interval_seconds=.05):
            with execution_context(store.admission, state.run.id, state.run.claim_token):
                return execution.collection_recovery_summary(state.run)
    state.confirm, state.invoke, state.summary = confirm, invoke, summary
    state.snapshot = lambda: CollectionRecoveryStore(store.db_path, state.run.id, state.run.claim_token, local_health_check=lambda: None).snapshot()
    return state


@pytest.mark.parametrize('formal', [False, True])
def test_confirmed_detail_worker_runs_real_factory_with_triage_off(single_post, formal):
    s = single_post.confirm(formal)
    job = s.invoke()
    assert len(s.calls) == 1, job.get('error')
    assert job['crawl_status'] == 'completed', job.get('error')
    messages = [entry['message'] for entry in job['logs']]
    assert '单帖调查：准备采集指定作品，正在申请账号和采集资源' in messages
    assert '等待 MediaCrawler 爬取锁：dy' not in messages
    assert '评论采集中：本次已采集 1 条评论' in messages
    assert any('证据校验完成' in text for text in messages)
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1
    state = s.snapshot()
    assert state['plan']['work_units'] == 1 and state['launches'] == 1
    assert all(attempt['phase'] == 'detail' for attempt in state['attempts'].values())
    assert s.pipelines[-1]._collection_recovery_runner is not None
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(state)
    assert s.snapshot() == state


@pytest.mark.parametrize('failures, expected', [(['auth_invalid', 'auth_invalid'], 3), (['empty_output'], 2)])
def test_detail_retry_uses_real_pool_and_durable_receipt(single_post, failures, expected):
    s = single_post.confirm()
    s.failures = list(failures)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == expected
    if failures[0] == 'auth_invalid':
        assert len(set(s.calls)) == 3
    else:
        assert s.calls[0] == s.calls[1]
    before = s.snapshot()
    s.invoke()
    assert len(s.calls) == expected
    assert s.snapshot() == before
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


def test_replacement_claim_reopens_completed_receipt_without_budget_refill(single_post):
    from backend.investigation_creation.store import InvestigationCreationStore
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    old_pipeline = s.pipelines[-1]
    # Simulate the persisted claim handoff; the fresh Worker must consume the
    # old completed READ, not allocate a new task or reset its frozen budget.
    with s.store._connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id=?", (s.run.id,))
        db.execute("UPDATE task_admissions SET execution_token='replacement' WHERE task_id=?", (s.run.id,))
    s.execution.creation_store = InvestigationCreationStore(s.store.db_path, account_db=s.store.admission.account_db)
    s.run = s.execution.creation_store.get_run_for_worker(s.run.id)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert s.pipelines[-1] is not old_pipeline and len(s.calls) == 1
    assert s.snapshot() == before
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


def test_lost_claim_after_read_never_delivers_to_ingestion(single_post):
    from backend.investigation_creation.errors import LeaseLostError
    s = single_post.confirm()
    s.replace_claim = True
    with pytest.raises(LeaseLostError):
        s.invoke()
    assert len(s.calls) == 1
    assert not s.ingestion.validated_refs_for_task(s.job)


def test_busy_accounts_wait_in_existing_recovery_pool(single_post, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from test_on_demand_accounts import busy
    s = single_post.confirm()
    pauses = []
    original = CollectionRecoveryRunner.wait_pause
    with busy(*s.ids) as release:
        def pause(runner, seconds):
            assert not s.calls
            pauses.append(seconds)
            release()
            original(runner, min(seconds, .01))
        monkeypatch.setattr(CollectionRecoveryRunner, 'wait_pause', pause)
        job = s.invoke()
    assert pauses and job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == 1
    state = s.snapshot()
    assert state['active_wait'] is None and state['busy_scans'] >= 1
    wait = s.pipelines[-1]._collection_recovery_runner.local_wait
    assert wait is not None and not wait.active and wait.used_ms > 0
    assert state['launches'] == 1 and state['auth_failures'] == 0


@pytest.mark.parametrize('tamper', ['contract_target', 'detail_descriptor', 'budget', 'attempt_phase'])
def test_summary_rejects_persisted_target_work_and_budget_tampering(single_post, tamper):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    state = s.snapshot()
    contract = state['works']['ordinary-contract']['descriptor']['contract']
    work = state['works']['single-post:detail:' + A.rsplit('/', 1)[-1]]
    if tamper == 'contract_target':
        contract['post_url'] = 'https://www.douyin.com/video/7713537910259250826'
    elif tamper == 'detail_descriptor':
        work['descriptor']['input']['content_key'] = '7713537910259250826'
    elif tamper == 'budget':
        # Even mutually consistent ledger/contract budgets must retain the
        # single target's frozen bound of exactly one work unit.
        state['plan']['work_units'] = contract['budget_plan']['work_units'] = 2
    else:
        next(iter(state['attempts'].values()))['phase'] = 'search'
    with s.store._connect() as db:
        db.execute('UPDATE collection_recovery_runs SET state=? WHERE run_id=?',
                   (json.dumps(state), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == state and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('formal', [False, True])
def test_analysis_resume_uses_verified_detail_without_new_reads_or_audit(single_post, formal):
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    s = single_post.confirm(formal)
    s.invoke()
    before = s.snapshot()
    previous = s.pipelines[-1]
    refs = s.ingestion.validated_refs_for_task(s.job)
    assert len(refs) == 1 and refs[0]['analyze_status'] != 'completed'
    s.configuration = dict(s.configuration, _resume_action='resume_analysis')
    job = s.invoke()
    resumed = s.pipelines[-1]
    assert resumed is not previous and resumed._ordinary_recovery_enabled
    assert resumed.authoritative_m3
    verified = resumed._m3_snapshot_validator()
    assert verified['crawl_mode'] == 'detail' and verified['post_url'] == A
    assert verified['max_total_notes'] == verified['analyze_limit'] == 1
    assert job['control']['analysis_paused'] is True
    assert job['status'] == 'analysis_paused' and job['analysis_status'] == 'paused', job.get('error')
    assert not job['items'] and not job.get('error')
    assert s.ingestion.validated_refs_for_task(s.job) == refs
    assert len(s.calls) == 1 and s.snapshot() == before
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before


def test_user_stop_blocks_reentry_then_resume_reuses_original_receipt(single_post):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    s.execution.job_store.update_control(s.job, crawl_stop_requested=True)
    s.configuration = dict(s.configuration, _resume_action='resume_crawl')
    with pytest.raises(RecoveryDeferred) as error:
        s.invoke()
    assert error.value.reason == 'user_stopped'
    assert len(s.calls) == 1 and s.snapshot() == before
    # The stop bit remains authoritative until an explicit resume clears it.
    assert s.execution.job_store.control(s.job)['crawl_stop_requested'] is True
    s.execution.job_store.update_control(s.job, crawl_stop_requested=False)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == 1 and s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


@pytest.mark.parametrize('field, value', [
    ('max_comments', 99),
    ('collect_media', True),
    ('post_url', 'https://www.douyin.com/video/7713537910259250826'),
])
def test_summary_rejects_admission_drift_without_ledger_mutation(single_post, field, value):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        assert payload[field] != value
        payload[field] = value
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == before and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('marker', ['missing', None, True, 3])
@pytest.mark.parametrize('clear_mode', [False, True])
def test_summary_requires_valid_protocol_even_when_admission_mode_missing(single_post, marker, clear_mode):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        if marker == 'missing':
            payload.pop('collection_recovery_protocol')
        else:
            payload['collection_recovery_protocol'] = marker
        if clear_mode:
            payload['crawl_mode'] = None
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == before and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('tamper', ['missing_marker', 'invalid_max_notes'])
def test_analysis_resume_cannot_downgrade_invalid_detail_admission(single_post, tamper):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    refs = s.ingestion.validated_refs_for_task(s.job)
    previous = s.pipelines[-1]
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        if tamper == 'missing_marker':
            payload.pop('collection_recovery_protocol')
        else:
            payload['max_notes'] = 2
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
    s.configuration = dict(s.configuration, _resume_action='resume_analysis')
    with pytest.raises(RecoveryDeferred) as error:
        s.invoke()
    assert error.value.reason == 'single_post_recovery_not_enabled'
    resumed = s.pipelines[-1]
    assert resumed is not previous and not resumed._ordinary_recovery_enabled
    job = s.execution.job_store.get(s.job)
    assert not job['items'] and job['analysis_status'] != 'completed'
    assert s.ingestion.validated_refs_for_task(s.job) == refs
    assert len(s.calls) == 1 and s.snapshot() == before


def test_worker_completion_cannot_skip_detail_summary_when_marker_removed(single_post):
    from backend.investigation_creation.contracts import RunStatus
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        payload.pop('collection_recovery_protocol')
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
    s.execution.job_store.update(s.job, status='completed', analysis_status='completed')
    worker = InvestigationWorker(s.store, execution_adapter=s.execution,
        report_adapter=SimpleNamespace(), session_adapter=SimpleNamespace(), heartbeat_interval_seconds=.05)
    completed = dict(status='completed', control={}, task_stats=dict(
        ingested_count=1, completed_analysis_count=1, queued_analysis_count=0, failed_analysis_count=0))
    with execution_context(s.store.admission, s.run.id, s.run.claim_token):
        result = worker._classify_job_result(s.run, s.job, job_state=completed)
    assert result.status == RunStatus.INTERRUPTED
    assert result.error_code == 'collection_recovery_recovery_summary_reconciliation_required'
    assert s.store.get_report_binding(s.run.id) is None
    assert len(s.calls) == 1 and s.snapshot() == before


CREATOR_URL = 'https://www.douyin.com/user/MS4wLjABAAAA-valid'
CREATOR_KEYS = ['7713537910259250825', '7713537910259250826']


def creator_page(cursor='', next_cursor='', ids=(), exhausted=True):
    return dict(version=1, creator_id=CREATOR_URL.rsplit('/', 1)[-1], cursor=cursor,
                next_cursor=next_cursor, exhausted=exhausted, ids=list(ids))


@pytest.mark.parametrize('failures', [0, 2, 3])
def test_creator_worker_uses_real_pool_after_profile_empty(single_post, failures):
    s = single_post.confirm(creator=True)
    s.pages = {'': creator_page(ids=CREATOR_KEYS)}
    s.page_failures = ['empty_output'] * failures
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    accounts = [account for _, account in s.page_calls]
    assert len(accounts) == failures + 1
    if failures:
        assert accounts[:3] == [accounts[0]] * 3
        if failures == 3:
            assert accounts[3] != accounts[0]
    assert len(s.calls) == len(CREATOR_KEYS)
    assert len(s.ingestion.validated_refs_for_task(s.job)) == len(CREATOR_KEYS)
    before = s.snapshot()
    assert {attempt['phase'] for attempt in before['attempts'].values()} == {'creator', 'detail'}
    assert before['launches'] == failures + 1 + len(CREATOR_KEYS)
    assert s.pipelines[-1]._collection_recovery_runner is not None
    s.invoke()
    assert s.snapshot() == before
    assert len(s.page_calls) == failures + 1 and len(s.calls) == len(CREATOR_KEYS)
    assert s.summary()['launches'] == before['launches']


def test_creator_worker_accepts_normal_empty_end_without_retry(single_post):
    s = single_post.confirm(creator=True)
    s.pages = {'': creator_page()}
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.page_calls) == 1 and not s.calls
    assert not s.ingestion.validated_refs_for_task(s.job)
    before = s.snapshot()
    s.invoke()
    assert s.snapshot() == before and len(s.page_calls) == 1


def test_creator_worker_resumes_partially_committed_page_without_repeating_reads(single_post, monkeypatch):
    s = single_post.confirm(creator=True)
    s.pages = {'': creator_page(ids=CREATOR_KEYS)}
    ingest = s.ingestion.ingest_batch

    def ingest_then_stop(*args, **kwargs):
        result = ingest(*args, **kwargs)
        s.execution.job_store.update_control(s.job, crawl_stop_requested=True)
        return result

    # Keep the real commit; place the user's stop at the delivery boundary.
    monkeypatch.setattr(s.ingestion, 'ingest_batch', ingest_then_stop)
    from backend.audit_agent.crawler_route import CollectionRouteError
    with pytest.raises(CollectionRouteError, match='SUPPLEMENT_DEFERRED'):
        s.invoke()
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1
    assert len(s.page_calls) == 1 and len(s.calls) == 1
    monkeypatch.setattr(s.ingestion, 'ingest_batch', ingest)
    s.execution.job_store.update_control(s.job, crawl_stop_requested=False)
    # Match the authorized resume command's reopening of the stopped Job.
    s.execution.job_store.update(s.job, status='running')
    s.configuration = dict(s.configuration, _resume_action='resume_crawl')
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 2
    assert len(s.page_calls) == 1 and len(s.calls) == 2


@pytest.mark.parametrize('fault', ['before_ingest', 'after_ingest', 'checkpoint'])
def test_creator_delivery_failure_resumes_via_worker_command(single_post, monkeypatch, fault):
    from backend.investigation_creation.contracts import RunStatus
    s = single_post.confirm(creator=True, queued_only=True)
    s.pages = {'': creator_page(ids=CREATOR_KEYS)}
    ingest = s.ingestion.ingest_batch
    checkpoint = s.execution.job_store.advance_creator_checkpoint
    injected = []
    deliveries = []

    def failing_ingest(*args, **kwargs):
        deliveries.append(True)
        if fault == 'before_ingest' and not injected:
            injected.append(True)
            raise OSError('database write did not commit')
        result = ingest(*args, **kwargs)
        if fault == 'after_ingest' and not injected:
            injected.append(True)
            raise OSError('database commit reply lost')
        return result

    def failing_checkpoint(*args, **kwargs):
        if fault == 'checkpoint' and not injected:
            injected.append(True)
            raise OSError('cursor write failed')
        return checkpoint(*args, **kwargs)

    monkeypatch.setattr(s.ingestion, 'ingest_batch', failing_ingest)
    monkeypatch.setattr(s.execution.job_store, 'advance_creator_checkpoint', failing_checkpoint)
    worker = InvestigationWorker(s.store, execution_adapter=s.execution,
        report_adapter=SimpleNamespace(find_published=lambda job: None),
        session_adapter=SimpleNamespace(), heartbeat_interval_seconds=.05)
    first = worker.run_once()
    assert injected and first.status == RunStatus.INTERRUPTED, first
    assert first.error_code == 'collection_recovery_creator_delivery_reconciliation_required'
    assert s.store.admission.for_task(first.id)['queue_state'] == 'HELD'
    # A local delivery reconciliation must remain reachable with no accounts.
    from backend.investigation_creation.adapters import InvestigationRunProjector
    from backend import main
    accounts = s.stack['app_service'].resource_service.crawler_account_store
    audits = AuditResultStore(s.ingestion.db_path)
    with monkeypatch.context() as presentation:
        presentation.setattr(accounts, 'available_accounts', lambda *a: [])
        presentation.setattr(accounts, 'stale_route_candidates', lambda *a: [])
        projector = InvestigationRunProjector(job_store=s.execution.job_store,
            ingestion_store=s.ingestion, audit_result_store=audits,
            crawler_account_store=accounts, admission_store=s.store.admission)
        assert projector.project(first)['available_actions']['resume_crawl'] is True
        presentation.setattr(main, '_authz_enabled', lambda: True)
        presentation.setattr(main, 'investigation_creation_store', s.store)
        presentation.setattr(main, 'job_store', s.execution.job_store)
        presentation.setattr(main, 'ingestion_store', s.ingestion)
        presentation.setattr(main, 'audit_result_store', audits)
        presentation.setattr(main, 'crawler_account_store', accounts)
        presentation.setattr(main, '_available_crawler_accounts_for_job', lambda job: [])
        assert main.enrich_job(s.execution.job_store.get(s.job), risk_summary={})['available_actions']['resume_crawl'] is True
    if fault == 'checkpoint':
        # Keep accounts unavailable through the actual local-only resume too.
        monkeypatch.setattr(accounts, 'available_accounts', lambda *a: [])
        monkeypatch.setattr(accounts, 'stale_route_candidates', lambda *a: [])
    refs_before = s.ingestion.validated_refs_for_task(s.job)
    assert len(refs_before) == {'before_ingest': 0, 'after_ingest': 1, 'checkpoint': 2}[fault]
    ledger = CollectionRecoveryStore(s.store.db_path, first.id, 'snapshot-only', local_health_check=lambda: None)
    before = ledger.snapshot()
    assert s.store.enqueue_local_resume(s.job, action='resume_crawl',
        request_key='creator-delivery-resume', owner=first.owner_principal)
    resumed = worker.run_once()
    assert resumed is not None
    job = s.execution.job_store.get(s.job)
    assert job['crawl_status'] == 'completed', (resumed, job.get('error'))
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 2
    assert len(s.page_calls) == 1 and len(s.calls) == 2
    assert len(deliveries) == (3 if fault == 'before_ingest' else 2)
    after = ledger.snapshot()
    assert after['plan'] == before['plan']
    assert after['launches'] == 3
    assert json.loads(job['creator_checkpoint'])['exhausted'] is True


@pytest.mark.parametrize('damage', ['reason', 'detail', 'search', 'geographic', 'unmarked',
    'target', 'job', 'released', 'cancelled', 'running', 'queued', 'missing'])
def test_creator_delivery_ui_exception_is_narrow(damage):
    from backend.task_admission.presentation import creator_delivery_resume
    payload = dict(platform='dy', crawl_mode='creator', creator_url=CREATOR_URL,
        collection_recovery_protocol=1, max_notes=2, max_total_notes=2, analyze_limit=2)
    job = dict(id='job', platform='dy', crawl_mode='creator', creator_url=CREATOR_URL,
        control=dict(collection_recovery_reason='creator_delivery_reconciliation_required'))
    row = dict(job_id='job', kind='investigation', state='RESERVED', decision='OPEN', queue_state='HELD')
    row['payload_json'] = json.dumps(payload)
    assert creator_delivery_resume(job, row)
    if damage == 'reason': job['control'].clear()
    if damage in {'detail', 'search'}: payload['crawl_mode'] = job['crawl_mode'] = damage
    if damage == 'geographic': payload['geographic_plan'] = {'id': 'plan'}
    if damage == 'unmarked': payload.pop('collection_recovery_protocol')
    if damage == 'target': job['creator_url'] += '-other'
    if damage == 'job': row['job_id'] = 'another'
    if damage == 'released': row['state'] = 'RELEASED'
    if damage == 'cancelled': row['decision'] = 'CANCELLED'
    if damage in {'running', 'queued'}: row['queue_state'] = damage.upper()
    row['payload_json'] = json.dumps(payload)
    assert not creator_delivery_resume(job, None if damage == 'missing' else row)
