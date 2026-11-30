"""Real shared pool/ledger and geographic stores; only child/Route/model are fake."""
from copy import deepcopy
from dataclasses import asdict
import json
import os
import time

import pytest

from test_geographic_mention_pipeline import confirmed, post
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_on_demand_accounts import pool_setup
from test_geographic_runtime_pipeline import Model
from test_collection_recovery_runner import setup as recovery_setup
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.geographic_pipeline import GeographicPipeline


class Producer:
    def __init__(self, search_failures=0, detail_failures=0):
        self.search_failures, self.detail_failures = search_failures, detail_failures
        self.searches, self.details = [], []
        self.search_failure_calls = set()
        self.hit_round = 1
        self.completed_searches = 0
        self.saved_items = {}

    def receipt(self, kw, failed):
        op = current_read_operation()
        op.environment(kw['account_id'])
        receipt = dict(version=1, identity=asdict(op.identity), status='failed' if failed else 'success',
            kind='auth_invalid' if failed else 'empty', scope='account' if failed else 'unknown',
            code='ACCOUNT_AUTH_INVALID' if failed else 'READ_COMPLETE', cleanup_complete=True,
            producer_phase=op.identity.phase, internal_startup_retries=0, effect='read')
        os.write(op.pass_fds[0], json.dumps(receipt).encode())
        op.capture_after_drain()
        op._adapter_returned = True
        if failed:
            raise CrawlerReadError(op)

    def item(self, kw):
        return post('p', '独山子欠薪') | dict(collection_route_provenance=dict(
            schema_version=1, observation_id='observation', source_task_id=self.job_id,
            source_batch_id='batch', collected_at=time.time(), platform='dy', source_account_id=kw['account_id'],
            route_mode='legacy_direct', proxy_id='service-direct', binding_revision=1, config_revision=1,
            observed_exit_ip='192.0.2.1', observed_exit_at=time.time(), exit_generation=1,
            snapshot_digest='a'*64, operation_id='route-'+kw['account_id'], lease_id='lease', lease_version=1,
            context_id='context'))

    def run_search(self, **kw):
        self.searches.append(kw)
        self.receipt(kw, len(self.searches) <= self.search_failures or len(self.searches) in self.search_failure_calls)
        self.completed_searches += 1
        options = kw['geographic_continuation']
        summary = {k: deepcopy(v) for k, v in options.items() if k not in {'state_path', 'cursor_compatibility'}}
        summary.update(status='complete', count=1, exhausted=False, next_page=1, search_id='search',
            account_id=kw['account_id'], session_id='d'*64,
            continuity=dict(mode='restart_degraded' if len(self.searches)>1 else 'initial',
                            reason='cursor_compatibility_unverified' if len(self.searches)>1 else '',
                            source_session_id='e'*64 if len(self.searches)>1 else None,
                            unused_old_page_disposition='retained_not_reused' if len(self.searches)>1 else 'none'),
            aggregate=dict(search_requests=len(self.searches), author_requests=1))
        item = self.item(kw)
        if self.hit_round > 1:
            item['aweme_id'] = 'p' + str(self.completed_searches)
            item['title'] = '独山子欠薪' if self.completed_searches >= self.hit_round else '外地欠薪'
        self.saved_items[item['aweme_id']] = deepcopy(item)
        return CrawlOutput('dy', [item], [], kw['save_root'], continuation=summary)

    def run_detail(self, **kw):
        self.details.append(kw)
        self.receipt(kw, len(self.details) <= self.detail_failures)
        item = deepcopy(self.saved_items[kw['content_id']])
        item.update(desc='详情原文', collection_route_provenance=self.item(kw)['collection_route_provenance'])
        return CrawlOutput('dy', [item], [], kw['save_root'])


