"""Real factory/pipeline budget regressions using private DBs and typed READs."""
from collections import Counter
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_ordinary_recovery_pipeline import business
from tests.test_ordinary_collection_recovery import setup as factory_setup
from backend.audit_agent import ordinary_collection_recovery as factory
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


def test_real_factory_empty_details_reach_third_keyword_and_resume_without_refill(business, tmp_path, monkeypatch):
    s = business
    for account in s.ids[1:]:
        s.auth.unregister_crawler_account(account)
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(dict(
            platform='dy', crawl_mode='search', collection_recovery_protocol=1)),))
    s.pipeline._admission_execution = (s.admission, 'run', 'claim')
    s.pipeline._recovery_route_operation = s.route
    s.pipeline.crawler.account_store = s.accounts
    s.pipeline.crawler.media_crawler_dir = Path(os.environ['MEDIACRAWLER_DIR'])
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'triage_mode', 'select')
    request = SimpleNamespace(platform='dy', crawl_mode='search', keyword='first,second,third',
        max_notes=1, max_comments=0, collect_comments=False, collect_media=False)
    def reopen():
        s.runner, s.progress, s.contract = factory.create_ordinary_recovery(s.pipeline, request,
            tmp_path/'real-factory', 1, 1, 1, s.ids[0], s.health.checkpoint, None, None)
        s.runner.pool.cipher = s.pool.cipher
    reopen()
    counts = Counter()
    def read(phase, kw, key='one'):
        word = kw.get('keyword', kw.get('source_keyword'))
        counts[phase, word] += 1
        s.events.append(('read', kw['account_id']))
        op = current_read_operation()
        op.environment(kw['account_id'])
        failed = counts[phase, word] <= 2
        receipt = dict(version=1, identity=asdict(op.identity), status='failed' if failed else 'success',
            kind='search_timeout' if failed else 'empty', scope='unknown',
            code='PAGE_INITIALIZATION_TIMEOUT' if failed else 'READ_COMPLETE', cleanup_complete=True,
            producer_phase='homepage' if failed else phase, internal_startup_retries=0, effect='read')
        os.write(op.pass_fds[0], json.dumps(receipt).encode())
        op.capture_after_drain()
        op._adapter_returned = True
        if failed:
            raise CrawlerReadError(op)
        contents = ([dict(aweme_id=word, desc='candidate', source_keyword=word)]
                    if phase == 'search' or word == 'third' else [])
        return CrawlOutput('dy', contents, [], Path(kw['save_root']))
    s.pipeline.crawler.read = read
    # Simulate a process boundary after two empty keywords, preserving all state.
    save = s.progress.save_keyword
    def pause(index, word, state):
        save(index, word, state)
        if word == 'second' and state.get('completed'):
            raise RecoveryDeferred('offline_process_boundary')
    monkeypatch.setattr(s.progress, 'save_keyword', pause)
    with pytest.raises(RecoveryDeferred) as stopped:
        s.invoke()
    assert stopped.value.reason == 'offline_process_boundary'
    before = s.runner.recovery.snapshot()
    assert before['plan']['work_units'] == 6 and before['plan']['short_retry_limit'] == 2
    assert before['launch_limit'] == 18 and before['launches'] == 12
    reopen()
    assert s.runner.recovery.snapshot() == before
    result = s.invoke()
    assert [item['aweme_id'] for item in result.contents] == ['third']
    assert counts == Counter({(phase, word): 3 for phase in ('search', 'detail')
                              for word in ('first', 'second', 'third')})
    assert all(s.progress.load_keyword(index, word)['completed']
               for index, word in enumerate(('first', 'second', 'third'), 1))
    exhausted = s.runner.recovery.snapshot()
    assert exhausted['launches'] == exhausted['launch_limit'] == 18
    reopen()
    assert s.runner.recovery.snapshot() == exhausted
    assert s.invoke().contents == result.contents
    assert s.runner.recovery.snapshot() == exhausted
    assert len(s.deliveries) == 1


@pytest.mark.parametrize('ledger_frozen', [True, False])
def test_legacy_underbudget_contract_is_blocked_without_mutation(factory_setup, monkeypatch, ledger_frozen):
    s = factory_setup
    with monkeypatch.context() as patch:
        patch.setattr(factory, '_work_units', lambda c: len(c['terms']) + min(
            c['max_total_notes'], len(c['terms']) * c['per_keyword']))
        if ledger_frozen:
            s.call()
        else:
            patch.setattr(CollectionRecoveryStore, '_commit',
                lambda *args: (_ for _ in ()).throw(OSError('unknown freeze')))
            with pytest.raises(RecoveryDeferred):
                s.call()
    path = s.root/'ordinary_recovery/progress/contract.json'
    before_file, before_ledger = path.read_bytes(), s.recovery.snapshot()
    assert json.loads(before_file)['contract']['budget_plan']['work_units'] == 5
    for _ in range(2):
        with pytest.raises(ValueError, match='legacy budget undercounts detail work; reconciliation required'):
            s.call()
    assert path.read_bytes() == before_file
    assert s.recovery.snapshot() == before_ledger


def test_legacy_equal_bound_contract_remains_compatible(factory_setup, monkeypatch):
    s = factory_setup
    s.request.keyword = 'single'
    with monkeypatch.context() as patch:
        patch.setattr(factory, '_work_units', lambda c: len(c['terms']) + min(
            c['max_total_notes'], len(c['terms']) * c['per_keyword']))
        original = s.call()[2]
    before = s.recovery.snapshot()
    assert s.call()[2] == original
    assert s.recovery.snapshot() == before
