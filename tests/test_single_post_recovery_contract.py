"""Single-target factory uses the ordinary durable pool and budget unchanged."""
import json
from types import SimpleNamespace

import pytest

from test_on_demand_accounts import pool_setup
from test_ordinary_collection_recovery import setup as factory_setup
from backend.audit_agent import ordinary_collection_recovery as factory
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.ordinary_recovery_progress import ProgressConflict
from backend.investigation_creation.errors import LeaseLostError
from backend.task_admission import resources


@pytest.fixture
def detail(factory_setup, monkeypatch):
    s = factory_setup
    s.request = SimpleNamespace(platform='dy', crawl_mode='detail',
        post_url='https://www.douyin.com/video/7123456789012345678',
        max_notes=1, max_total_notes=1, analyze_limit=1, max_comments=10,
        collect_comments=True, collect_media=True, get_sub_comment=False,
        max_concurrency=2, max_items_per_minute=5)
    s.payload = dict(vars(s.request), collection_recovery_protocol=1)
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(s.payload),))
    monkeypatch.setattr(resources.settings, 'triage_mode', 'off')
    s.call = lambda: factory.create_ordinary_recovery(s.pipeline, s.request, s.root,
        1, 1, 2, s.ids[0], s.health.checkpoint, None, None)
    return s


def test_detail_first_freezes_one_work_and_real_pool_without_scoring(detail):
    s = detail
    with resources.account_lease('dy', s.ids[1], account_store=s.accounts) as held:
        assert held
        runner, progress, contract = s.call()
    assert contract['crawl_mode'] == 'detail'
    assert contract['content_key'] == '7123456789012345678'
    assert contract['budget_plan']['work_units'] == 1
    assert set(contract['budget_plan']['eligible_accounts']) == set(s.ids)
    assert contract['startup_retries'] == 2
    assert not {'terms', 'mode', 'scoring_settings', 'candidate_count'} & contract.keys()
    assert runner.recovery.snapshot()['launch_limit'] == 9
    assert runner.pool.accounts is s.accounts
    assert list(progress.root.iterdir()) == [progress.root/'contract.json']


def test_detail_resume_settings_config_change_no_rescan_or_refill(detail, monkeypatch):
    s = detail
    first = s.call()[2]
    # Account scans and producer defaults are initial-contract inputs only.
    monkeypatch.setattr(s.accounts, 'available_accounts', lambda *a: pytest.fail('rescanned pool'))
    (s.crawler_root/'config/dy_config.py').write_text('DY_PAGE_LOAD_RETRIES = 999')
    monkeypatch.setattr(resources.settings, 'triage_mode', 'compare')
    monkeypatch.setattr(resources.settings, 'triage_candidates_per_keyword', 999)
    before = s.recovery.snapshot()
    assert s.call()[2] == first
    assert s.recovery.snapshot() == before


@pytest.mark.parametrize('field,value', [('post_url', 'https://www.douyin.com/video/7123456789012345679'),
    ('max_comments', 11), ('collect_media', False), ('get_sub_comment', True)])
def test_detail_rejects_payload_request_mismatch(detail, field, value):
    s = detail
    s.call()
    before = s.recovery.snapshot()
    setattr(s.request, field, value)
    with pytest.raises((ValueError, RecoveryDeferred)):
        s.call()
    assert s.recovery.snapshot() == before


def test_detail_contract_tamper_and_missing_contract_never_refills(detail):
    s = detail
    _, progress, _ = s.call()
    before = s.recovery.snapshot()
    path = progress.root/'contract.json'
    data = json.loads(path.read_text())
    data['contract']['content_key'] = 'other'
    path.write_text(json.dumps(data))
    with pytest.raises(ProgressConflict):
        s.call()
    path.unlink()
    with pytest.raises(RecoveryDeferred) as stopped:
        s.call()
    assert stopped.value.reason == 'ordinary_frozen_contract_missing'
    assert s.recovery.snapshot() == before


def test_detail_claim_replacement_is_fenced(detail):
    s = detail
    s.call()
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement'")
    with pytest.raises(LeaseLostError):
        s.call()


def test_search_requested_contract_serialized_golden(factory_setup):
    s = factory_setup
    expected = dict(terms=['cat', 'dog'], per_keyword=2, detail_comments=10,
        collect_comments=True, collect_media=True, start_page=1, max_total_notes=3,
        crawler_concurrency=2, max_items_per_minute=5, get_sub_comment=False,
        search_sort='general', library_ids=['library'], lexicon_category='category',
        prompt_profile_snapshot={'version': 'one'})
    contract = factory._requested_contract(s.request, 1, 3, 2)
    assert json.dumps(contract) == json.dumps(expected)
    assert factory._work_units(contract) == 6


def test_detail_spent_budget_resume_never_refills(detail):
    from backend.audit_agent.collection_recovery import Effect, Outcome
    from backend.audit_agent.collection_recovery_store import RecoveryBlocked
    s = detail
    runner, _, _ = s.call()
    ledger = runner.recovery
    def prepare(token):
        return ledger.prepare(token, account_id=s.ids[0], auth_generation='generation-A',
            route_id='route', incident_id='detail', phase='detail', effect=Effect.READ, now_ms=100)
    for index in range(9):
        token = f'attempt-{index}'
        prepare(token)
        ledger.settle(f'settle-{index}', token, outcome=Outcome.COMMITTED,
            evidence_ref='offline receipt', old_operation_ended=True, reconciled=True)
    before = ledger.snapshot()
    assert before['launches'] == before['launch_limit'] == 9
    assert s.call()[0].recovery.snapshot() == before
    with pytest.raises(RecoveryBlocked, match='launch budget exhausted'):
        prepare('extra')
    assert ledger.snapshot() == before


def test_detail_frozen_parameters_change_even_with_matching_admission_rejected(detail):
    s = detail
    s.call()
    before = s.recovery.snapshot()
    s.request.max_comments = s.payload['max_comments'] = 11
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(s.payload),))
    with pytest.raises(ValueError, match='business contract changed'):
        s.call()
    assert s.recovery.snapshot() == before


def test_detail_rehashed_plan_tamper_disagrees_with_ledger(detail):
    from backend.audit_agent.ordinary_recovery_progress import _hash
    s = detail
    _, progress, _ = s.call()
    before = s.recovery.snapshot()
    path = progress.root/'contract.json'
    data = json.loads(path.read_text())
    data['contract']['startup_retries'] = 3
    data['contract']['budget_plan']['short_retry_limit'] = 3
    data['contract_hash'] = _hash(data['contract'])
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='ledger and business budget disagree'):
        s.call()
    assert s.recovery.snapshot() == before