def bind_pool_to_confirmed(s, cfg):
    """Rebind only this private test pool to the real confirmed identity."""
    import sqlite3
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    from backend.investigation_creation.errors import LeaseLostError
    binding = cfg['_verified_geographic_binding']
    owner, run, job = binding['owner'], binding['run_id'], binding['job_id']
    with s.auth._connect() as db:
        original = dict(db.execute('SELECT * FROM app_users WHERE id=?',(s.owners[0],)).fetchone())
        original.update(id=owner, username=owner, username_key=owner)
        columns = list(original)
        db.execute('INSERT INTO app_users ('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+')',
                   tuple(original[k] for k in columns))
        db.executemany('UPDATE crawler_account_owners SET owner_user_id=? WHERE account_id=?',
                       [(owner,account) for account in s.ids])
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
        db.execute('UPDATE task_admissions SET task_id=?,job_id=?,owner_id=?',(run,job,owner))
        db.execute('UPDATE investigation_runs SET id=?',(run,))
    s.owners[0] = owner
    s.health.run_id = run
    def checkpoint():
        with sqlite3.connect(s.admission.db_path) as db:
            found = db.execute("SELECT 1 FROM investigation_runs WHERE id=? AND claim_token='claim' AND status='RUNNING'",(run,)).fetchone()
        if not found: raise LeaseLostError('test claim replaced')
    s.health.checkpoint = checkpoint
    s.recovery = CollectionRecoveryStore(s.admission.db_path,run,'claim',local_health_check=s.health.check)
    s.recovery.freeze('freeze',BudgetPlan(3,tuple(s.ids),1))
    s.pool.execution = (s.admission,run,'claim')
    s.pool.job_id = job
    s.pool.recovery = s.recovery
    s.runner.recovery = s.recovery
    s.runner.check = checkpoint


@pytest.fixture
def make_geo(confirmed, recovery_setup, tmp_path, monkeypatch):
    from backend.audit_agent import geographic_capture_state as state
    adapter, cfg = confirmed
    s = recovery_setup
    bind_pool_to_confirmed(s, cfg)
    def prepare(scope_id, query_id, batch_id):
        return dict(scope_id=scope_id, query_id=query_id, batch_id=batch_id,
                    state_path=str(tmp_path/'continuation.sqlite'))
    monkeypatch.setattr(state, 'prepare_continuation', prepare)
    def make(crawler, prepare_delivery=None):
        model = Model()
        crawler.job_id = cfg['_verified_geographic_binding']['job_id']
        geo = GeographicPipeline(plan=cfg['geographic_plan'], binding=cfg['_verified_geographic_binding'],
            crawler=crawler, ingestion=adapter.ingestion_store, state_path=adapter.job_store.db_path,
            save_root=tmp_path/'crawl', risk_client=model, geo_client=model, accounts=[],
            lease_fence=lambda db: True, stop=lambda:False, route_operation=lambda account:None,
            recovery_runner=s.runner, prepare_delivery=prepare_delivery)
        return geo, model
    return s, make


def test_search_auth_a_b_c_keeps_task_and_records_degradation(make_geo):
    s, make = make_geo
    producer = Producer(search_failures=2)
    geo, model = make(producer)
    report, output = geo.run()
    assert report['handed_off'] == 1 and output.contents[0]['aweme_id'] == 'p'
    assert producer.searches[0]['account_id'] == s.ids[0]
    assert {kw['account_id'] for kw in producer.searches} == set(s.ids)
    assert len(model.calls) == 1
    capture = next(q['capture'] for q in geo.execution.snapshot()['queries'].values() if q.get('occurrences'))
    assert capture['continuation']['continuity']['mode'] == 'restart_degraded'
    assert capture['account_id'] == producer.searches[-1]['account_id']
    assert s.recovery.snapshot()['auth_failures'] == 2
    before = len(producer.searches), len(producer.details)
    assert geo.run()[0] == report
    assert (len(producer.searches), len(producer.details)) == before


def test_detail_auth_a_b_c_has_immutable_actual_attempts_same_candidate(make_geo):
    s, make = make_geo
    producer = Producer(detail_failures=2)
    geo, model = make(producer)
    report, _ = geo.run()
    assert report['handed_off'] == 1
    attempts = list(geo.execution.snapshot()['attempts'].values())
    assert {a['account_id'] for a in attempts} == set(s.ids)
    assert len({a['occurrence_id'] for a in attempts}) == 1
    assert len({a['attempt_id'] for a in attempts}) == 3
    assert {a['capture_account'] for a in attempts} == {s.ids[0]}
    assert [a['status'] for a in attempts].count('recovery_failed') == 2
    assert len(model.calls) == 1 and len(producer.details) == 3
    saved = deepcopy(attempts)
    geo.run()
    assert list(geo.execution.snapshot()['attempts'].values()) == saved


