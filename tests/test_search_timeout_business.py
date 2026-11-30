"""Search timeout recovery reaches existing ordinary and geographic handoffs offline."""
from dataclasses import asdict
import json
import os

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_ordinary_recovery_pipeline import business
from tests.test_geographic_unified_recovery import (
    make_geo, confirmed, recovery_setup, creation_stack, content, Producer,
)
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


def assert_retry_then_three_accounts(accounts, first, r):
    assert len(accounts) == 2 * (r + 1) + 1
    assert accounts[:r + 1] == [first] * (r + 1)
    assert accounts[r + 1:2 * (r + 1)] == [accounts[r + 1]] * (r + 1)
    assert len(set(accounts)) == 3


def test_ordinary_search_timeout_preserves_keyword_and_completed_delivery(business):
    s = business
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    s.search_failures = ['search_timeout'] * (2 * (r + 1))
    output = s.invoke()
    searches = [account for phase, account, _ in s.calls if phase == 'search']
    assert_retry_then_three_accounts(searches, s.ids[0], r)
    assert {word for _, _, word in s.calls} == {'词A'}
    assert s.calls[-1][0] == 'detail'
    assert s.progress.load_keyword(1, '词A')['completed']
    assert s.scoring == ['one'] and len(s.deliveries) == 1
    assert len(output.contents) == 1 and output.contents[0]['media_ready']
    state = s.recovery.snapshot()
    assert state['local_retries'] == 2 * r and state['auth_failures'] == 0
    assert state['launches'] == len(searches) + 1
    assert s.invoke().contents == output.contents
    assert len(s.calls) == state['launches'] and len(s.deliveries) == 1


def test_geographic_search_timeout_reaches_report_handoff(make_geo):
    s, make = make_geo
    r = s.recovery.snapshot()['plan']['short_retry_limit']

    class TimeoutProducer(Producer):
        def receipt(self, kw, failed):
            op = current_read_operation()
            if op.identity.phase != 'search' or len(self.searches) > 2 * (r + 1):
                return super().receipt(kw, failed)
            op.environment(kw['account_id'])
            receipt = dict(version=1, identity=asdict(op.identity), status='failed',
                kind='search_timeout', scope='unknown', code='READ_TIMEOUT',
                cleanup_complete=True, producer_phase='search', internal_startup_retries=0, effect='read')
            os.write(op.pass_fds[0], json.dumps(receipt).encode())
            op.capture_after_drain()
            op._adapter_returned = True
            raise CrawlerReadError(op)

    producer = TimeoutProducer()
    geo, model = make(producer)
    report, output = geo.run()
    assert_retry_then_three_accounts([kw['account_id'] for kw in producer.searches], s.ids[0], r)
    assert report['handed_off'] == 1 and output.contents[0]['aweme_id'] == 'p'
    assert len(model.calls) == 1 and len(producer.details) == 1
    capture = next(q['capture'] for q in geo.execution.snapshot()['queries'].values() if q.get('occurrences'))
    assert capture['account_id'] == producer.searches[-1]['account_id']
    state = s.recovery.snapshot()
    assert state['local_retries'] == 2 * r and state['auth_failures'] == 0
    assert state['launches'] == len(producer.searches) + len(producer.details)
    assert geo.run()[0] == report
    assert len(producer.searches) + len(producer.details) == state['launches']
