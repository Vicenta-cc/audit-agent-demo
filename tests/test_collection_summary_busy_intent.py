"""Read-only completion guard over private BUSY intent and SQLite evidence."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_busy_intent import make_intent
from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.pipeline import AuditPipeline
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup


def publish(s, run_id=None):
    intent = make_intent(run_id or s.recovery.run_id, 'old-claim', 'never-replay',
                         'a' * 64, 'busy-wait:' + 'b' * 32, 1000)
    s.runner.busy_intents.persist(intent)
    return intent


def read(s, **kwargs):
    return read_recovery_summary(s.recovery, None, check=lambda: None,
                                busy_root=s.runner.root, **kwargs)


@pytest.mark.parametrize('geographic', [None, {'queries': {}}])
@pytest.mark.parametrize('accounted', [False, True])
def test_summary_requires_exact_accounting_without_writes(setup, monkeypatch, geographic, accounted):
    s = setup
    intent = publish(s)
    if accounted:
        s.recovery.reconcile_busy_intent(intent)
    before = s.recovery.snapshot()
    files = {p: p.read_bytes() for p in s.runner.root.rglob('*') if p.is_file()}
    monkeypatch.setattr(s.recovery, '_mutate', lambda *a, **k: pytest.fail('summary mutated state'))
    monkeypatch.setattr(s.runner, 'read', lambda *a, **k: pytest.fail('summary launched producer'))
    if accounted:
        assert read(s, geographic=geographic)['wait_used_ms'] == 1000
    else:
        with pytest.raises(RecoveryDeferred):
            read(s, geographic=geographic)
    assert s.recovery.snapshot() == before
    assert {p: p.read_bytes() for p in s.runner.root.rglob('*') if p.is_file()} == files
    assert s.calls == []


@pytest.mark.parametrize('kind', ['partial', 'corrupt', 'wrong_run', 'symlink', 'wrong_hash', 'bad_result'])
def test_untrusted_evidence_defers(setup, kind):
    s = setup
    intent = publish(s)
    directory = s.runner.root / 'busy-intents'
    file = directory / (intent['event_token'] + '.json')
    if kind == 'partial':
        (directory / '.pending-test').write_text('{')
    elif kind == 'corrupt':
        file.write_text('{')
    elif kind == 'wrong_run':
        file.write_text(json.dumps({**intent, 'run_id': 'other'}))
    elif kind == 'symlink':
        file.unlink()
        file.symlink_to(s.runner.root / 'missing')
    else:
        s.recovery.reconcile_busy_intent(intent)
        import sqlite3
        with sqlite3.connect(s.recovery.db_path) as db:
            if kind == 'wrong_hash':
                db.execute('UPDATE collection_recovery_receipts SET payload_hash=?', ('c' * 64,))
            else:
                db.execute('UPDATE collection_recovery_receipts SET result=?', (json.dumps({'busy_charged_ms': True}),))
    with pytest.raises(RecoveryDeferred):
        read(s)
    assert s.calls == []


def test_missing_legacy_root_stays_missing_and_symlink_root_rejected(setup):
    s = setup
    missing = s.runner.root / 'missing' / 'reads'
    assert read_recovery_summary(s.recovery, None, check=lambda: None, busy_root=missing)['wait_used_ms'] == 0
    assert not missing.parent.exists()
    alias = s.runner.root / 'alias'
    alias.symlink_to(s.runner.root, target_is_directory=True)
    with pytest.raises(RecoveryDeferred):
        read_recovery_summary(s.recovery, None, check=lambda: None, busy_root=alias)


def test_journal_arriving_during_snapshot_defers(setup, monkeypatch):
    s = setup
    snapshot = s.recovery._snapshot
    def racing_snapshot():
        state = snapshot()
        publish(s)
        return state
    monkeypatch.setattr(s.recovery, '_snapshot', racing_snapshot)
    with pytest.raises(RecoveryDeferred):
        read(s)


@pytest.mark.parametrize('geographic', [False, True])
def test_live_pipeline_wires_guard(setup, geographic):
    s = setup
    publish(s)
    pipeline = AuditPipeline.__new__(AuditPipeline)
    pipeline._collection_recovery_runner = s.runner
    pipeline._geographic_recovery_enabled = geographic
    pipeline._assert_execution_health = lambda: None
    with pytest.raises(RecoveryDeferred):
        pipeline._collection_recovery_summary(None)


@pytest.mark.parametrize('protocol', [1, 2])
def test_verified_adapter_completion_path_checks_known_journal(setup, monkeypatch, protocol):
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    import backend.investigation_creation.adapters as adapters
    import backend.investigation_creation.execution_health as health_module
    import backend.task_admission.execution as execution_module
    s = setup
    job_id = 'private-job'
    outputs = s.runner.root / 'outputs'
    root = outputs / job_id / 'crawler' / ('ordinary_recovery' if protocol == 1 else 'geographic_recovery') / 'reads'
    root.mkdir(parents=True)
    from backend.audit_agent.collection_busy_intent import BusyIntentJournal
    intent = make_intent('run', 'old-claim', 'never-replay', 'a'*64, 'busy-wait:'+'b'*32, 1000)
    BusyIntentJournal(root, 'run').persist(intent)
    payload = {'platform': 'dy', 'crawl_mode': 'search', 'collection_recovery_protocol': protocol}
    admission = SimpleNamespace(enabled=True, db_path=s.recovery.db_path,
        for_task=lambda _: {'payload_json': json.dumps(payload), 'kind': 'investigation', 'owner_id': 'owner'})
    store = SimpleNamespace(db_path=s.recovery.db_path, admission=admission)
    health = SimpleNamespace(run_id='run', claim_token='claim', store=store,
        checkpoint=lambda: None, check=lambda: None)
    monkeypatch.setattr(health_module, 'current_health', lambda: health)
    monkeypatch.setattr(execution_module, 'current_execution', lambda: (admission, 'run', 'claim'))
    monkeypatch.setattr(execution_module, 'assert_collection_task', lambda *a: None)
    monkeypatch.setattr(adapters, 'settings', SimpleNamespace(outputs_dir=outputs))
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.creation_store = store
    adapter.job_store = SimpleNamespace(update_control=lambda *a, **k: pytest.fail('published summary'))
    adapter.verify_run_job = lambda run: dict(platform='dy', crawl_mode='search',
        geographic_plan={'plan': 1} if protocol == 2 else None, _verified_geographic_binding={})
    run = SimpleNamespace(id='run', claim_token='claim', job_id=job_id, owner_principal='owner')
    with pytest.raises(RecoveryDeferred) as caught:
        adapter.refresh_collection_recovery_summary(run)
    assert caught.value.reason == 'recovery_summary_reconciliation_required'
    assert s.recovery.snapshot()['wait_used_ms'] == 0
    assert s.calls == []