def test_known_detail_success_reconciles_without_recollection(make_geo):
    _, make = make_geo
    producer = Producer()
    geo, _ = make(producer)
    def stop_after_detail(report):
        if report.get('stage') == 'after_detail':
            raise RuntimeError('offline crash after safe READ')
    geo.on_progress = stop_after_detail
    with pytest.raises(RuntimeError, match='offline crash'):
        geo.run()
    attempt, = geo.execution.snapshot()['attempts'].values()
    assert attempt['status'] == 'collecting'
    geo.on_progress = lambda report: None
    assert geo.run()[0]['handed_off'] == 1
    assert len(producer.details) == len(producer.searches) == 1


def test_known_capture_success_reconciles_before_new_search(make_geo, monkeypatch):
    _, make = make_geo
    producer = Producer()
    geo, _ = make(producer)
    original = geo.store.record_query
    broken = [False]
    def record(*args, **kwargs):
        if args[2] == 'captured' and not broken[0]:
            broken[0] = True
            raise RuntimeError('offline precommit failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(geo.store, 'record_query', record)
    with pytest.raises(RuntimeError, match='precommit'):
        geo.run()
    assert len(producer.searches) == 1
    assert geo.run()[0]['handed_off'] == 1
    assert len(producer.searches) == 1


def test_media_unknown_keeps_original_read_and_attempt_pending(make_geo):
    s, make = make_geo
    producer = Producer()
    calls = []
    def media(*args, **kwargs):
        calls.append(kwargs['route'])
        raise RuntimeError('unknown media state')
    geo, _ = make(producer, media)
    with pytest.raises(RecoveryDeferred):
        geo.run()
    attempt, = geo.execution.snapshot()['attempts'].values()
    assert attempt['status'] == 'collecting'
    read = s.recovery.snapshot()['attempts'][attempt['recovery_binding']['read_id']]
    assert read['status'] == 'pending'
    with pytest.raises(RecoveryDeferred):
        geo.run()
    assert len(calls) == len(producer.details) == 1


def test_media_is_prepared_under_actual_route_then_local_only_delivery(make_geo):
    _, make = make_geo
    producer = Producer()
    calls = []
    def media(content, *, binding, route, **kwargs):
        calls.append((binding['attempt_id'], route))
    geo, _ = make(producer, media)
    assert geo.run()[0]['handed_off'] == 1
    assert len(calls) == 2 and calls[0][1] is not None and calls[1][1] is None
    assert calls[0][0] == calls[1][0]


@pytest.fixture
def factory(confirmed, recovery_setup, tmp_path):
    from types import SimpleNamespace
    from backend.audit_agent.geographic_collection_recovery import create_geographic_recovery
    _, cfg = confirmed
    s = recovery_setup
    bind_pool_to_confirmed(s, cfg)
    raw = cfg['geographic_plan']
    raw = json.loads(raw) if isinstance(raw,str) else deepcopy(raw)
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(dict(
            platform='dy', crawl_mode='search', collection_recovery_protocol=2, geographic_plan=raw)),))
    crawler_root = tmp_path/'factory-crawler'
    (crawler_root/'config').mkdir(parents=True)
    (crawler_root/'config/dy_config.py').write_text('DY_PAGE_LOAD_RETRIES = 2\n')
    s.binding = deepcopy(cfg['_verified_geographic_binding'])
    s.pipeline = SimpleNamespace(job_id=s.binding['job_id'], _admission_execution=(s.admission,s.binding['run_id'],'claim'),
        _execution_health=s.health, crawler=SimpleNamespace(account_store=s.accounts, media_crawler_dir=crawler_root),
        _recovery_route_operation=lambda account: pytest.fail('factory must not acquire Route'))
    s.request = SimpleNamespace(platform='dy', crawl_mode='search', geographic_plan=raw)
    s.factory_root = tmp_path/'factory-results'
    s.create = lambda: create_geographic_recovery(s.pipeline,s.request,s.factory_root,s.ids[0],
        s.health.checkpoint,None,None,binding=s.binding)
    return s


