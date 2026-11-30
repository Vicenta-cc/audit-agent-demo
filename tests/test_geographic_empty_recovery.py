import pytest
from test_geographic_unified_recovery import make_geo, Producer
from test_geographic_mention_pipeline import confirmed
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_on_demand_accounts import pool_setup
from test_collection_recovery_runner import setup as recovery_setup

@pytest.mark.parametrize('phase', ['search', 'detail'])
def test_geographic_empty_uses_shared_retry_rotation_and_keeps_attempts(make_geo, phase):
    s, make = make_geo
    class EmptyThenGood(Producer):
        def run_search(self, **kw):
            output = super().run_search(**kw)
            if phase == 'search' and len(self.searches) <= 4:
                output.contents = []
            return output
        def run_detail(self, **kw):
            output = super().run_detail(**kw)
            if phase == 'detail' and len(self.details) <= 4:
                output.contents = []
            return output
    producer = EmptyThenGood()
    geo, model = make(producer)
    report, output = geo.run()
    assert report['handed_off'] == 1 and output.contents
    calls = producer.searches if phase == 'search' else producer.details
    assert len(calls) == 5
    assert calls[0]['account_id'] == calls[1]['account_id']
    assert calls[2]['account_id'] == calls[3]['account_id']
    assert len({c['account_id'] for c in calls}) == 3
    assert len(model.calls) == 1
    state = s.recovery.snapshot()
    assert sum(a.get('read_result', {}).get('empty_output') is True for a in state['attempts'].values()) == 4
    if phase == 'detail':
        attempts = list(geo.execution.snapshot()['attempts'].values())
        assert sum(a['status'] == 'recovery_failed' for a in attempts) == 4
        assert len({a['occurrence_id'] for a in attempts}) == 1
    before = (len(producer.searches),len(producer.details))
    geo.run()
    assert before == (len(producer.searches),len(producer.details))

@pytest.mark.parametrize('phase', ['search', 'detail'])
def test_geographic_verification_uses_existing_rotation(make_geo, phase):
    import json
    import os
    from dataclasses import asdict
    from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
    s, make = make_geo
    class VerificationThenGood(Producer):
        def receipt(self, kw, failed):
            op = current_read_operation()
            calls = self.searches if phase == 'search' else self.details
            if op.identity.phase != phase or len(calls) > 2:
                return super().receipt(kw, False)
            op.environment(kw['account_id'])
            receipt = dict(version=1, identity=asdict(op.identity), status='failed',
                kind='verification', scope='account', code='ACCOUNT_VERIFY', cleanup_complete=True,
                producer_phase=phase, internal_startup_retries=0, effect='read')
            os.write(op.pass_fds[0], json.dumps(receipt).encode())
            op.capture_after_drain()
            op._adapter_returned = True
            raise CrawlerReadError(op)
    producer = VerificationThenGood()
    geo, model = make(producer)
    report, output = geo.run()
    assert report['handed_off'] == 1 and output.contents
    calls = producer.searches if phase == 'search' else producer.details
    assert len(calls) == 3 and len({c['account_id'] for c in calls}) == 3
    assert len(model.calls) == 1
    if phase == 'detail':
        attempts = list(geo.execution.snapshot()['attempts'].values())
        assert sum(a['status'] == 'recovery_failed' for a in attempts) == 2
        assert len({a['occurrence_id'] for a in attempts}) == 1
