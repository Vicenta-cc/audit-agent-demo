"""Verification isolation and fallback preserve original task progress."""
from datetime import datetime, timedelta
import pytest
from tests.test_on_demand_accounts import pool_setup
from backend.audit_agent.account_rotation import AccountRotationManager
from backend.audit_agent.config import settings


def test_unified_verification_requires_clearance_even_when_safety_toggle_off(pool_setup, monkeypatch):
    s = pool_setup
    monkeypatch.setattr(settings, 'crawler_safety_enabled', False)
    AccountRotationManager(s.accounts, s.pool.cipher).cool_down_after_risk(s.ids[0], require_verification=True)
    account = s.accounts.get(s.ids[0])
    assert account['pause_reason'] == 'ACCOUNT_CHALLENGE'
    assert account['route_state'] == 'challenge_paused'
    # Time expiry alone is not completed verification; unrelated accounts remain available.
    with s.accounts._connect() as db:
        db.execute('UPDATE crawler_accounts SET paused_until=0,cooldown_until=? WHERE id=?',
                   ((datetime.now()-timedelta(days=1)).isoformat(), s.ids[0]))
    assert s.ids[0] not in {a['id'] for a in s.accounts.available_accounts('dy')}
    assert set(s.ids[1:]).issubset({a['id'] for a in s.accounts.available_accounts('dy')})
    assert not s.accounts.release_verified_manual(s.ids[0])


@pytest.mark.parametrize('protocol', [1, 2])
def test_verification_defer_projects_interrupted_preserving_analysis(protocol):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    changes = []
    original = {'status': 'running', 'crawl_status': 'running', 'analysis_status': 'completed'}
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker._collection_recovery_enabled = lambda run: True
    worker._lease = lambda run: nullcontext(SimpleNamespace(assert_owned=lambda: None))
    worker.execution_adapter = SimpleNamespace(job_store=SimpleNamespace(
        get=lambda job: dict(original), update=lambda job, **kw: changes.append(kw)))
    worker.store = SimpleNamespace(mark_interrupted=lambda *a, **kw: kw)
    result = worker._interrupt_collection_recovery(SimpleNamespace(id='run',claim_token='claim',job_id='job'),
                                                   RecoveryDeferred('platform_verification_required'))
    assert changes == [{'status': 'interrupted', 'crawl_status': 'interrupted'}]
    assert result['error_code'] == 'collection_recovery_platform_verification_required'
    assert original['analysis_status'] == 'completed'


@pytest.mark.parametrize('protocol', [1, 2])
def test_pipeline_verification_preserves_original_job_instead_of_failed(pool_setup, tmp_path, monkeypatch, protocol):
    import json
    from types import SimpleNamespace
    from tests.test_triage_account_rotation import _run_pipeline, RotationCrawler
    from backend.audit_agent import pipeline as module
    from backend.audit_agent import ordinary_collection_recovery, geographic_collection_recovery
    from backend.audit_agent.crawler_adapter import CrawlerVerificationError
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from backend.task_admission.execution import execution_context
    s = pool_setup
    from backend.audit_agent import crawler_route
    monkeypatch.setattr(crawler_route, 'require_direct_investigation_policy', lambda: None)
    import time
    s.health.deadline = time.monotonic()+120
    with s.admission.connect() as db:
        payload = dict(platform='dy',crawl_mode='search',collection_recovery_protocol=protocol)
        if protocol == 2: payload['geographic_plan'] = {'fixture':True}
        db.execute("UPDATE task_admissions SET job_id='job-rot',payload_json=?", (json.dumps(payload),))
    monkeypatch.setattr(module,'crawler_account_store',s.accounts)
    monkeypatch.setattr(module,'auth_state_cipher',s.pool.cipher)
    def challenge(pipeline, request, root, **kwargs):
        kwargs['check']()
        module.job_store.update_control('job-rot', kept_progress={'keyword':'done','receipt':'kept'})
        error = CrawlerVerificationError('offline verification')
        error.account_risk_recorded = True
        raise error
    monkeypatch.setattr(ordinary_collection_recovery,'create_ordinary_recovery',challenge)
    monkeypatch.setattr(geographic_collection_recovery,'create_geographic_recovery',challenge)
    original = module.AuditPipeline.run
    def invoke(pipeline, request, *args, **kwargs):
        pipeline._execution_health=s.health
        pipeline._geographic_lease_fence=lambda:None
        if protocol == 2:
            config=dict(vars(request),_verified_audit_config_revision_id='',_verified_geographic_binding={'fixture':True})
            pipeline._m3_snapshot_validator=lambda:config
        return original(pipeline, request, *args, **kwargs)
    monkeypatch.setattr(module.AuditPipeline,'run',invoke)
    with execution_context(s.admission,'run','claim'), pytest.raises(RecoveryDeferred) as caught:
        _run_pipeline(SimpleNamespace(tmp=tmp_path),monkeypatch,RotationCrawler(),s.accounts.get(s.ids[0]),
            auto_analyze=True,analyze_limit=2,max_total_notes=2,collect_media=False,
            **({'geographic_plan':{'fixture':True}} if protocol==2 else {}))
    assert caught.value.reason=='platform_verification_required'
    job=module.job_store.get('job-rot')
    assert job['status']!='failed'
    assert job['control']['kept_progress']=={'keyword':'done','receipt':'kept'}
