"""Protocol admission and top-level routing; no browser or platform calls."""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest

from test_collection_spawn_fence import launch_setup, operation, read
from test_on_demand_accounts import pool_setup
from test_collection_recovery_runner import setup
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from backend.task_admission import execution
from backend.task_admission.store import AdmissionError


@pytest.mark.parametrize('protocol,geo,allowed', [
    (2, {'plan_digest': 'frozen'}, True), (2, None, False),
    (1, {'plan_digest': 'frozen'}, False), (3, {'plan_digest': 'frozen'}, False),
    (True, None, False),
])
def test_typed_spawn_requires_matching_business_protocol(launch_setup, protocol, geo, allowed):
    item = launch_setup
    payload = dict(platform='dy', crawl_mode='search', collection_recovery_protocol=protocol)
    if geo is not None:
        payload['geographic_plan'] = geo
    with item.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), 'run'))
    item.auth.unregister_crawler_account(item.ids[0])
    with operation(item), read(item):
        if allowed:
            execution.launch_crawler(['offline'])
        else:
            with pytest.raises(AdmissionError):
                execution.launch_crawler(['offline'])
    assert len(item.spawned) == int(allowed)
    if allowed:
        assert item.spawned[0]['resource_account_id'] == item.ids[1]


def test_new_geographic_confirmation_marks_only_admission_copy(creation_stack, content, tmp_path, monkeypatch):
    from test_geographic_execution_plan import make_authority
    from test_geographic_runtime_freeze import _command
    from test_unified_draft_configuration import P
    from backend.investigation_creation.geographic_runtime import IsolatedGeographicCapability
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'triage_mode', 'select')
    authority = make_authority(creation_stack, content)
    service = creation_stack['app_service']
    IsolatedGeographicCapability(tmp_path).install(service)
    seen = []
    # Capture the real confirmation payload; quota/authorization launch behavior
    # is exercised with real stores above, not claimed by this narrow spy.
    monkeypatch.setattr(service.store.admission, 'enabled', True)
    monkeypatch.setattr(service.store.admission, 'reserve', lambda db, **kw: seen.append(kw))
    run = service.confirm_and_queue(_command(authority['identity']), principal=P)
    assert len(seen) == 1 and seen[0]['payload']['collection_recovery_protocol'] == 2
    assert seen[0]['payload']['geographic_plan'] == run.confirmed_configuration['execution']['geographic_plan']
    assert 'collection_recovery_protocol' not in run.confirmed_configuration['execution']


