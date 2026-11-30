"""Real business factories, Runner, ledger and transport recovery; child/echo are offline doubles."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import socket
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_ordinary_recovery_pipeline import business
from tests.test_geographic_unified_recovery import (
    factory, confirmed, recovery_setup, creation_stack, content, Producer,
)
from tests.test_search_timeout_business import assert_retry_then_three_accounts
from backend.audit_agent import crawler_route as routes
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.crawler_adapter import CrawlOutput


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network recovery business tests must remain offline')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)


def transport_fixture(s, monkeypatch, code):
    """Use real maintenance admission/locks/CAS; only external echo is replaced."""
    for name, value in dict(crawler_safety_enabled=True, crawler_proxy_enabled=False,
        crawler_direct_degrade_enabled=False, crawler_proxy_trial_id='',
        crawler_proxy_default_id='', crawler_proxy_pool_ids=(),
        media_crawler_dir=Path(os.environ['MEDIACRAWLER_DIR'])).items():
        monkeypatch.setattr(routes.settings, name, value)
    generation = s.accounts.observe_shared_exit('192.0.2.1', observed_at=time.time(),
        service_exit=True)['shared_exit_generation']
    for account in s.ids:
        s.accounts.set_route_state(account, state='active', shared_exit_key='192.0.2.1', generation=generation)
    probes = []
    def probe(bundle, *, checkpoint):
        checkpoint()
        probes.append(bundle.snapshot.account_id)
        return routes.route_contract().ProbeReceipt(bundle.snapshot.proxy_id,
            bundle.snapshot.config_revision, 'offline-echo', '192.0.2.1', time.time(), generation)
    monkeypatch.setattr(routes, '_run_maintenance_probe', probe)

    def incident(account):
        from tools.bound_proxy import route_health_key
        snapshot = routes.resolve_account_route(account, account_store=s.accounts)
        with sqlite3.connect(snapshot.scheduler_db_path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS collection_route_health(proxy_id TEXT,config_revision INTEGER,stop_code TEXT,PRIMARY KEY(proxy_id,config_revision))')
            db.execute('INSERT OR REPLACE INTO collection_route_health VALUES(?,?,?)',
                (route_health_key(snapshot), snapshot.config_revision, code))
        return code

    @contextmanager
    def route(account):
        snapshot = routes.resolve_account_route(account, account_store=s.accounts)
        yield SimpleNamespace(snapshot=SimpleNamespace(operation_id='route-'+account,
            observed_exit_ip='192.0.2.1', exit_generation=generation,
            binding_revision=snapshot.binding_revision, config_revision=snapshot.config_revision))
        s.closed.append(account)
    return probes, incident, route


def failed_read(account, incident, partial=None):
    code = incident(account)
    op = current_read_operation()
    op.environment(account)
    receipt = dict(version=1, identity=asdict(op.identity), status='failed',
        kind='network', scope='shared', code=code, cleanup_complete=True,
        producer_phase=op.identity.phase, internal_startup_retries=0, effect='read')
    os.write(op.pass_fds[0], json.dumps(receipt).encode())
    op.capture_after_drain()
    op._adapter_returned = True
    error = CrawlerReadError(op)
    if partial is not None:
        error.partial_output = partial
    raise error


def run_business(s, runner, invoke):
    # Exercise the production Worker catch/wait/reentry loop. The thin adapter
    # boundary supplies the same runner attachment as AuditPipeline.run().
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    result = []
    calls = []
    waits = []
    reasons = []
    original_pause, original_reconcile = runner.wait_pause, runner.reconcile
    def reconcile(**kw):
        try:
            return original_reconcile(**kw)
        except RecoveryDeferred as error:
            reasons.append(error.reason)
            raise
    def pause(seconds):
        waits.append(seconds)
        assert len(waits) <= 10, (reasons, runner.recovery.snapshot())
        return original_pause(seconds)
    runner.wait_pause, runner.reconcile = pause, reconcile
    def pipeline(job, configuration):
        assert job == runner.pool.job_id
        calls.append(configuration)
        assert len(calls) <= runner.recovery.snapshot()['launch_limit'] + 1
        try:
            result.append(invoke())
        except RecoveryDeferred as error:
            error.recovery_runner = runner
            raise
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.store = SimpleNamespace(admission=s.admission)
    worker.execution_adapter = SimpleNamespace(run_pipeline=pipeline,
        get_job_state=lambda job: {'status':'running', 'control':{}})
    worker._run_pipeline_with_recovery(SimpleNamespace(id=runner.pool.execution[1]),
        runner.pool.job_id, {}, SimpleNamespace(assert_owned=s.health.checkpoint))
    assert all(call.get('_resume_action') == 'resume_crawl' for call in calls[1:])
    return result[-1]


@pytest.mark.parametrize('code', ['PROXY_TRANSPORT_FAILED', 'PROXY_CONNECTION_REFUSED'])
def test_ordinary_factory_network_recovery_preserves_partial_and_keyword(business, tmp_path, monkeypatch, code):
    from backend.audit_agent import ordinary_collection_recovery as factory_module
    s = business
    probes, incident, route = transport_fixture(s, monkeypatch, code)
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(dict(
            platform='dy', crawl_mode='search', collection_recovery_protocol=1)),))
    s.pipeline._admission_execution = (s.admission, 'run', 'claim')
    s.pipeline._recovery_route_operation = route
    s.pipeline.crawler.account_store = s.accounts
    s.pipeline.crawler.media_crawler_dir = Path(os.environ['MEDIACRAWLER_DIR'])
    monkeypatch.setattr(routes.settings, 'triage_mode', 'select')
    request = SimpleNamespace(platform='dy', crawl_mode='search', keyword='词A', max_notes=1,
        max_comments=0, collect_comments=False, collect_media=False)
    s.runner, s.progress, s.contract = factory_module.create_ordinary_recovery(s.pipeline, request,
        tmp_path/'ordinary-factory', 1, 1, 1, s.ids[0], s.health.checkpoint, None, None)
    s.runner.pool.cipher = s.pool.cipher
    r = s.runner.recovery.snapshot()['plan']['short_retry_limit']
    original = s.pipeline.crawler.read
    def read(phase, kwargs, key='one'):
        if phase == 'search' and len([x for x in s.calls if x[0]=='search']) < 2*(r+1):
            account = kwargs['account_id']
            s.calls.append((phase, account, kwargs['keyword']))
            s.events.append(('read', account))
            partial = CrawlOutput('dy', [dict(aweme_id='partial', source_keyword='词A')], [], Path(kwargs['save_root']))
            failed_read(account, incident, partial)
        return original(phase, kwargs, key)
    s.pipeline.crawler.read = read
    output = run_business(s, s.runner, s.invoke)
    searches = [account for phase, account, _ in s.calls if phase=='search']
    assert_retry_then_three_accounts(searches, s.ids[0], r)
    assert probes == searches[:-1]
    assert {word for _, _, word in s.calls} == {'词A'}
    assert set(s.scoring) == {'partial','one'} and len(s.deliveries)==1
    assert s.progress.load_keyword(1,'词A')['completed']
    state = s.runner.recovery.snapshot()
    assert state['local_retries']==2*r and state['auth_failures']==0
    assert all(a['status']=='settled' for a in state['attempts'].values())
    assert s.invoke().contents == output.contents
    assert s.runner.recovery.snapshot()['launches']==state['launches']


@pytest.mark.parametrize('code', ['PROXY_TRANSPORT_FAILED', 'PROXY_CONNECTION_REFUSED'])
@pytest.mark.parametrize('failure_phase', ['search', 'detail'])
def test_geographic_factory_network_recovery_preserves_prior_round(factory, confirmed, tmp_path, monkeypatch, code, failure_phase):
    from backend.audit_agent.geographic_pipeline import GeographicPipeline
    from tests.test_geographic_runtime_pipeline import Model
    from backend.audit_agent import geographic_capture_state
    s = factory
    probes, incident, route = transport_fixture(s, monkeypatch, code)
    runner = s.create()
    runner.pool.cipher = s.pool.cipher
    runner.route_factory = route
    r = runner.recovery.snapshot()['plan']['short_retry_limit']
    monkeypatch.setattr(geographic_capture_state, 'prepare_continuation',
        lambda scope_id, query_id, batch_id: dict(scope_id=scope_id,query_id=query_id,batch_id=batch_id,
            state_path=str(tmp_path/'continuation.sqlite')))
    class NetworkProducer(Producer):
        def receipt(self, kw, failed):
            op = current_read_operation()
            if ((failure_phase == 'search' and op.identity.phase == 'search'
                    and 2 <= len(self.searches) <= 1+2*(r+1))
                    or (failure_phase == 'detail' and op.identity.phase == 'detail'
                        and len(self.details) <= 2*(r+1))):
                failed_read(kw['account_id'], incident)
            return super().receipt(kw, False)
    producer = NetworkProducer()
    producer.hit_round = 2
    producer.job_id = s.binding['job_id']
    adapter, _ = confirmed
    model = Model()
    geo = GeographicPipeline(plan=s.request.geographic_plan,binding=s.binding,crawler=producer,
        ingestion=adapter.ingestion_store,state_path=adapter.job_store.db_path,save_root=tmp_path/'geographic',
        risk_client=model,geo_client=model,accounts=[],lease_fence=lambda db:True,stop=lambda:False,
        route_operation=lambda account:None,recovery_runner=runner)
    report, output = run_business(s, runner, geo.run)
    searches = [kw['account_id'] for kw in producer.searches]
    attempts = searches[1:] if failure_phase == 'search' else [kw['account_id'] for kw in producer.details]
    assert_retry_then_three_accounts(attempts,s.ids[0],r)
    assert probes == attempts[:-1]
    assert report['handed_off']==1 and output.contents[0]['aweme_id']=='p2'
    captures = [q['capture'] for q in geo.execution.snapshot()['queries'].values() if q.get('capture',{}).get('occurrences')]
    assert {c['occurrences'][0]['content_key'] for c in captures} == {'p1','p2'}
    assert len(model.calls)==2
    state=runner.recovery.snapshot()
    assert state['local_retries']==2*r and state['auth_failures']==0
    assert all(a['status']=='settled' for a in state['attempts'].values())
    assert geo.run()[0]==report
    assert runner.recovery.snapshot()['launches']==state['launches']