def test_factory_freezes_actual_mention_work_and_pool_without_preleasing(factory, monkeypatch):
    from backend.task_admission import resources
    s = factory
    with resources.account_lease('dy',s.ids[1],account_store=s.accounts) as held:
        assert held
        runner = s.create()
    state = runner.recovery.snapshot()
    raw = s.request.geographic_plan
    rounds = raw['inputs']['p3_inputs']['max_rounds']
    units = len(raw['execution_queries']) * rounds + sum(min(raw['collection']['max_total_notes'],
        q['per_keyword_limit'], raw['collection']['candidate_count']) for q in raw['execution_queries'])
    assert state['plan']['work_units'] == units
    assert state['plan']['short_retry_limit'] == 2
    assert set(state['plan']['eligible_accounts']) == set(s.ids)
    assert state['launches'] == 0 and state['launch_limit'] == units*len(s.ids)*3
    assert state['plan']['wait_limit_ms'] == 3600000
    monkeypatch.setattr(s.accounts,'available_accounts',lambda *a: pytest.fail('must retain original pool'))
    assert s.create().recovery.snapshot() == state
    for account in s.ids:
        with resources.account_lease('dy',account,account_store=s.accounts) as held: assert held


def test_factory_changed_binding_rejected_without_budget_reset(factory):
    s = factory
    before = s.create().recovery.snapshot()
    s.binding['config_hash'] = 'f'*64
    with pytest.raises(ValueError): s.create()
    assert s.recovery.snapshot() == before


def test_detail_wrong_account_provenance_is_not_delivered_or_retried(make_geo):
    s, make = make_geo
    producer = Producer()
    normal = producer.item
    def wrong(kw):
        result = normal(kw)
        if current_read_operation().identity.phase == 'detail':
            result['collection_route_provenance']['source_account_id'] = 'another-account'
        return result
    producer.item = wrong
    geo, _ = make(producer)
    with pytest.raises(RecoveryDeferred): geo.run()
    assert not geo.execution.snapshot()['receipts']
    assert len(producer.details) == 1
    assert any(a['status']=='pending' for a in s.recovery.snapshot()['attempts'].values())


def test_later_round_can_rotate_and_preserves_first_capture_analysis(make_geo):
    s, make = make_geo
    producer = Producer()
    producer.hit_round = 2
    producer.search_failure_calls = {2,3}
    geo, model = make(producer)
    report, output = geo.run()
    assert report['handed_off'] == 1 and output.contents[0]['aweme_id'] == 'p2'
    assert len(producer.searches) == 4 and len(model.calls) == 2
    captures = [q['capture'] for q in geo.execution.snapshot()['queries'].values()
                if q.get('capture') and q['capture'].get('occurrences')]
    assert len(captures) == 2
    assert {capture['occurrences'][0]['content_key'] for capture in captures} == {'p1','p2'}
    old = next(capture for capture in captures if capture['occurrences'][0]['content_key']=='p1')
    assert old['account_id'] == s.ids[0]
    assert old['continuation']['continuity']['mode'] == 'initial'
    assert s.recovery.snapshot()['auth_failures'] == 2
    geo.run()
    assert len(producer.searches) == 4 and len(model.calls) == 2


def test_factory_rejects_different_task_owner(factory):
    s = factory
    s.binding['owner'] = 'another-user'
    with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED'):
        s.create()
    assert s.recovery.snapshot() is None


def test_pipeline_rejects_another_job_recovery_pool(make_geo):
    s, make = make_geo
    s.pool.job_id = 'another-job'
    with pytest.raises(ValueError, match='Run/Job identity'):
        make(Producer())


def test_partial_old_account_item_retains_capture_source_after_switch(make_geo):
    s, make = make_geo
    class PartialProducer(Producer):
        def run_search(self, **kw):
            if not self.searches:
                self.searches.append(kw)
                self.retained = self.item(kw)
                self.receipt(kw, True)
            result = super().run_search(**kw)
            result.contents = [deepcopy(self.retained)]
            self.saved_items['p'] = deepcopy(self.retained)
            return result
    producer = PartialProducer()
    geo, _ = make(producer)
    assert geo.run()[0]['handed_off'] == 1
    attempt, = geo.execution.snapshot()['attempts'].values()
    assert attempt['capture_account'] == s.ids[0]
    assert attempt['account_id'] == producer.searches[-1]['account_id']
    assert attempt['account_id'] != attempt['capture_account']
    query = geo.execution.snapshot()['queries'][attempt['query_id']]
    assert query['capture_account'] == attempt['account_id']
    assert query['capture']['occurrences'][0]['candidate']['raw_source']['post']['collection_route_provenance']['source_account_id'] == s.ids[0]


