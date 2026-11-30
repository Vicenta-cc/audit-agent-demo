"""Recovery probe uses real temporary SQLite/FD locks; no network or runtime state."""
import json
import sqlite3
import time

import pytest

from backend.audit_agent import crawler_route as routes
from backend.task_admission import execution, resources
from tests.test_camoufox_direct_route import direct  # noqa: F401
from tests.crawler_auth_fixtures import mark_camoufox_login_verified


@pytest.fixture
def incident(direct, monkeypatch, tmp_path):
    accounts, account = direct
    monkeypatch.setattr(routes.settings, 'task_resource_lock_dir', tmp_path / 'locks')
    monkeypatch.setattr(routes.settings, 'crawler_direct_degrade_enabled', False)
    monkeypatch.setattr(routes.settings, 'crawler_proxy_trial_id', '')
    monkeypatch.setattr(routes.settings, 'crawler_proxy_default_id', '')
    monkeypatch.setattr(routes.settings, 'crawler_proxy_pool_ids', ())
    accounts.save_auth_state(account['id'], 'fixture')
    mark_camoufox_login_verified(accounts, account['id'])
    generation = accounts.observe_shared_exit('203.0.113.9', observed_at=time.time(), service_exit=True)['shared_exit_generation']
    accounts.set_route_state(account['id'], state='active', shared_exit_key='203.0.113.9', generation=generation)
    snapshot = routes.resolve_account_route(account['id'], account_store=accounts)
    from tools.bound_proxy import route_health_key
    key = route_health_key(snapshot)

    def write(code='PROXY_TRANSPORT_FAILED'):
        with sqlite3.connect(snapshot.scheduler_db_path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS collection_route_health(proxy_id TEXT,config_revision INTEGER,stop_code TEXT,PRIMARY KEY(proxy_id,config_revision))')
            db.execute('INSERT OR REPLACE INTO collection_route_health VALUES(?,?,?)', (key, snapshot.config_revision, code))

    def read():
        with sqlite3.connect(snapshot.scheduler_db_path) as db:
            return db.execute('SELECT stop_code FROM collection_route_health WHERE proxy_id=?', (key,)).fetchone()

    write()
    monkeypatch.setattr(execution, 'assert_collection_task', lambda *a: {'owner_id': 'owner'})
    probes = []

    def probe(bundle, *, checkpoint):
        checkpoint()
        probes.append(routes.probe_env(bundle)['MEDIACRAWLER_PROXY_PROBE_BUDGET_ID'])
        return routes.route_contract().ProbeReceipt(bundle.snapshot.proxy_id, bundle.snapshot.config_revision,
            'probe', '203.0.113.9', time.time(), generation)

    monkeypatch.setattr(routes, '_run_maintenance_probe', probe)
    kwargs = dict(account_store=accounts, execution=(object(), 'task', 'claim'), job_id='job',
                  checkpoint=lambda: None, expected_exit_id='203.0.113.9', expected_exit_generation=generation)
    return account['id'], kwargs, probes, write, read, probe


def test_fresh_probe_clears_transport_and_absence_requires_another_probe(incident):
    account, kwargs, probes, _, read, _ = incident
    first = json.loads(routes.recover_collection_transport(account, **kwargs))
    assert read() is None
    second = json.loads(routes.recover_collection_transport(account, **kwargs))
    assert len(probes) == 2 and probes[0] == probes[1]
    assert first['exit_id'] == second['exit_id'] == '203.0.113.9'
    assert first['probe_id'] != second['probe_id']
    assert first['claim_digest']


@pytest.mark.parametrize('code', ['PROXY_TRANSPORT_FAILED', 'PROXY_CONNECTION_REFUSED', 'ACCOUNT_CHALLENGE', 'PROXY_AUTH_FAILED'])
def test_new_health_write_during_probe_prevents_cas(incident, monkeypatch, code):
    account, kwargs, _, write, read, original = incident
    def probe(bundle, **options):
        receipt = original(bundle, **options)
        write(code)
        return receipt
    monkeypatch.setattr(routes, '_run_maintenance_probe', probe)
    with pytest.raises(routes.CollectionRouteError, match='PROXY_TRANSPORT_FAILED'):
        routes.recover_collection_transport(account, **kwargs)
    assert read() == (code,)


@pytest.mark.parametrize('reason', ['cancelled', 'fenced', 'revoked'])
def test_lost_authority_after_probe_never_releases_shared_stop(incident, monkeypatch, reason):
    account, kwargs, _, _, read, original = incident
    state = {'denied': False}
    def check(*a):
        if state['denied'] and reason == 'fenced':
            raise RuntimeError(reason)
        return {'owner_id': 'owner'}
    monkeypatch.setattr(execution, 'assert_collection_task', check)
    def fence():
        if state['denied']:
            raise RuntimeError(reason)
    if reason == 'cancelled':
        kwargs['checkpoint'] = fence
    if reason == 'revoked':
        monkeypatch.setattr(routes, 'authorize_route_owner', lambda *a, **kw: fence())
    def mutate(bundle, **options):
        receipt = original(bundle, **options)
        state['denied'] = True
        return receipt
    monkeypatch.setattr(routes, '_run_maintenance_probe', mutate)
    with pytest.raises(RuntimeError, match=reason):
        routes.recover_collection_transport(account, **kwargs)
    assert read() == ('PROXY_TRANSPORT_FAILED',)


def test_account_lock_and_exit_mismatch_prevent_probe(incident):
    account, kwargs, probes, _, read, _ = incident
    handle = resources.acquire_account_handle('dy', account, account_store=kwargs['account_store'])
    try:
        with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
            routes.recover_collection_transport(account, **kwargs)
    finally:
        handle.close()
    with pytest.raises(routes.CollectionRouteError, match='PROXY_EXIT_CHANGED'):
        routes.recover_collection_transport(account, **{**kwargs, 'expected_exit_id': '203.0.113.10'})
    assert not probes and read() == ('PROXY_TRANSPORT_FAILED',)


def test_close_failure_never_clears_stop(incident, monkeypatch):
    account, kwargs, _, _, read, _ = incident
    original = resources.ExecutionLeaseBundle.close
    def close(bundle):
        original(bundle)
        return False
    monkeypatch.setattr(resources.ExecutionLeaseBundle, 'close', close)
    with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
        routes.recover_collection_transport(account, **kwargs)
    assert read() == ('PROXY_TRANSPORT_FAILED',)


def test_pending_old_operation_blocks_probe(incident):
    account, kwargs, probes, _, read, _ = incident
    from backend.audit_agent.account_operation_store import AccountOperationPending, ensure_account_operation_schema
    with kwargs['account_store']._connect() as db:
        ensure_account_operation_schema(db)
        db.execute("INSERT INTO crawler_account_operations(operation_token,account_id,job_id,owner_id,expected_auth_revision,profile_generation,state,created_at) VALUES(?,?,?,?,?,?,?,?)", ('old',account,'job','owner',1,'profile','pending','now'))
    with pytest.raises(AccountOperationPending):
        routes.recover_collection_transport(account, **kwargs)
    assert not probes and read() == ('PROXY_TRANSPORT_FAILED',)

@pytest.mark.parametrize('code', ['ACCOUNT_CHALLENGE', 'PROXY_AUTH_FAILED', 'PROXY_EXPIRED'])
def test_other_stop_codes_are_not_transport_probe_authority(incident, code):
    account, kwargs, probes, write, read, _ = incident
    write(code)
    with pytest.raises(routes.CollectionRouteError, match='PROXY_TRANSPORT_FAILED'):
        routes.recover_collection_transport(account, **kwargs)
    assert not probes and read() == (code,)


@pytest.mark.parametrize('change', ['wrong_exit', 'stale_receipt', 'account_revision'])
def test_probe_cannot_clear_after_receipt_or_binding_change(incident, monkeypatch, change):
    from dataclasses import replace
    account, kwargs, _, _, read, original = incident
    def probe(bundle, **options):
        receipt = original(bundle, **options)
        if change == 'wrong_exit':
            return replace(receipt, ip='203.0.113.10')
        if change == 'stale_receipt':
            return replace(receipt, observed_at=time.time()-routes.settings.crawler_proxy_probe_ttl-1)
        with kwargs['account_store']._connect() as db:
            db.execute('UPDATE crawler_accounts SET binding_revision=binding_revision+1 WHERE id=?', (account,))
        return receipt
    monkeypatch.setattr(routes, '_run_maintenance_probe', probe)
    with pytest.raises(routes.CollectionRouteError):
        routes.recover_collection_transport(account, **kwargs)
    assert read() == ('PROXY_TRANSPORT_FAILED',)


def test_takeover_uses_same_probe_budget_and_new_claim_proof(incident):
    account, kwargs, probes, _, _, _ = incident
    first = json.loads(routes.recover_collection_transport(account, **kwargs))
    kwargs['execution'] = (kwargs['execution'][0], 'task', 'new-claim')
    second = json.loads(routes.recover_collection_transport(account, **kwargs))
    assert probes[0] == probes[1]
    assert first['claim_digest'] != second['claim_digest']


def test_same_ip_different_generation_cannot_release_stop(incident):
    account, kwargs, probes, _, read, _ = incident
    with pytest.raises(routes.CollectionRouteError, match='PROXY_EXIT_CHANGED'):
        routes.recover_collection_transport(account, **{**kwargs, 'expected_exit_generation': kwargs['expected_exit_generation']+1})
    assert not probes and read() == ('PROXY_TRANSPORT_FAILED',)


def test_scheduler_account_lease_is_reused_and_retained(incident):
    account, kwargs, probes, _, _, _ = incident
    with resources.account_lease('dy', account, account_store=kwargs['account_store']) as acquired:
        assert acquired
        proof = routes.recover_collection_transport(account, **kwargs)
        assert json.loads(proof)['exit_generation'] == kwargs['expected_exit_generation']
        # Recovery must not unlock or close the Scheduler's original descriptor.
        assert resources.acquire_account_handle('dy', account, account_store=kwargs['account_store']) is None
    handle = resources.acquire_account_handle('dy', account, account_store=kwargs['account_store'])
    assert handle is not None
    handle.close()
    assert len(probes) == 1


def test_real_shared_probe_budget_limits_repeated_fresh_probes(incident, tmp_path):
    account, kwargs, probes, _, _, _ = incident
    routes.recover_collection_transport(account, **kwargs)
    from tools.bound_proxy import SharedProbeBudget
    from tools.collection_route import CollectionRouteError
    budget_id = probes[0]
    db = tmp_path / 'probe-budget.sqlite3'
    # Each new authority/child reopens the SAME persisted budget; first reserves
    # two pairs, then the existing category ceiling permits ten further opens.
    assert SharedProbeBudget(db, budget_id, max_calls=96).reserve('open') == 2
    for _ in range(10):
        assert SharedProbeBudget(db, budget_id, max_calls=96).reserve('open') == 1
    with pytest.raises(CollectionRouteError, match='PROBE_BUDGET_EXHAUSTED'):
        SharedProbeBudget(db, budget_id, max_calls=96).reserve('open')


def test_real_parent_maintenance_authority_can_probe_existing_stop_but_not_collect(incident, monkeypatch):
    """Real socket protocol/session/budget; only browser/HTTP sampling is substituted."""
    import os
    from backend.audit_agent.crawler_child_runtime import authority_for
    from tools.request_authority import AuthorityClient, ENV_FD
    from tools.collection_route import CollectionRouteError
    account, kwargs, _, _, read, original = incident
    calls = []
    def probe(bundle, **options):
        owner = authority_for(bundle, maintenance_only=True)
        env = dict(owner.env)
        env[ENV_FD] = str(os.dup(int(env[ENV_FD])))
        owner.bind_child(os.getpid())
        client = AuthorityClient(bundle.snapshot, env=env)
        try:
            assert client.call('initialize') == {'trial_enabled': False}
            assert read() == ('PROXY_TRANSPORT_FAILED',)
            # These invoke production parent BoundProxySession.check_stop and
            # persisted SharedProbeBudget despite the pre-existing health row.
            client.call('check_stop')
            calls.append(client.call('probe_reserve', {'category': 'open', 'use_remaining': False}))
            with pytest.raises(CollectionRouteError):
                client.call('reserve', {'operation': 'api', 'lease_seconds': 60})
            assert read() == ('PROXY_TRANSPORT_FAILED',)
            return original(bundle, **options)
        finally:
            client.close()
            owner.close()
    monkeypatch.setattr(routes, '_run_maintenance_probe', probe)
    proof = routes.recover_collection_transport(account, **kwargs)
    assert json.loads(proof)['exit_id'] == '203.0.113.9'
    assert calls == [2]
    assert read() is None


def test_connection_refused_uses_task_probe_without_widening_bootstrap(incident):
    from types import SimpleNamespace
    account, kwargs, probes, write, read, _ = incident
    write('PROXY_CONNECTION_REFUSED')
    snapshot = routes.resolve_account_route(account, account_store=kwargs['account_store'])
    bootstrap = SimpleNamespace(account_store=kwargs['account_store'], bootstrap_probe_id='bootstrap')
    assert routes._watch_bootstrap_transport(bootstrap, snapshot) is None
    proof = routes.recover_collection_transport(account, **kwargs)
    assert json.loads(proof)['exit_id'] == kwargs['expected_exit_id']
    assert len(probes) == 1 and read() is None
