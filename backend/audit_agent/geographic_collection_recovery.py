"""Opt-in geographic READ recovery; geographic stores retain business progress."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .scoped_selection import digest


def create_geographic_recovery(pipeline, request, save_root, preferred_id, check,
                               on_account, on_verification, *, binding):
    from .auth_state_cipher import auth_state_cipher
    from .crawler_account_store import crawler_account_store
    from .collection_recovery import BudgetPlan
    from .collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
    from .collection_recovery_store import CollectionRecoveryStore, RecoveryCommitUnknown
    from .geographic_bridge import GeographicBridge
    from .on_demand_accounts import OnDemandAccountPool
    from .ordinary_collection_recovery import _startup_retries
    from backend.task_admission.execution import assert_collection_task
    from backend.task_admission.store import AdmissionError

    execution = getattr(pipeline, '_admission_execution', None)
    health = getattr(pipeline, '_execution_health', None)
    if (execution is None or health is None or health.run_id != execution[1]
            or health.claim_token != execution[2]
            or Path(health.store.db_path).resolve() != execution[0].db_path.resolve()):
        raise RecoveryDeferred('geographic_recovery_authority_mismatch')
    admission, run_id, _ = execution
    recovery = CollectionRecoveryStore(admission.db_path, run_id, execution[2], local_health_check=health.check)
    runner = CollectionRecoveryRunner(None, recovery, health, Path(save_root).expanduser().resolve() / 'geographic_recovery' / 'reads',
        pipeline._recovery_route_operation, check, on_account=on_account, on_verification=on_verification)
    from .collection_recovery_setup import (install_recovery_schema, bootstrap_wait_policy,
                                             select_wait_policy)

    bootstrap_wait_policy(runner)
    runner.retry_check(check)
    runner.retry_check(health.checkpoint)
    row = runner.retry_check(lambda: assert_collection_task(pipeline.job_id, execution))
    payload = json.loads(row['payload_json'])
    if (row['kind'] != 'investigation' or type(payload.get('collection_recovery_protocol')) is not int
            or payload['collection_recovery_protocol'] != 2 or payload.get('platform') != 'dy'
            or payload.get('crawl_mode') != 'search' or not payload.get('geographic_plan')
            or getattr(request, 'platform', None) != 'dy' or getattr(request, 'crawl_mode', None) != 'search'
            or binding['run_id'] != run_id or binding['job_id'] != pipeline.job_id
            or binding['owner'] != row['owner_id']):
        raise RecoveryDeferred('geographic_recovery_not_enabled')
    raw = getattr(request, 'geographic_plan', None)
    raw = json.loads(raw) if isinstance(raw, str) else (raw.model_dump(mode='json') if hasattr(raw, 'model_dump') else raw)
    saved = payload['geographic_plan']
    saved = json.loads(saved) if isinstance(saved, str) else saved
    if raw != saved:
        raise RecoveryDeferred('geographic_recovery_plan_mismatch')
    bridge = GeographicBridge(raw,
        expected_identity={k: binding[k] for k in ('owner', 'session_id', 'draft_id', 'revision')},
        expected_plan_digest=binding['p2_digest'],
        execution_id=digest({'run_id': run_id, 'job_id': pipeline.job_id, 'p2_digest': binding['p2_digest']}),
        run_id=run_id, job_id=pipeline.job_id, config_hash=binding['config_hash'], risk_client=None, geo_client=None)
    projection = bridge.plan
    # The task limit counts successful deliveries, not attempted detail work.
    # An empty detail closes one query but leaves later keywords collectible.
    # Mention rounds stop after selecting a batch, so count one detail cap per
    # logical keyword; legacy scoped queries each retain their own cap.
    detail_caps = {}
    for query in projection['queries']:
        logical = query.get('logical_query_id', query['query_id'])
        cap = min(projection['task_limit'], query['max_notes'], bridge.p2.collection.candidate_count)
        if logical in detail_caps and detail_caps[logical] != cap:
            raise ValueError('inconsistent geographic logical detail work bound')
        detail_caps[logical] = cap
    units = len(projection['queries']) + sum(detail_caps.values())
    contract = dict(protocol=2, geographic_execution_id=projection['execution_id'],
                    plan_digest=projection['plan_digest'], p2_digest=binding['p2_digest'],
                    config_hash=binding['config_hash'], work_units=units)
    accounts = getattr(pipeline.crawler, 'account_store', None) or crawler_account_store
    if Path(accounts.db_path).resolve() != admission.account_db.resolve():
        raise RecoveryDeferred('geographic_recovery_account_database_mismatch')


    try:
        bootstrap_wait_policy(runner)
        schema_wait = install_recovery_schema(runner)
        state = recovery.snapshot()
        wait_policy = select_wait_policy(runner, state)
        if state is None:
            eligible = []
            for account in accounts.available_accounts('dy'):
                try:
                    def validate():
                        with closing(admission.connect(timeout=.2)) as db:
                            admission.validate_user(db, row['owner_id'], account['id'])
                    runner.retry_check(validate)
                except AdmissionError as error:
                    if error.code == 'CRAWLER_ACCOUNT_FORBIDDEN':
                        continue
                    raise
                eligible.append(account['id'])
            if not eligible:
                raise RecoveryDeferred('geographic_initial_eligible_pool_empty')
            plan = BudgetPlan(units, tuple(sorted(set(eligible))), _startup_retries(pipeline.crawler.media_crawler_dir))
        else:
            if any(not key.startswith('geographic-') for key in state.get('works', {})):
                raise RecoveryDeferred('geographic_recovery_protocol_mismatch')
            plan = BudgetPlan(**{**state['plan'], 'eligible_accounts': tuple(state['plan']['eligible_accounts'])})
            if plan.work_units != units:
                raise ValueError('frozen geographic work budget mismatch')
        namespace = digest([run_id, pipeline.job_id, projection['plan_digest']])
        runner._write(recovery.freeze, 'geographic-freeze-' + namespace, plan, initial_plan=plan,
            **({"wait_policy": wait_policy} if wait_policy is not None else {}))
        if schema_wait is not None:
            runner._write(recovery.finish_schema_wait, *schema_wait)
        runner._reconcile_busy_intents()
        # The verified Run payload fixes the contract even across a crash between
        # freeze and this binding. Existing records reject changed descriptors.
        runner._write(recovery.bind_work, 'geographic-contract-' + namespace,
              work_id='geographic-contract', descriptor={'contract': contract})
        runner.retry_check(check)
        runner.retry_check(health.checkpoint)
        pool = OnDemandAccountPool(accounts=accounts, cipher=auth_state_cipher, recovery=recovery,
            execution=execution, health=health, job_id=pipeline.job_id, preferred_id=preferred_id,
            ledger_write=runner._write, wait_event=runner.wait_event,
            wait_active=runner.wait_active, wait_pause=runner.wait_pause, retry_check=runner.retry_check)
        runner.pool = pool
        runner.probe_shared = runner.probe_shared_transport
        return runner
    except sqlite3.OperationalError as error:
        if (getattr(error, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY:
            raise
        raise RecoveryDeferred('geographic_setup_database_busy') from error
