from tests.test_collection_recovery_reporting import ledger
from backend.audit_agent.collection_recovery_reporting import summarize_recovery


def test_empty_is_recovery_incident_but_not_recovery_success():
    state = ledger()
    state['attempts']['z']['read_result'] = {'receipt': {'status':'success'}, 'empty_output':True}
    assert summarize_recovery(state)['recovered_work_count'] == 1
    state['attempts']['a']['read_result']['empty_output'] = True
    assert summarize_recovery(state)['recovered_work_count'] == 0
    assert state['attempts']['z']['read_result']['receipt']['status'] == 'success'


def test_old_success_receipt_is_not_reinterpreted_as_empty():
    state = ledger()
    state['attempts']['z']['read_result'] = {'receipt': {'status':'success'}}
    assert summarize_recovery(state)['recovered_work_count'] == 0


def verification_state():
    import json
    from backend.audit_agent.collection_recovery_runner import _key
    state = ledger()
    attempt = state['attempts']['z']
    attempt.update(phase='search', payload_hash='hash', account_operation_token='op', auth_generation='generation')
    identity = dict(operation_token='op', account_id=attempt['account_id'], phase='search',
                    attempt_id='z', payload_hash='hash')
    attempt['read_result'] = {'receipt': dict(status='failed', kind='verification', identity=identity,
                                             cleanup_complete=True, effect='read')}
    attempt['disposition'] = dict(action='switch_account', reason='verification')
    state['progress_ids'] = {}
    for phase in ('begin','complete'):
        key = _key('verification-notify','z',phase)
        state['progress_ids'][key] = dict(progress_id=key, incident_id='verification-notify:z',
            evidence_ref=json.dumps({'attempt_id':'z','account_id':attempt['account_id']},sort_keys=True,separators=(',',':')))
    key = _key('verification-isolation', 'z')
    state['progress_ids'][key] = dict(progress_id=key, incident_id='verification-isolation:z',
        evidence_ref=json.dumps({'attempt_id':'z','account_id':attempt['account_id'],
                                'auth_generation':attempt['auth_generation']},sort_keys=True,separators=(',',':')))
    return state


def test_settled_verification_recovery_does_not_claim_task_stopped():
    state = verification_state()
    summary = summarize_recovery(state)
    assert summary['stop_reasons'] == []
    assert summary['recovered_work_count'] == 1
    state['attempts']['z']['status'] = 'pending'
    assert summarize_recovery(state)['stop_reasons'] == ['platform_verification_required']


def test_unconfirmed_or_mismatched_notification_stays_visible():
    from backend.audit_agent.collection_recovery_runner import _key
    for field in ('progress_id','incident_id','evidence_ref'):
        state = verification_state()
        state['progress_ids'][_key('verification-notify','z','complete')][field] = 'wrong'
        assert summarize_recovery(state)['stop_reasons'] == ['platform_verification_required']
