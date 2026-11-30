"""Ordinary timeout partials retain source identities through detail delivery."""
from copy import deepcopy
from pathlib import Path

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_ordinary_recovery_pipeline import business
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import CrawlerReadError
from backend.audit_agent.triage import CandidateScore


def test_timeout_partial_pages_keep_mixed_sources_and_fresh_detail_identity(business):
    s = business
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    s.search_failures = ['search_timeout'] * (2 * (r + 1))
    original = s.pipeline.crawler.read
    sources = {}

    def read(phase, kwargs, key='one'):
        try:
            return original(phase, kwargs, key)
        except CrawlerReadError as error:
            assert phase == 'search'
            account = kwargs['account_id']
            # Repeated retries expose the same completed page, so merge must dedupe.
            content_id = sources.setdefault(account, 'partial-' + str(len(sources)))
            error.partial_output = CrawlOutput('dy', [dict(aweme_id=content_id,
                source_keyword=kwargs['keyword'], collection_route_provenance={'source_account_id': account})],
                [], Path(kwargs['save_root']))
            raise

    s.pipeline.crawler.read = read
    def score(key, rank, *args, **kwargs):
        s.scoring.append(key)
        return CandidateScore(key, rank, 500 if key == 'partial-0' else 300, 'high', 'offline candidate')
    s.pipeline._triage_engine.score = score
    output = s.invoke()
    assert len(sources) == 2
    assert s.scoring == ['partial-0', 'partial-1', 'one']
    assert output.contents[0]['aweme_id'] == 'partial-0'
    assert s.progress.load_keyword(1, '词A')['completed']
    state = s.recovery.snapshot()
    attempts = sorted(state['attempts'].values(), key=lambda a: a['sequence'])
    searches = [a for a in attempts if a['phase'] == 'search']
    details = [a for a in attempts if a['phase'] == 'detail']
    assert len(searches) == 2 * (r + 1) + 1 and len(details) == 1
    assert len({a['account_id'] for a in searches}) == 3
    detail = details[0]
    assert detail['account_id'] == s.calls[-1][1]
    assert detail['read_result']['receipt']['identity']['account_id'] == detail['account_id']
    assert detail['account_operation_token'] not in {a['account_operation_token'] for a in searches}
    assert detail['route_id'] == 'route-' + detail['account_id']
    merged = s.runner.completed_reads('search')[0][2]
    assert [(item['aweme_id'], item.get('collection_route_provenance', {}).get('source_account_id'))
            for item in merged.contents[:2]] == [(key, account) for account, key in sources.items()]
    saved = deepcopy(state['attempts'])
    assert s.invoke().contents == output.contents
    assert s.recovery.snapshot()['attempts'] == saved
    assert len(s.deliveries) == 1
