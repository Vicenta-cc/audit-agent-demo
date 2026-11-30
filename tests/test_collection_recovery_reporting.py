from copy import deepcopy
import json
import sqlite3

import pytest
from backend.audit_agent.collection_recovery_reporting import (
    summarize_recovery, validate_recovery_summary, recovery_completeness,
)
from backend.reporting.integration_source import build_immutable_snapshot
from tests.test_pass_report import seed_audit, legacy_pass_runtime


def ledger():
    return dict(plan={'protocol_version': 1}, launches=3, local_retries=1,
                auth_failures=1, wait_used_ms=1200, busy_scans=2, active_wait=None,
                attempts={
                    'z': dict(sequence=1, account_id='SECRET-A', work_id='w', status='settled',
                              read_result={'receipt': {'status': 'failed'}},
                              disposition={'action': 'wait_and_resume', 'reason': 'database_busy'},
                              disposition_resolution={'evidence_ref': '/secret/path'}),
                    'a': dict(sequence=3, account_id='SECRET-B', work_id='w', status='settled',
                              read_result={'receipt': {'status': 'success'}}),
                    'b': dict(sequence=2, account_id='SECRET-B', work_id='other', status='settled',
                              read_result={'receipt': {'status': 'success'}})})


def geographic():
    return {'queries': {'q': {'capture': {'continuation': {
        'session_id': 'private-session', 'continuity': {'mode': 'restart_degraded',
        'reason': 'cursor_rejected', 'source_session_id': 'private-old'}}}}}}


def test_sequence_work_binding_privacy_and_no_mutation():
    state = ledger(); original = deepcopy(state)
    summary = summarize_recovery(state)
    assert summary['account_switches'] == 1
    assert summary['recovered_work_count'] == 1
    assert summary['pending_reasons'] == []
    assert summary['continuity']['degraded_sessions'] == 0
    assert state == original
    assert 'SECRET' not in json.dumps(summary) and '/secret' not in json.dumps(summary)
    state['attempts']['a']['work_id'] = 'unrelated'
    assert summarize_recovery(state)['recovered_work_count'] == 0


def test_pending_and_resolved_dispositions():
    state = ledger(); state['attempts']['z'].pop('disposition_resolution')
    state['attempts']['a']['status'] = 'unknown'
    state['active_wait'] = {'reason': '/secret'}
    summary = summarize_recovery(state)
    assert summary['pending_reasons'] == ['active_wait', 'database_busy', 'pending_attempt']
    assert summary['recovered_work_count'] == 0
    state['attempts']['z']['disposition'] = {'action': 'stop_or_defer', 'reason': '/secret'}
    assert summarize_recovery(state)['stop_reasons'] == ['other']


def test_only_real_continuation_degrades_and_deduplicates_session():
    geo = geographic(); geo['queries']['q2'] = deepcopy(geo['queries']['q'])
    summary = summarize_recovery(ledger(), geo)
    assert summary['continuity'] == {'degraded_sessions': 1, 'reasons': ['cursor_rejected']}
    disclosure = recovery_completeness([summary])
    assert '可能重复或漏采' in ''.join(disclosure['paragraphs'])
    assert 'private' not in json.dumps(summary)


@pytest.mark.parametrize('change', [lambda s: s.update(version=2), lambda s: s.update(account_id='secret'),
    lambda s: s.update(launches=True), lambda s: s.update(local_retries=-1),
    lambda s: s.update(stop_reasons=['secret']), lambda s: s.update(account_switches=100)])
def test_invalid_public_summary_rejected(change):
    summary = summarize_recovery(ledger()); change(summary)
    with pytest.raises(ValueError):
        validate_recovery_summary(summary)


def test_untrustworthy_sequence_rejected():
    state = ledger(); state['attempts']['a']['sequence'] = 1
    with pytest.raises(ValueError):
        summarize_recovery(state)