@pytest.mark.parametrize('early_defer', [False, True])
def test_marked_geographic_top_level_bypasses_legacy_rotation(setup, tmp_path, monkeypatch, early_defer):
    from test_triage_account_rotation import _run_pipeline, RotationCrawler
    from backend.audit_agent import pipeline as module
    from backend.audit_agent import geographic_collection_recovery as factory_module
    from backend.audit_agent import geographic_pipeline as geographic_module
    from backend.audit_agent.crawler_adapter import CrawlOutput
    from backend.audit_agent import crawler_route
    s = setup
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET job_id=?,payload_json=? WHERE task_id=?',
            ('job-rot', json.dumps(dict(platform='dy', crawl_mode='search',
                geographic_plan={'fixture': True}, collection_recovery_protocol=2)), 'run'))
    monkeypatch.setattr(module, 'crawler_account_store', s.accounts)
    monkeypatch.setattr(module, 'auth_state_cipher', s.pool.cipher)
    monkeypatch.setattr(crawler_route, 'require_direct_investigation_policy', lambda: None)
    events = []
    @contextmanager
    def route(account_id):
        events.append(('route', account_id))
        yield SimpleNamespace(account_id=account_id)
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from tests.test_collection_recovery_reporting import geographic
    previous = summarize_recovery(s.recovery.snapshot(), geographic())
    def reconcile():
        if early_defer:
            raise RecoveryDeferred('original_account_still_owned')
    recovery = SimpleNamespace(route_factory=route, recovery=s.recovery, reconcile=reconcile)
    def factory(pipeline, request, root, **kw):
        kw['check']()
        assert pipeline._geographic_recovery_enabled and not pipeline._ordinary_recovery_enabled
        assert kw['binding'] == {'fixture_binding': True}
        events.append(('factory', root))
        if early_defer:
            module.job_store.update_control('job-rot', collection_recovery=previous)
        return recovery
    summary = dict(unfinished_queries=[], reasons=[], reserved=0, collected=0,
                   handed_off=0, collected_not_delivered=0)
    class Geographic:
        def __init__(self, **kw):
            assert kw['accounts'] == [] and kw['recovery_runner'] is recovery
            self.kw = kw
            self.execution = SimpleNamespace(report=lambda: summary, snapshot=lambda: {"queries": {}})
            events.append(('geographic', kw['save_root']))
        def fence(self):
            with module.job_store._connect() as db:
                self.kw['lease_fence'](db)
        def run(self):
            self.fence()
            with recovery.route_factory(s.ids[1]):
                pass
            return summary, CrawlOutput('dy', [], [], self.kw['save_root'])
    monkeypatch.setattr(factory_module, 'create_geographic_recovery', factory)
    monkeypatch.setattr(geographic_module, 'GeographicPipeline', Geographic)
    monkeypatch.setattr(module.AuditPipeline, '_triage_account_rotation',
        lambda *a, **kw: pytest.fail('new geographic entry preleased backups'))
    original_run = module.AuditPipeline.run
    def invoke(pipeline, request, *args, **kwargs):
        pipeline._execution_health = s.health
        pipeline._geographic_lease_fence = lambda: None
        configuration = dict(vars(request), _verified_audit_config_revision_id='',
                             _verified_geographic_binding={'fixture_binding': True})
        pipeline._m3_snapshot_validator = lambda: configuration
        return original_run(pipeline, request, *args, **kwargs)
    monkeypatch.setattr(module.AuditPipeline, 'run', invoke)
    if early_defer:
        with execution.execution_context(s.admission, 'run', 'claim'), pytest.raises(RecoveryDeferred) as error:
            _run_pipeline(SimpleNamespace(tmp=tmp_path), monkeypatch, RotationCrawler(), s.accounts.get(s.ids[0]),
                auto_analyze=True, analyze_limit=2, max_total_notes=2, collect_media=False,
                geographic_plan={'fixture': True})
        assert error.value.reason == 'original_account_still_owned'
        job = module.job_store.get('job-rot')
        assert job['control']['collection_recovery'] == previous
        assert job['status'] != 'completed'
        assert [event[0] for event in events] == ['factory']
        return
    with execution.execution_context(s.admission, 'run', 'claim'):
        job = _run_pipeline(SimpleNamespace(tmp=tmp_path), monkeypatch, RotationCrawler(), s.accounts.get(s.ids[0]),
            auto_analyze=True, analyze_limit=2, max_total_notes=2, collect_media=False,
            geographic_plan={'fixture': True})
    assert [event[0] for event in events] == ['factory', 'geographic', 'route'], job.get('error')
    assert events[0][1] == events[1][1]
    assert job['control']['geographic_incomplete'] is False
    assert s.recovery.snapshot()['launches'] == 0  # Deliberately stubbed producer.


def test_known_request_cap_settles_original_read_without_rotating(setup):
    from test_collection_recovery_runner import producer
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = setup
    callback = producer(s, [('request_budget', 'shared', 'search', 'SEARCH_PAGE_BUDGET_EXHAUSTED')])
    for _ in range(2):
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner.read('geographic-query', 'search', {'query': 'same'}, callback)
        assert stopped.value.reason == 'request_budget_exhausted'
    state = s.recovery.snapshot()
    assert len(s.calls) == state['launches'] == 1
    attempt, = state['attempts'].values()
    assert attempt['status'] == 'settled' and attempt['outcome'] == 'committed'
    assert attempt['disposition']['action'] == 'stop_or_defer'
    assert state['auth_failures'] == 0 and not state['shared_cooldowns']


def test_new_geographic_delivery_requires_existing_local_media_receipt(tmp_path, monkeypatch):
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.geographic_media import GeographicMediaReadiness, GeographicMediaNotReady
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'geo-job'
    p._geographic_recovery_enabled = True
    p._geographic_collect_media = False
    p._assert_geographic_lease = lambda: None
    p._geographic_media_policy = lambda *args: dict(collect_media=False, image_urls=[], video_urls=[],
        image_limit=1, analysis_scope='text')
    monkeypatch.setattr(module.job_store, 'get', lambda ident: {'control': {}})
    calls = []
    def load(self, binding, **kwargs):
        kwargs['fence']()
        calls.append(binding)
        raise GeographicMediaNotReady('receipt missing')
    monkeypatch.setattr(GeographicMediaReadiness, 'load', load)
    monkeypatch.setattr(GeographicMediaReadiness, 'prepare',
        lambda *a, **kw: pytest.fail('delivery recreated media after source Route closed'))
    with pytest.raises(GeographicMediaNotReady):
        p._prepare_geographic_delivery({'raw_source': {'post': {}}}, binding={'platform': 'dy'},
            root=tmp_path, route=None, fence=lambda: None)
    assert calls == [{'platform': 'dy'}]