@pytest.fixture
def recovery_rounds(request, monkeypatch):
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'geographic_max_rounds', request.param)
    return request.param


@pytest.mark.usefixtures('recovery_rounds')
@pytest.mark.parametrize('recovery_rounds', [1, 3], indirect=True)
@pytest.mark.parametrize('confirmed', [{'max_total_notes': 1}], indirect=True)
def test_factory_budget_retries_empty_detail_without_advancing_keyword(factory, confirmed, tmp_path, recovery_rounds):
    s = factory
    for account in s.ids[1:]:
        s.auth.unregister_crawler_account(account)
    (s.pipeline.crawler.media_crawler_dir/'config/dy_config.py').write_text('DY_PAGE_LOAD_RETRIES = 1\n')
    runner = s.create()
    runner.pool.cipher = s.pool.cipher
    runner.route_factory = s.route
    adapter, _ = confirmed

    class EmptyThenGood(Producer):
        def run_search(self, **kw):
            output = super().run_search(**kw)
            key = 'item-' + str(len(self.searches))
            output.contents[0]['aweme_id'] = key
            self.saved_items[key] = deepcopy(output.contents[0])
            return output

        def run_detail(self, **kw):
            if not self.details:
                self.details.append(kw)
                self.receipt(kw, False)
                return CrawlOutput('dy', [], [], kw['save_root'])
            return super().run_detail(**kw)

    producer = EmptyThenGood()
    producer.job_id = s.binding['job_id']
    model = Model()
    geo = GeographicPipeline(plan=s.request.geographic_plan, binding=s.binding,
        crawler=producer, ingestion=adapter.ingestion_store, state_path=adapter.job_store.db_path,
        save_root=tmp_path/'empty-detail', risk_client=model, geo_client=model, accounts=[],
        lease_fence=lambda db: True, stop=lambda: False, route_operation=lambda account: None,
        recovery_runner=runner)
    assert len(geo.bridge.plan['queries']) == 2 * recovery_rounds
    initial = runner.recovery.snapshot()
    assert initial['plan']['work_units'] == 2 * recovery_rounds + 2
    assert initial['launch_limit'] == initial['plan']['work_units'] * 2  # P=1 and R=1.
    report, output = geo.run()
    assert report['handed_off'] == 1 and len(output.contents) == 1
    assert len(producer.searches) == 1 and len(producer.details) == 2
    state = runner.recovery.snapshot()
    assert state['launches'] == 3 and state['auth_failures'] == 0 and state['local_retries'] == 1
    assert state['plan'] == initial['plan'] and state['launch_limit'] == initial['launch_limit']
    assert sorted(a['status'] for a in geo.execution.snapshot()['attempts'].values()) == ['recovery_failed', 'settled']
    assert geo.run()[0] == report
    assert runner.recovery.snapshot()['launches'] == 3
    assert s.create().recovery.snapshot()['plan'] == initial['plan']


@pytest.mark.usefixtures('recovery_rounds')
@pytest.mark.parametrize('recovery_rounds', [1], indirect=True)
@pytest.mark.parametrize('confirmed', [{'max_total_notes': 1}], indirect=True)
def test_existing_undercounted_budget_is_not_refilled(factory):
    from backend.audit_agent.collection_recovery import BudgetPlan
    s = factory
    raw = s.request.geographic_plan
    old_units = len(raw['execution_queries']) + raw['collection']['max_total_notes']
    s.recovery.freeze('previous-version-freeze', BudgetPlan(old_units, tuple(s.ids), 0))
    before = s.recovery.snapshot()
    with pytest.raises(ValueError, match='frozen geographic work budget mismatch'):
        s.create()
    assert s.recovery.snapshot() == before