def test_freeze_projection_manifest_and_tamper(tmp_path):
    source, store = seed_audit(tmp_path)
    old = build_immutable_snapshot(source, 'new-search-task')
    assert 'collection_recovery' not in old.statistics
    summary = summarize_recovery(ledger(), geographic())
    with sqlite3.connect(source.db_path) as db:
        db.execute('UPDATE jobs SET control=? WHERE id=?',
                   (json.dumps({'collection_recovery': summary}), 'new-search-task'))
    frozen = build_immutable_snapshot(source, 'new-search-task')
    assert frozen.snapshot_hash != old.snapshot_hash
    result = legacy_pass_runtime(store).generate('new-search-task', source=source,
        model_client=None, checkpoint_path=tmp_path / 'checkpoint.sqlite3')
    manifest = store.get_source_snapshot(result.report_version_id)
    assert manifest['statistic_inputs'][-1]['summaries'] == [summary]
    assert store.save_source_snapshot({**manifest, "snapshot_id": manifest["id"]}) == manifest
    from hermes_m0.real_report_repository import _load_report_graph, PublishedReportLoadError
    with sqlite3.connect(store.db_path) as db:
        db.row_factory = sqlite3.Row
        content_hash = db.execute('SELECT content_hash FROM report_versions WHERE id=?',
                                  (result.report_version_id,)).fetchone()[0]
        expected = dict(report_version_id=result.report_version_id, expected_content_hash=content_hash,
                        expected_snapshot_hash=manifest['snapshot_hash'])
        assert _load_report_graph(db, **expected)
    restored = store.load_immutable_snapshot(result.report_version_id)
    assert restored.snapshot_hash == manifest['snapshot_hash']
    view = store.get_presentation_projection(result.report_version_id)
    assert view['statistics']['collection_recovery'] == [summary]
    assert '可能重复或漏采' in ''.join(view['investigation_summary']['paragraphs'])
    with sqlite3.connect(source.db_path) as db:
        db.execute('UPDATE jobs SET control=?', ('{}',))
    assert store.get_presentation_projection(result.report_version_id) == view

    with sqlite3.connect(store.db_path) as db:
        db.execute('DROP TRIGGER report_snapshots_no_update')
        statistics = deepcopy(manifest['statistics'])
        statistics['collection_recovery'][0]['wait_used_ms'] += 1
        db.execute('UPDATE report_source_snapshots SET statistics_json=? WHERE report_version_id=?',
                   (json.dumps(statistics), result.report_version_id))
    with sqlite3.connect(store.db_path) as db:
        db.row_factory = sqlite3.Row
        with pytest.raises(PublishedReportLoadError, match='Snapshot hash'):
            _load_report_graph(db, **expected)
    from backend.reporting.errors import ReportGenerationError
    with pytest.raises(ReportGenerationError, match='hash'):
        store.load_immutable_snapshot(result.report_version_id)


def test_missing_posts_still_read_job_summary(tmp_path):
    source, _ = seed_audit(tmp_path)
    summary = summarize_recovery(ledger())
    with sqlite3.connect(source.db_path) as db:
        db.execute('UPDATE jobs SET control=? WHERE id=?',
                   (json.dumps({'collection_recovery': summary}), 'new-search-task'))
    assert source.collection_recovery('new-search-task', []) == [summary]


@pytest.mark.parametrize('kind,reason', [('verification', 'platform_verification_required'),
    ('exit_changed', 'fixed_exit_not_valid'), ('cancelled', 'execution_not_valid'),
    ('execution_lost', 'execution_not_valid')])
def test_receipt_hard_stop_without_disposition(kind, reason):
    state = ledger()
    attempt = state['attempts']['a']
    attempt.update(status='pending', read_result={'receipt': {'status': 'failed', 'kind': kind}})
    summary = summarize_recovery(state)
    assert summary['stop_reasons'] == [reason]
    assert summary['pending_reasons'] == ['pending_attempt']
    assert recovery_completeness([summary])['stopped'] is True


@pytest.mark.parametrize('tamper', [None, 'account', 'attempt', 'incident', 'token'])
def test_untyped_verification_notification_begin_is_identity_bound(tamper):
    from backend.audit_agent.collection_recovery_runner import _key
    state = ledger()
    begin = _key('verification-notify', 'a', 'begin')
    identity = {'attempt_id': 'a', 'account_id': 'SECRET-B'}
    if tamper == 'account':
        identity['account_id'] = 'wrong'
    if tamper == 'attempt':
        identity['attempt_id'] = 'wrong'
    progress = dict(progress_id=begin, incident_id='verification-notify:a',
                    evidence_ref=json.dumps(identity, sort_keys=True, separators=(',', ':')))
    if tamper == 'incident':
        progress['incident_id'] = 'wrong'
    state['progress_ids'] = {begin if tamper != 'token' else 'wrong': progress}
    summary = summarize_recovery(state)
    assert summary['stop_reasons'] == (['platform_verification_required'] if tamper is None else [])
    assert 'SECRET' not in json.dumps(summary)
