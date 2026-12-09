"""Shared READ recovery only; delivery and business commits are never replayed.

The Route factory owns verified close. The pool owns exclusive acquisition,
current grants and account settlement. This controller owns durable READ identity
and recovery decisions; neither exception text nor a file's existence is proof.
"""
from dataclasses import asdict
import hashlib
import json
import math
import logging
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from backend.investigation_creation.execution_health import publish_json
from .collection_recovery import (Action, BudgetPlan, Effect, FailureKind, FaultScope,
                                  Outcome, RecoveryContext, FailureEvidence, decide_recovery)
from .collection_recovery import read_is_empty, read_is_success, read_needs_recovery, verification_recorded, verification_isolation, is_search_read_timeout, effective_disposition, is_transport_read_failure, transport_recovered
from .collection_busy_intent import BusyIntentJournal, WAIT_CAP_MS, make_intent
from .collection_recovery_store import RecoveryMutationBusy, RecoveryBlocked, RecoveryCommitUnknown
from .collection_unknown_intent import UnknownIntentJournal, make_intent as unknown_intent
from .crawler_adapter import CrawlOutput, CrawlerVerificationError
from .crawler_read_operation import bind_read_operation, CrawlerReadError
from .crawler_route import CollectionRouteError, RouteCapacityBusy
from .on_demand_accounts import AccountWaitDeferred, account_auth_generation
from .account_operation_store import AccountOperationPending


class RecoveryDeferred(CollectionRouteError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('SUPPLEMENT_DEFERRED')


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


class CollectionRecoveryRunner:
    # Each reason here has a concrete ledger/artifact/ownership check below.
    # Other business or unknown-commit failures require their own exact proof.
    _resumable_waits = frozenset({'account_pool', 'route_capacity', 'exit_capacity',
        'shared_resource_cooldown', 'shared_recovery_probe_required', 'eligible_pool_unavailable',
        'reconcile_original_attempt', 'reconcile_original_account_operation', 'original_operation_pending',
        'original_account_still_owned', 'original_read_reconciliation_required',
        'reconcile_active_wait', 'read_safe_end_unconfirmed', 'read_result_unknown',
        'successful_output_missing', 'output_reconciliation_required', 'output_path_mismatch',
        'delivery_pending_original_account', 'reconciled_original_work'})
    def __init__(self, pool, recovery, health, root, route_factory, check,
                 on_account=None, on_verification=None, probe_shared=None,
                 clock_ms=None, sleep=time.sleep, wait_policy=None):
        self.pool, self.recovery, self.health = pool, recovery, health
        self.root = Path(root).absolute()
        if self.root.is_symlink() or self.root.resolve() != self.root:
            raise ValueError('recovery root must be a canonical private directory')
        self.root.mkdir(parents=True, exist_ok=True)
        self.route_factory, self._check_callback = route_factory, check
        self.check = lambda: self.retry_check(self._check_callback)
        self.on_account, self.on_verification = on_account, on_verification
        self.probe_shared = probe_shared
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.sleep = sleep
        self.busy_intents = BusyIntentJournal(self.root, recovery.run_id)
        self.unknown_intents = UnknownIntentJournal(self.root, recovery.run_id)
        self.recovery.read_recovery = self._read
        self.activate_wait_policy(wait_policy)

    def activate_wait_policy(self, policy):
        """Select semantics after discovery; never rewrite a persisted record."""
        from .collection_wait import get_collection_wait_controller
        if policy not in (None, 'claim_local_v1'):
            raise RecoveryDeferred('unsupported_wait_policy')
        self.wait_policy = policy
        self.health.collection_wait_enabled = policy == 'claim_local_v1'
        self.local_wait = (get_collection_wait_controller(self.health, self.recovery.db_path,
            self.recovery.run_id, self.recovery.claim_token, sleep=self.sleep)
            if policy == 'claim_local_v1' else None)

    def _local_deferred(self, error):
        deferred = RecoveryDeferred(error.reason)
        deferred.recovery_runner = self
        return deferred

    def retry_check(self, callback):
        """Retry a caller-declared read-only authority/cancellation check only.

        This is never used for business operations or context-manager entry.
        A failed check grants no right to start collection.
        """
        from .collection_wait import RecoveryWaitExhausted
        if self.local_wait is None:
            return callback()
        scope = None
        try:
            while True:
                self.local_wait.check()
                try:
                    result = callback()
                    self.local_wait.check()
                    return result
                except sqlite3.OperationalError as error:
                    if getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                        raise
                    if scope is None:
                        scope = self.local_wait.scope('authority_database')
                        scope.__enter__()
                    self.local_wait.pause(.01)
        except RecoveryWaitExhausted as error:
            raise self._local_deferred(error) from error
        finally:
            if scope is not None:
                scope.__exit__(None, None, None)

    def wait_event(self, event, reason):
        from .collection_wait import RecoveryWaitExhausted
        if self.local_wait is not None:
            try:
                return self.local_wait.event(event, reason)
            except RecoveryWaitExhausted as error:
                raise self._local_deferred(error) from error
        return self._write(self.recovery.wait, uuid4().hex, event=event,
                           now_ms=self.clock_ms(), reason=reason)

    def wait_active(self, state):
        return state['active_wait'] is not None or bool(self.local_wait and self.local_wait.active)

    def wait_pause(self, seconds):
        from .collection_wait import RecoveryWaitExhausted
        if self.local_wait is None:
            return self.sleep(seconds)
        try:
            self.check()
            self.local_wait.pause(seconds)
            self.check()
        except RecoveryWaitExhausted as error:
            raise self._local_deferred(error) from error

    def _read_local(self, function, *args):
        from .collection_wait import RecoveryWaitExhausted
        try:
            return self.local_wait.read_retry(function, *args)
        except RecoveryWaitExhausted as error:
            raise self._local_deferred(error) from error


    def _read(self, function, *args):
        try:
            return self._read_impl(function, *args)
        except RecoveryDeferred as error:
            error.recovery_runner = self
            raise

    def _read_impl(self, function, *args):
        """Retry only a closed pure read, with durable accounting before sleeping."""
        if function not in (self.recovery._snapshot, self.recovery._receipt):
            raise ValueError('only exact recovery reads are supported')
        if self.local_wait is not None:
            return self._read_local(function, *args)
        intent = None
        started = time.monotonic()
        deadline = self.health.deadline
        while True:
            try:
                result = function(*args)
                break
            except sqlite3.OperationalError as error:
                if (getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY
                        or not getattr(error, 'recovery_snapshot_read_closed', False)):
                    raise
                if getattr(self, '_read_accounting', False) or getattr(self, '_write_active', False):
                    raise RecoveryDeferred('database_read_budget_unavailable') from error
                self.health.check()
                if intent is None:
                    try:
                        if self.recovery._snapshot() is None:
                            raise RecoveryDeferred('recovery_budget_not_frozen')
                        remaining = self.recovery.remaining_wait_ms(
                            self.busy_intents.read_all(), WAIT_CAP_MS, now_ms=self.clock_ms())
                    except sqlite3.OperationalError as budget_error:
                        if getattr(budget_error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY:
                            raise RecoveryDeferred('database_read_budget_unavailable') from budget_error
                        raise
                    bound = min(remaining, max(0, int((deadline - time.monotonic()) * 1000)))
                    if bound <= 0:
                        raise RecoveryDeferred('wait_budget_exhausted') from error
                    event = 'busy-wait:' + uuid4().hex
                    intent = make_intent(self.recovery.run_id, self.recovery.claim_token,
                        event, self.recovery.fingerprint('pure_read', {'method': function.__name__, 'args': args}),
                        event, bound)
                    try:
                        self.busy_intents.persist(intent)
                    except (OSError, ValueError, RuntimeError) as cause:
                        raise RecoveryDeferred('busy_intent_unconfirmed') from cause
                    deadline = min(deadline, started + bound / 1000)
                if time.monotonic() >= deadline:
                    raise RecoveryDeferred('database_read_wait_exhausted') from error
                self.sleep(min(.01, max(0, deadline - time.monotonic())))
                try:
                    self.check()
                except sqlite3.OperationalError as check_error:
                    if getattr(check_error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY:
                        raise RecoveryDeferred('database_read_budget_unavailable') from check_error
                    raise
        if intent is not None:
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            if time.monotonic() >= deadline or elapsed > intent['upper_bound_ms']:
                raise RecoveryDeferred('database_read_wait_exhausted')
            self._read_accounting = True
            try:
                self._write(self.recovery.finish_read_wait, intent, elapsed)
            finally:
                self._read_accounting = False
            try:
                result = function(*args)
            except sqlite3.OperationalError as error:
                if getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY:
                    raise RecoveryDeferred('database_read_budget_unavailable') from error
                raise
        return result

    def _write(self, function, *args, initial_plan=None, **kwargs):
        if self.local_wait is not None:
            return self._write_local(function, *args, **kwargs)
        previous = getattr(self, '_write_active', False)
        self._write_active = True
        try:
            return self._write_impl(function, *args, initial_plan=initial_plan, **kwargs)
        finally:
            self._write_active = previous

    def _write_impl(self, function, *args, initial_plan=None, **kwargs):
        # Keep the original stack/token: replaying the caller could repeat a
        # business side effect or discard a fresh prepare launch grant.
        call = lambda: function(*args, **kwargs)
        started = deadline = intent = None
        accounting_only = function in (self.recovery.reconcile_busy_intent,
                                      getattr(self.recovery, 'finish_schema_wait', None),
                                      getattr(self.recovery, 'finish_read_wait', None))
        confirmed_deadline = self.health.deadline
        while True:
            try:
                result = call()
                if result.get('busy_accounting_conservative') and not accounting_only:
                    raise RecoveryDeferred('busy_original_mutation_not_resumed')
                if result.get('busy_wait_exhausted'):
                    raise RecoveryDeferred('wait_budget_exhausted')
                return result
            except RecoveryMutationBusy as error:
                try:
                    if started is None:
                        started = time.monotonic()
                        bound = max(1, min(WAIT_CAP_MS, math.ceil(
                            (confirmed_deadline - started) * 1000)))
                        intent = make_intent(self.recovery.run_id, self.recovery.claim_token,
                            error.operation_token, error.payload_hash, error.busy_event_token, bound)
                        try:
                            self.busy_intents.persist(intent)
                        except (OSError, ValueError, RuntimeError) as cause:
                            raise RecoveryDeferred('busy_intent_unconfirmed') from cause
                    self.check()
                    if deadline is None:
                        state = self.recovery.snapshot()
                        if state is None:
                            if function != self.recovery.freeze or not isinstance(initial_plan, BudgetPlan):
                                raise RecoveryDeferred('recovery_budget_not_frozen')
                            limit = initial_plan.wait_limit_ms
                        else:
                            limit = state['plan']['wait_limit_ms']
                        prior = [i for i in self.busy_intents.read_all()
                                 if i['event_token'] != intent['event_token']]
                        try:
                            remaining = self.recovery.remaining_wait_ms(prior, limit, now_ms=self.clock_ms())
                        except sqlite3.OperationalError as budget_error:
                            if getattr(budget_error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY:
                                raise RecoveryDeferred('database_read_budget_unavailable') from budget_error
                            raise
                        deadline = min(confirmed_deadline, started + max(0, remaining) / 1000)
                    if time.monotonic() >= deadline:
                        raise RecoveryDeferred('database_mutation_wait_exhausted') from error
                    # Fresh authority/cancellation proof precedes every exact retry.
                    self.sleep(min(.01, max(0, deadline - time.monotonic())))
                    self.check()
                    elapsed = max(1, int((time.monotonic() - started) * 1000))
                    if time.monotonic() >= confirmed_deadline:
                        raise RecoveryDeferred('execution_budget_exhausted') from error
                    if time.monotonic() >= deadline:
                        raise RecoveryDeferred('database_mutation_wait_exhausted') from error
                    call = lambda proof=error, elapsed=elapsed: proof.retry(elapsed, intent)
                except RecoveryDeferred as deferred:
                    deferred.uncommitted_mutation = function
                    raise
            except RecoveryCommitUnknown as error:
                sqlite_error = error
                for _ in range(8):
                    if isinstance(sqlite_error, sqlite3.Error) or sqlite_error.__cause__ is None:
                        break
                    sqlite_error = sqlite_error.__cause__
                logging.getLogger(__name__).warning(
                    'Recovery database outcome unknown phase=%s sqlite_code=%s sqlite_name=%s token=%s payload_hash=%s',
                    getattr(error, 'phase', 'unknown'), getattr(sqlite_error, 'sqlite_errorcode', None),
                    getattr(sqlite_error, 'sqlite_errorname', None),
                    hashlib.sha256(error.operation_token.encode()).hexdigest(), error.payload_hash)
                try:
                    self.unknown_intents.persist(unknown_intent(self.recovery.run_id,
                        self.recovery.claim_token, error.operation_token, error.payload_hash))
                except (OSError, ValueError, RuntimeError) as cause:
                    raise RecoveryDeferred('unknown_intent_unconfirmed') from cause
                receipt = self.recovery.receipt(error.operation_token, error.payload_hash)
                if receipt is None:
                    reason = ('database_wait_commit_unknown' if function == self.recovery.wait
                              else 'database_commit_unknown')
                    raise RecoveryDeferred(reason) from error
                if 'operation_result' in receipt:
                    receipt = {**receipt['operation_result'], 'replayed': True, 'launch_allowed': False}
                if receipt.get('busy_accounting_conservative') and not accounting_only:
                    raise RecoveryDeferred('busy_original_mutation_not_resumed')
                if receipt.get('busy_wait_exhausted'):
                    raise RecoveryDeferred('wait_budget_exhausted') from error
                return receipt
            except sqlite3.OperationalError as error:
                if (getattr(error, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY:
                    raise
                raise RecoveryDeferred('database_busy_reconcile_before_resume') from error

    def _write_local(self, function, *args, **kwargs):
        """Only retry the same mutation's explicit rollback/close capability."""
        from .collection_wait import RecoveryWaitExhausted
        call = lambda: function(*args, **kwargs)
        scope = None
        not_committed = True
        try:
            while True:
                self.check()
                try:
                    not_committed = False
                    return call()
                except RecoveryMutationBusy as error:
                    not_committed = True
                    if scope is None:
                        scope = self.local_wait.scope('database_mutation')
                        scope.__enter__()
                    self.wait_pause(.01)
                    # Zero accounting requests the exact original mutation and
                    # receipt. There is no synthetic wait-token transaction.
                    call = lambda proof=error: proof.retry(0, None)
                except RecoveryCommitUnknown as error:
                    logging.getLogger(__name__).warning(
                        'Recovery database outcome unknown phase=%s token=%s payload_hash=%s',
                        error.phase, hashlib.sha256(error.operation_token.encode()).hexdigest(),
                        error.payload_hash)
                    try:
                        self.unknown_intents.persist(unknown_intent(self.recovery.run_id,
                            self.recovery.claim_token, error.operation_token, error.payload_hash))
                    except (OSError, ValueError, RuntimeError) as cause:
                        raise RecoveryDeferred('unknown_intent_unconfirmed') from cause
                    receipt = self.recovery.receipt(error.operation_token, error.payload_hash)
                    if receipt is None:
                        deferred = RecoveryDeferred('database_commit_unknown')
                        deferred.recovery_runner = self
                        raise deferred from error
                    if 'operation_result' in receipt:
                        receipt = {**receipt['operation_result'], 'replayed': True, 'launch_allowed': False}
                    return receipt
                except sqlite3.OperationalError as error:
                    if (getattr(error, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY:
                        raise
                    # No rollback/close retry capability: retain the unknown
                    # boundary rather than replaying the whole caller.
                    deferred = RecoveryDeferred('database_busy_reconcile_before_resume')
                    deferred.recovery_runner = self
                    raise deferred from error
        except (RecoveryWaitExhausted, RecoveryDeferred) as error:
            deferred = error if isinstance(error, RecoveryDeferred) else self._local_deferred(error)
            if not_committed:
                deferred.uncommitted_mutation = function
            if deferred is error:
                raise
            raise deferred from error
        finally:
            if scope is not None:
                scope.__exit__(None, None, None)

    def _unknowns_resolved(self, *, allow_empty=False):
        try:
            intents = self.unknown_intents.read_all()
        except (OSError, ValueError, RuntimeError) as error:
            raise RecoveryDeferred('unknown_intent_unconfirmed') from error
        return (bool(intents) or allow_empty) and all(self.recovery.receipt(item['operation_token'],
            item['payload_hash']) is not None for item in intents)

    def _reconcile_busy_intents(self):
        try:
            intents = self.busy_intents.read_all()
        except (OSError, ValueError, RuntimeError) as error:
            raise RecoveryDeferred('busy_intent_unconfirmed') from error
        if self.local_wait is not None and intents:
            raise RecoveryDeferred('legacy_wait_evidence_requires_reconciliation')
        for intent in intents:
            self.check()
            receipt = self.recovery.receipt(intent['event_token'],
                self.recovery.fingerprint('busy_wait', intent))
            if receipt is None:
                receipt = self._write(self.recovery.reconcile_busy_intent, intent)
            if (receipt.get('busy_event_token') != intent['event_token']
                    or type(receipt.get('busy_accounting_conservative')) is not bool
                    or type(receipt.get('busy_charged_ms')) is not int
                    or not 0 < receipt['busy_charged_ms'] <= intent['upper_bound_ms']
                    or (receipt['busy_accounting_conservative']
                        and receipt['busy_charged_ms'] != intent['upper_bound_ms'])):
                raise RecoveryDeferred('busy_intent_unconfirmed')
            if receipt.get('busy_wait_exhausted'):
                raise RecoveryDeferred('wait_budget_exhausted')

    def _wait(self, reason):
        result = self.wait_event('begin', reason)
        if result['deferred']:
            raise RecoveryDeferred('wait_budget_exhausted')
        return result

    def probe_shared_transport(self, shared_key):
        from .crawler_route import recover_collection_transport
        state = self.recovery.snapshot()
        if shared_key not in state['shared_cooldowns']:
            raise RecoveryDeferred('shared_recovery_probe_required')
        candidates = [a for _, a in reversed(self._ordered(state))
            if a.get('shared_fault_key') == shared_key and a.get('status') == 'settled']
        if not candidates or any(a.get('status') != 'settled' for a in state['attempts'].values()):
            raise RecoveryDeferred('reconcile_original_attempt')
        attempt = candidates[0]
        receipt = attempt.get('read_result', {}).get('receipt', {})
        if not is_transport_read_failure(receipt.get('kind'), receipt.get('scope'),
                                         receipt.get('producer_phase'), receipt.get('code')):
            raise RecoveryDeferred('shared_recovery_probe_required')
        # Bind probe to the original verified result, never exception text or a
        # caller-supplied exit. The helper checks the current claim and account FD.
        from .collection_recovery_reconcile import _artifact
        _artifact(self, next(k for k, a in state['attempts'].items() if a is attempt), attempt)
        envelope = json.loads(Path(attempt['read_result']['output_ref']).read_text())
        expected = json.dumps([envelope['exit_id'], envelope['exit_generation']], separators=(',', ':'))
        if json.loads(shared_key)[0] != expected:
            raise RecoveryDeferred('output_reconciliation_required')
        self._wait('shared_resource_cooldown')
        self.check()
        try:
            proof = recover_collection_transport(attempt['account_id'], account_store=self.pool.accounts,
                execution=self.pool.execution, job_id=self.pool.job_id, checkpoint=self.check,
                expected_exit_id=envelope['exit_id'], expected_exit_generation=envelope['exit_generation'])
        except AccountOperationPending as error:
            raise RecoveryDeferred('original_operation_pending') from error
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY:
                # No collection ran. A fresh guarded probe rechecks its health CAS;
                # an unknown ledger/business commit still uses original-token reconciliation.
                raise RecoveryDeferred('shared_recovery_probe_required') from error
            raise
        except CollectionRouteError as error:
            if error.code == 'PROXY_EXIT_CHANGED':
                raise RecoveryDeferred('fixed_exit_not_valid') from error
            raise RecoveryDeferred('shared_recovery_probe_required') from error
        self.check()
        return proof

    def _finish_read(self, attempt_id, attempt):
        result = attempt['read_result']
        path = Path(result['output_ref'])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != result['output_sha256']:
            raise RecoveryDeferred('output_reconciliation_required')
        envelope = json.loads(data)
        exit_id = json.dumps([envelope['exit_id'], envelope['exit_generation']], separators=(',', ':'))
        return self._write(self.recovery.finish_read, _key('finish-read', attempt_id),
                           attempt_id, exit_id=exit_id)

    def _resume_pool_wait(self, state, attempt_id, attempt):
        account_id, generation = self._pool_resume_candidate(state, attempt)
        self._write(self.recovery.resume_pool_disposition, _key('resume-pool', attempt_id),
                    attempt_id, account_id=account_id, auth_generation=generation)

    def _pool_resume_candidate(self, state, attempt):
        """The existing authorized generation scan; it is not a launch grant."""
        row = self.pool._check()
        failed = {(a['account_id'], a['auth_generation']) for a in state['attempts'].values()
                  if a.get('work_id') == attempt['work_id']
                  and read_needs_recovery(a)}
        self.pool.refresh_stale_routes(exclude_generations=failed)
        for account in self.pool.accounts.available_accounts('dy'):
            account_id, generation = account['id'], account_auth_generation(account)
            if (account_id not in state['plan']['eligible_accounts']
                    or not self.pool._authorized(account_id, row['owner_id'])
                    or (account_id, generation) in failed
                    or self.pool.refresh_pending(account_id)
                    or json.dumps([account_id, generation], ensure_ascii=False, separators=(',', ':')) in state['auth_invalid']
                    or max(state['cooldowns'].get('pool', 0), state['cooldowns'].get('account:' + account_id, 0)) > self.clock_ms()):
                continue
            return account_id, generation
        raise RecoveryDeferred('eligible_pool_unavailable')

    def reconcile(self, *, end_wait=True):
        """Reconcile the same Run before collection; never acquire a new READ."""
        from .collection_recovery_reconcile import reconcile_pending
        self._reconcile_busy_intents()
        self.check()
        for attempt_id, attempt in reconcile_pending(self):
            self._finish_read(attempt_id, attempt)
        state = self.recovery.snapshot()
        self._global_stop(state)
        for attempt_id, attempt in self._ordered(state):
            if read_is_success(attempt):
                self._load(attempt_id, attempt, attempt['work_id'], attempt['payload_hash'])
        row = self.pool._check()
        from .account_operation_store import AccountOperationStore
        if AccountOperationStore(self.pool.accounts).pending_for_job(self.pool.job_id, row['owner_id']):
            raise RecoveryDeferred('reconcile_original_account_operation')
        if not self._unknowns_resolved(allow_empty=True):
            raise RecoveryDeferred('database_commit_unknown')
        if state['active_wait'] is not None:
            charged = self._write(self.recovery.wait, uuid4().hex, event='checkpoint',
                                  now_ms=self.clock_ms(), reason=state['active_wait']['reason'])
            if charged['deferred']:
                raise RecoveryDeferred('wait_clock_unverified' if charged['clock_regressed'] else 'wait_budget_exhausted')
        elif state['wait_clock_regressed']:
            raise RecoveryDeferred('wait_clock_unverified')
        if state['shared_cooldowns']:
            if self.probe_shared is None:
                raise RecoveryDeferred('shared_recovery_probe_required')
            for shared_key in state['shared_cooldowns']:
                self.check()
                proof = self.probe_shared(shared_key)
                if not isinstance(proof, str) or not proof:
                    raise RecoveryDeferred('shared_recovery_probe_required')
                self._write(self.recovery.clear_shared, _key('shared-proof', shared_key, proof),
                            shared_key=shared_key, probe_receipt=proof, recovered=True)
        state = self.recovery.snapshot()
        # Reuse the original artifact reconciliation, then the same policy and
        # atomic decision/charge used by live recovery. Never edit the old WAIT.
        from .collection_recovery_reconcile import _artifact
        reconciled_waits = {}
        for attempt_id, attempt in self._ordered(state):
            decision = effective_disposition(attempt)
            receipt = attempt.get('read_result', {}).get('receipt', {})
            if (decision.get('action') == Action.WAIT_AND_RESUME.value
                    and ((decision.get('reason') == 'fault_scope_unconfirmed'
                        and is_search_read_timeout(receipt.get('kind'), receipt.get('scope'),
                                                  receipt.get('producer_phase'), receipt.get('code')))
                         or (decision.get('reason') == 'shared_resource_cooldown'
                             and transport_recovered(state, attempt)))):
                try:
                    reconciled_waits[attempt_id] = _artifact(self, attempt_id, attempt)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise RecoveryDeferred('output_reconciliation_required') from error
        for work_id in dict.fromkeys(state['attempts'][key]['work_id'] for key in reconciled_waits):
            self._selection(self.recovery.snapshot(), work_id, reconciled_waits=reconciled_waits)
        state = self.recovery.snapshot()
        for attempt_id, attempt in self._ordered(state):
            disposition = effective_disposition(attempt)
            if disposition.get('action') == Action.STOP_OR_DEFER.value:
                raise RecoveryDeferred(disposition['reason'])
            if disposition.get('action') == Action.WAIT_AND_RESUME.value:
                if disposition['reason'] == 'eligible_pool_unavailable':
                    self._resume_pool_wait(state, attempt_id, attempt)
                else:
                    raise RecoveryDeferred(disposition['reason'])
        if not self._unknowns_resolved(allow_empty=True):
            raise RecoveryDeferred('database_commit_unknown')
        active = self.recovery.snapshot()['active_wait']
        if active is not None and end_wait:
            if not self._wait_resolved(active['reason']):
                raise RecoveryDeferred(active['reason'])
            ended = self.wait_event('end', 'reconciled_original_work')
            if ended['deferred']:
                raise RecoveryDeferred('wait_budget_exhausted')

    def _wait_resolved(self, reason):
        if reason in self._resumable_waits:
            return True
        if reason == 'database_commit_unknown':
            return self._unknowns_resolved()
        if reason == 'fault_scope_unconfirmed':
            attempts = [a for a in self.recovery.snapshot()['attempts'].values()
                        if a.get('disposition', {}).get('reason') == reason]
            return bool(attempts) and all(a.get('disposition_resolution', {}).get('reason') == 'search_timeout_reconciled'
                and effective_disposition(a).get('action') in {Action.RETRY_CURRENT.value, Action.SWITCH_ACCOUNT.value}
                for a in attempts)
        return False

    def wait_for_resume(self, reason):
        """Keep the current Worker/heartbeat and the durable cumulative wait.

        A missing proof can consume the remaining wait window, but never becomes
        a fabricated recovery. Hard stops and exhausted budgets return at once.
        """
        if self.local_wait is not None:
            return self._wait_for_resume_local(reason)
        terminal = {'database_read_budget_unavailable', 'database_read_wait_exhausted', 'database_wait_commit_unknown', 'unknown_intent_unconfirmed', 'busy_intent_unconfirmed', 'busy_original_mutation_not_resumed',
                    'database_mutation_wait_exhausted', 'wait_budget_exhausted', 'wait_clock_unverified', 'execution_budget_exhausted',
                    'launch_budget_exhausted', 'request_budget_exhausted', 'platform_verification_required',
                    'execution_not_valid', 'fixed_exit_not_valid'}
        if reason in terminal:
            raise RecoveryDeferred(reason)
        original_reason = reason
        while True:
            self.check()
            waiting = None
            try:
                waiting = self._wait(reason)
                self.reconcile(end_wait=False)
                if self._wait_resolved(original_reason):
                    ended = self._write(self.recovery.wait, uuid4().hex, event='end',
                                        now_ms=self.clock_ms(), reason='reconciled_original_work')
                    if ended['deferred']:
                        raise RecoveryDeferred('wait_budget_exhausted')
                    return
            except RecoveryDeferred as error:
                reason = error.reason
                if reason in terminal or waiting is None:
                    # A failed wait write has not established a durable timer.
                    # Defer without sleeping or inventing a replacement token.
                    raise
            self.check()
            self.sleep(min(1.0, waiting['remaining_ms'] / 1000))

    def _wait_for_resume_local(self, reason):
        terminal = {'wait_budget_exhausted', 'launch_budget_exhausted', 'request_budget_exhausted',
            'execution_budget_exhausted', 'platform_verification_required', 'execution_not_valid',
            'fixed_exit_not_valid', 'unknown_intent_unconfirmed', 'busy_intent_unconfirmed',
            'legacy_wait_evidence_requires_reconciliation', 'unsupported_wait_policy'}
        if reason in terminal:
            raise RecoveryDeferred(reason)
        original_reason = reason
        self._wait(reason)
        while True:
            self.check()
            try:
                self.reconcile(end_wait=False)
                if self._wait_resolved(original_reason):
                    self.wait_event('end', 'reconciled_original_work')
                    return
            except RecoveryDeferred as error:
                if error.reason in terminal:
                    raise
            self.wait_pause(1)

    def _load(self, attempt_id, attempt, work_id, payload_hash):
        output = self._load_artifact(attempt_id, attempt, work_id, payload_hash)
        # Geographic v3 already aggregates confirmed items across sessions and
        # binds their count/provenance in its final continuation receipt.
        if attempt['phase'] != 'search' or output.continuation is not None:
            return output
        state = self.recovery.snapshot()
        partials = []
        for previous_id, previous in self._ordered(state):
            receipt = previous.get('read_result', {}).get('receipt', {})
            if (previous['sequence'] < attempt['sequence']
                    and previous.get('work_id') == work_id
                    and (receipt.get('kind') in {'empty_output', 'verification'}
                         or is_transport_read_failure(receipt.get('kind'), receipt.get('scope'),
                                                    receipt.get('producer_phase'), receipt.get('code'))
                         or is_search_read_timeout(receipt.get('kind'), receipt.get('scope'),
                                                   receipt.get('producer_phase'), receipt.get('code')))):
                partial = self._load_artifact(previous_id, previous, work_id, payload_hash, partial=True)
                if partial is not None and partial.contents:
                    if partial.platform != output.platform:
                        raise RecoveryDeferred('partial_output_platform_mismatch')
                    partials.append(partial)
        if not partials:
            return output
        from .ingestion import content_identity
        sources = [*partials, output]
        contents, comments, creators = {}, {}, {}
        for source in sources:
            for item in source.contents:
                identity = content_identity(item, output.platform)
                if not identity:
                    raise RecoveryDeferred('partial_output_identity_missing')
                contents.setdefault(identity, item)
            for item in source.comments:
                key = item.get('comment_id') or json.dumps(item, sort_keys=True, ensure_ascii=False)
                comments.setdefault(str(key), item)
            for item in source.creators:
                key = item.get('user_id') or item.get('sec_uid') or json.dumps(item, sort_keys=True, ensure_ascii=False)
                creators.setdefault(str(key), item)
        limit = state.get('works', {}).get(work_id, {}).get('descriptor', {}).get('input', {}).get('configuration', {}).get('candidate_count')
        output.contents = list(contents.values())
        if type(limit) is int and limit > 0:
            output.contents = output.contents[:limit]
        output.comments, output.creators = list(comments.values()), list(creators.values())
        return output

    def _load_artifact(self, attempt_id, attempt, work_id, payload_hash, *, partial=False):
        result = attempt['read_result']
        receipt = result['receipt']
        reusable = ((receipt.get('status') == 'failed'
                     and (receipt.get('kind') in {'empty_output', 'verification'}
                          or is_transport_read_failure(receipt.get('kind'), receipt.get('scope'),
                                                    receipt.get('producer_phase'), receipt.get('code'))
                         or is_search_read_timeout(receipt.get('kind'), receipt.get('scope'),
                                                    receipt.get('producer_phase'), receipt.get('code')))
                     and attempt['phase'] == 'search') if partial else
                    (read_is_success(attempt) and receipt.get('kind') == 'empty'
                     and receipt.get('code') == 'READ_COMPLETE'))
        if partial and receipt.get('kind') == 'verification':
            reusable = reusable and verification_recorded(self.recovery.snapshot(), attempt_id)
        expected = dict(operation_token=attempt.get('account_operation_token'),
                        account_id=attempt['account_id'], phase=attempt['phase'],
                        attempt_id=attempt_id, payload_hash=payload_hash)
        if (attempt.get('work_id') != work_id or attempt.get('payload_hash') != payload_hash
                or attempt['status'] != 'settled' or attempt.get('outcome') != 'committed'
                or receipt.get('identity') != expected or not reusable
                or receipt.get('effect') != 'read' or receipt.get('cleanup_complete') is not True):
            raise RecoveryDeferred('read_receipt_identity_mismatch')
        path = Path(result['output_ref'])
        if path.parent.resolve() != self.root / attempt_id or path.is_symlink():
            raise RecoveryDeferred('output_path_mismatch')
        try:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != result['output_sha256']:
                raise ValueError('hash mismatch')
            record = json.loads(data)
            if (record['work_id'], record['payload_hash'], record['account_id'], record['attempt_id']) != (
                    work_id, payload_hash, attempt['account_id'], attempt_id):
                raise ValueError('identity mismatch')
            if (record.get('route_id') != attempt['route_id']
                    or not isinstance(record.get('exit_id'), str) or not record['exit_id']
                    or type(record.get('exit_generation')) is not int
                    or record['exit_generation'] < 0):
                raise ValueError('Route provenance mismatch')
            if record['delivery_pending']:
                raise RecoveryDeferred('delivery_pending_original_account')
            output = record['output']
            if partial and output is None:
                return None
            output['output_dir'] = Path(output['output_dir'])
            return CrawlOutput(**output)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RecoveryDeferred('output_reconciliation_required') from error

    def _verification_stop(self, attempt_id, account_id, claimed=None, *, route=None):
        """A callback may mutate account risk state: never blindly replay it.

        Dedicated progress receipts describe notification delivery only. Their
        incident namespace cannot clear a business READ retry streak.
        """
        state = self.recovery.snapshot()
        if verification_isolation(state, attempt_id):
            return
        attempt = state['attempts'][attempt_id]
        snapshot = getattr(route, 'snapshot', None)
        # The exact current Route may already have committed the IPC risk
        # notification. Carry that proof into the existing notification receipts,
        # rather than incrementing risk/cooldown again via the business callback.
        # A paused account alone is never proof for this attempt or a takeover.
        route_notified = bool(claimed is not None
            and getattr(route, 'account_risk_recorded', False) is True
            and getattr(snapshot, 'managed', False) is True
            and getattr(snapshot, 'operation_id', None) == attempt['route_id']
            and getattr(snapshot, 'account_id', None) == account_id == attempt['account_id']
            and claimed.operation.token == attempt['account_operation_token']
            and attempt.get('read_result', {}).get('receipt', {}).get('kind') == 'verification')
        begin = _key('verification-notify', attempt_id, 'begin')
        complete = _key('verification-notify', attempt_id, 'complete')
        incident = 'verification-notify:' + attempt_id
        evidence = json.dumps({'attempt_id': attempt_id, 'account_id': account_id},
                              sort_keys=True, separators=(',', ':'))
        error = CrawlerVerificationError('采集账号需要平台验证')
        error.account_id = account_id
        error.actual_account_id = account_id
        error.reason = 'verification_delivery_pending'
        error.account_risk_recorded = False
        error.verification_delivery_pending = True
        try:
            progress = self.recovery.snapshot()['progress_ids']
            for key in (begin, complete):
                if key in progress and progress[key]['evidence_ref'] != evidence:
                    raise RecoveryDeferred('verification_notification_identity_mismatch')
            if complete in progress:
                error.account_risk_recorded = True
                error.verification_delivery_pending = False
                error.reason = 'platform_verification_required'
            elif begin not in progress and claimed is not None:
                self._write(self.recovery.progress, begin, progress_id=begin,
                            incident_id=incident, evidence_ref=evidence)
                if route_notified:
                    pass  # Persist the exact existing notification below.
                elif self.on_verification is not None:
                    self.on_verification(claimed)
                else:
                    from .account_rotation import AccountRotationManager
                    AccountRotationManager(self.pool.accounts, self.pool.cipher).cool_down_after_risk(
                        account_id, require_verification=True)
                self._write(self.recovery.progress, complete, progress_id=complete,
                            incident_id=incident, evidence_ref=evidence)
                error.account_risk_recorded = True
                error.verification_delivery_pending = False
                error.reason = 'platform_verification_required'
        except Exception as cause:
            # Failure (including an unknown callback result) remains a platform
            # hard stop with an explicit unresolved notification boundary.
            raise error from cause
        if error.account_risk_recorded:
            account = self.pool.accounts.get(account_id) or {}
            if account.get('pause_reason') == 'ACCOUNT_CHALLENGE':
                attempt = state['attempts'][attempt_id]
                isolation = _key('verification-isolation', attempt_id)
                evidence = json.dumps({'attempt_id': attempt_id, 'account_id': account_id,
                                       'auth_generation': attempt['auth_generation']},
                                      sort_keys=True, separators=(',', ':'))
                self._write(self.recovery.progress, isolation, progress_id=isolation,
                            incident_id='verification-isolation:' + attempt_id, evidence_ref=evidence)
                return
        raise error

    def _ordered(self, state):
        attempts = list(state['attempts'].items())
        sequences = [a.get('sequence') for _, a in attempts]
        if (any(type(n) is not int or n < 1 for n in sequences)
                or len(sequences) != state['launches']
                    or sorted(sequences) != list(range(1, state['launches'] + 1))):
            raise RecoveryDeferred('attempt_sequence_reconciliation_required')
        return sorted(attempts, key=lambda pair: pair[1]['sequence'])

    def _failure(self, attempt):
        receipt = attempt['read_result']['receipt']
        return FailureEvidence(kind=FailureKind.EMPTY_OUTPUT if read_is_empty(attempt) else FailureKind(receipt['kind']), scope=FaultScope(receipt['scope']),
            outcome=Outcome.COMMITTED, effect=Effect.READ, source='platform_adapter',
            code=receipt['code'], phase=receipt['producer_phase'], account_id=attempt['account_id'],
            operation_token=attempt['account_operation_token'], receipt_ref=attempt['account_operation_token'])

    def _decision(self, state, attempt, excluded, *, resumed_candidate=None):
        failure = self._failure(attempt)
        work_id, account_id = attempt['work_id'], attempt['account_id']
        plan = BudgetPlan(**{**state['plan'], 'eligible_accounts': tuple(state['plan']['eligible_accounts'])})
        incident = json.dumps([work_id, account_id], separators=(',', ':'), ensure_ascii=False)
        diagnostic_accounts = {a['account_id'] for a in state['attempts'].values()
            if a.get('work_id') == work_id and a.get('read_result', {}).get('receipt', {}).get('code') == failure.code}
        self.check()
        return decide_recovery(failure, RecoveryContext(plan=plan,
            launches=state['launches'], local_retries=state['incidents'].get(incident, 0),
            waited_ms=self.local_wait.used_ms if self.local_wait is not None else state['wait_used_ms'], execution_valid=True, account_authorized=True,
            exit_valid=True, old_operation_ended=True, result_reconciled=True, auth_settled=True,
            safety_checks_clear=True, request_headroom=True, account_bound=False,
            account_switch_allowed=True, other_eligible_available=(resumed_candidate is not None or bool(set(plan.eligible_accounts)-excluded-
                (set() if failure.kind == FailureKind.AUTH_INVALID else {account_id}))),
            shared_cooldown_active=bool(state['shared_cooldowns']),
            shared_recovery_confirmed=transport_recovered(state, attempt),
            local_retry_limit=plan.short_retry_limit if (failure.kind == FailureKind.EMPTY_OUTPUT
                or failure.phase in {'browser_start','homepage','login_readiness'}
                or is_search_read_timeout(failure.kind, failure.scope, failure.phase, failure.code)
                or is_transport_read_failure(failure.kind, failure.scope, failure.phase, failure.code)) else 0,
            diagnostic_timeout_allowed=failure.code == 'PAGE_INITIALIZATION_TIMEOUT' and failure.phase == 'homepage',
            diagnostic_accounts_used=len(diagnostic_accounts)))

    def _global_stop(self, state):
        try:
            if self.pool.check_refresh_stops(state):
                raise RecoveryDeferred('fixed_exit_not_valid')
        except AccountWaitDeferred as error:
            raise RecoveryDeferred(error.reason) from error
        for attempt_id, attempt in self._ordered(state):
            receipt = attempt.get('read_result', {}).get('receipt', {})
            if (receipt.get('kind') == 'verification'
                    or _key('verification-notify', attempt_id, 'begin') in state['progress_ids']):
                self._verification_stop(attempt_id, attempt['account_id'])
                if not verification_recorded(self.recovery.snapshot(), attempt_id):
                    raise RecoveryDeferred('verification_delivery_pending')
            if receipt.get('kind') in {'exit_changed', 'cancelled', 'execution_lost'}:
                raise RecoveryDeferred(self._decision(state, attempt, set()).reason)

    def _selection(self, state, work_id, *, reconciled_waits=None):
        """One policy path for live recovery and restart, with atomic retry charge."""
        excluded, excluded_generations, preferred = set(), set(), None
        required = None
        for attempt_id, attempt in self._ordered(state):
            receipt = attempt.get('read_result', {}).get('receipt', {})
            if (attempt.get('work_id') == work_id and attempt.get('outcome') == Outcome.NOT_STARTED.value
                    and attempt.get('settled_by_claim') == self.recovery.claim_token):
                preferred = attempt['account_id']
            if attempt.get('work_id') != work_id or not read_needs_recovery(attempt):
                continue
            disposition = effective_disposition(attempt)
            proof = (reconciled_waits or {}).get(attempt_id)
            if (proof is None and transport_recovered(state, attempt)
                    and disposition.get('action') == Action.WAIT_AND_RESUME.value
                    and disposition.get('reason') == 'shared_resource_cooldown'):
                from .collection_recovery_reconcile import _artifact
                try:
                    proof = _artifact(self, attempt_id, attempt)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise RecoveryDeferred('output_reconciliation_required') from error
            if proof is not None and not attempt.get('disposition_resolution'):
                decision = self._decision(state, attempt, excluded)
                if decision.action == Action.WAIT_AND_RESUME and decision.reason == 'eligible_pool_unavailable':
                    candidate = self._pool_resume_candidate(state, attempt)
                    decision = self._decision(state, attempt, excluded, resumed_candidate=candidate)
                if decision.action == Action.WAIT_AND_RESUME:
                    raise RecoveryDeferred(decision.reason)
                disposition = self._write(self.recovery.record_disposition,
                    _key('resolve-disposition', attempt_id), attempt_id,
                    action=decision.action, reason=decision.reason, reconciled_wait=proof)
                state = self.recovery.snapshot()
            elif not disposition and not attempt.get('disposition_resolution'):
                decision = self._decision(state, attempt, excluded)
                disposition = self._write(self.recovery.record_disposition,
                    _key('disposition', attempt_id), attempt_id,
                    action=decision.action, reason=decision.reason)
                state = self.recovery.snapshot()
            if attempt.get('disposition_resolution') and not disposition:
                if attempt['disposition']['reason'] == 'eligible_pool_unavailable':
                    # Resolving the WAIT does not make the last failed identity
                    # healthy. A refreshed candidate is allowed only because its
                    # own generation differs, checked again under the account FD.
                    excluded.add(attempt['account_id'])
                    excluded_generations.add((attempt['account_id'], attempt['auth_generation']))
                    preferred = None
                    required = None
                continue
            action = Action(disposition['action'])
            if action == Action.RETRY_CURRENT:
                preferred = attempt['account_id']
                # Only this accepted startup refusal carries a same-account
                # requirement across reentry; ordinary retry policy is unchanged.
                required = (attempt['account_id']
                    if receipt.get('kind') == FailureKind.STARTUP_REJECTED.value else None)
            elif action == Action.SWITCH_ACCOUNT:
                required = None
                if receipt['kind'] != 'auth_invalid':
                    excluded.add(attempt['account_id'])
                    excluded_generations.add((attempt['account_id'], attempt['auth_generation']))
                preferred = None
            else:
                if action == Action.WAIT_AND_RESUME:
                    self._wait(disposition['reason'])
                raise RecoveryDeferred(disposition['reason'])
        return preferred, excluded_generations, required

    def completed_reads(self, phase):
        """Return hash-verified settled results, without replaying any operation.

        Descriptors are the original input supplied to read(). Pending work and
        unresolved waiting belong to reconciliation, never file-glob recovery.
        """
        if not self._unknowns_resolved(allow_empty=True):
            raise RecoveryDeferred('database_commit_unknown')
        if phase not in {'search', 'detail', 'creator'}:
            raise ValueError('READ phase must be search, detail or creator')
        self.check()
        state = self.recovery.snapshot()
        if state is None:
            raise RecoveryDeferred('recovery_budget_not_frozen')
        self._global_stop(state)
        if any(a['status'] != 'settled' for a in state['attempts'].values()):
            raise RecoveryDeferred('reconcile_original_attempt')
        if state['active_wait'] is not None or state['wait_clock_regressed']:
            raise RecoveryDeferred('reconcile_active_wait')
        if state['shared_cooldowns']:
            raise RecoveryDeferred('shared_recovery_probe_required')
        completed = []
        seen = set()
        for attempt_id, attempt in state['attempts'].items():
            receipt = attempt.get('read_result', {}).get('receipt', {})
            if attempt['phase'] != phase or not read_is_success(attempt):
                continue
            work_id = attempt.get('work_id')
            work = state.get('works', {}).get(work_id)
            if not isinstance(work, dict):
                raise RecoveryDeferred('work_descriptor_missing')
            descriptor = work.get('descriptor')
            if (not isinstance(descriptor, dict) or set(descriptor) != {'phase', 'input'}
                    or descriptor['phase'] != phase):
                raise RecoveryDeferred('work_descriptor_mismatch')
            encoded = json.dumps(descriptor, sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=False, allow_nan=False)
            fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
            if work.get('payload_hash') != fingerprint or work_id in seen:
                raise RecoveryDeferred('work_descriptor_mismatch')
            output = self._load(attempt_id, attempt, work_id, fingerprint)
            self.check()
            completed.append((work_id, descriptor['input'], output))
            seen.add(work_id)
        return completed

    def read(self, work_id, phase, descriptor, read_call, after_read_before_close=None):
        self._reconcile_busy_intents()
        if not self._unknowns_resolved(allow_empty=True):
            raise RecoveryDeferred('database_commit_unknown')
        if phase not in {'search', 'detail', 'creator'}:
            raise ValueError('READ phase must be search, detail or creator')
        self.check()
        if any(effective_disposition(a).get('reason') == 'fault_scope_unconfirmed'
               for a in self.recovery.snapshot()['attempts'].values()):
            self.reconcile()
        binding = self._write(self.recovery.bind_work, _key('work', work_id),
                              work_id=work_id, descriptor={'phase': phase, 'input': descriptor})
        payload_hash = binding['payload_hash']
        launch_retry_account = None
        while True:
            self.check()
            state = self.recovery.snapshot()
            self._global_stop(state)
            pending = [a for a in state['attempts'].values() if a['status'] != 'settled']
            if pending:
                self._wait('reconcile_original_attempt')
                raise RecoveryDeferred('reconcile_original_attempt')
            for attempt_id, attempt in state['attempts'].items():
                if (attempt.get('work_id') == work_id and
                        read_is_success(attempt)):
                    if state['active_wait'] is not None or state['wait_clock_regressed']:
                        raise RecoveryDeferred('reconcile_active_wait')
                    return self._load(attempt_id, attempt, work_id, payload_hash)
            if state['active_wait'] and state['active_wait']['reason'] not in {
                    'account_pool', 'route_capacity', 'exit_capacity',
                    'shared_resource_cooldown', 'shared_recovery_probe_required'}:
                self._write(self.recovery.wait, uuid4().hex, event='checkpoint',
                            now_ms=self.clock_ms(), reason=state['active_wait']['reason'])
                raise RecoveryDeferred('reconcile_active_wait')
            if state['shared_cooldowns']:
                self._wait('shared_recovery_probe_required')
                # Trusted probe integration is deliberately explicit. No expiry
                # or callback absence is evidence that the shared exit recovered.
                if self.probe_shared is None:
                    raise RecoveryDeferred('shared_recovery_probe_required')
                for shared_key in state['shared_cooldowns']:
                    self.check()
                    proof = self.probe_shared(shared_key)
                    if not isinstance(proof, str) or not proof:
                        raise RecoveryDeferred('shared_recovery_probe_required')
                    self._write(self.recovery.clear_shared, uuid4().hex, shared_key=shared_key,
                                probe_receipt=proof, recovered=True)
                self.wait_event('end', 'shared_probe')
            preferred, excluded_generations, required = self._selection(self.recovery.snapshot(), work_id)
            attempt_id, claim_token = uuid4().hex, uuid4().hex
            directory = self.root / attempt_id
            directory.mkdir()
            operation = None
            original_error = None
            hook_error = None
            capacity_busy = None
            prepare_invoked = False
            preprepare_error = None
            prepared = None
            read_invoked = False
            launch_uncommitted = False
            try:
                with self.pool.claim(claim_token, exclude_generations=excluded_generations,
                                     preferred_id=preferred, required_id=required or launch_retry_account) as claimed:
                    account_id = claimed.account['id']
                    if self.on_account:
                        self.on_account(claimed)
                    with bind_read_operation(operation_token=claimed.operation.token,
                            account_id=account_id, phase=phase, attempt_id=attempt_id,
                            payload_hash=payload_hash, receipt_path=directory / 'terminal.json') as operation:
                        try:
                            with self.route_factory(account_id) as route:
                                try:
                                    self.check()
                                    route_id = route.snapshot.operation_id
                                    observed_exit = route.snapshot.observed_exit_ip
                                    generation = route.snapshot.exit_generation
                                    if (not isinstance(route_id, str) or not route_id
                                            or not isinstance(observed_exit, str) or not observed_exit
                                            or type(generation) is not int or generation < 0):
                                        raise ValueError('fresh Route identity and fixed exit required')
                                    exit_id = json.dumps([observed_exit, generation], separators=(',', ':'))
                                    self._reconcile_busy_intents()
                                    if self.local_wait is not None:
                                        from .collection_wait import RecoveryWaitExhausted
                                        try:
                                            self.local_wait.check()
                                        except RecoveryWaitExhausted as error:
                                            raise self._local_deferred(error) from error
                                    prepare_invoked = True
                                    prepared = self._write(self.recovery.prepare, attempt_id, account_id=account_id,
                                        auth_generation=account_auth_generation(claimed.account), route_id=route_id,
                                        incident_id=work_id, phase=phase, effect=Effect.READ, now_ms=self.clock_ms(),
                                        work_id=work_id, payload_hash=payload_hash,
                                        account_operation_token=claimed.operation.token)
                                    if not prepared.get('launch_allowed'):
                                        raise RecoveryDeferred('prepare_reconciliation_required')
                                    # Preparation can itself wait for SQLite. Recheck
                                    # after its durable grant and before any producer.
                                    self.check()
                                    if self.local_wait is not None:
                                        try:
                                            self.local_wait.check()
                                        except RecoveryWaitExhausted as error:
                                            raise self._local_deferred(error) from error
                                    from .crawler_route import issue_route_execution
                                    issue_route_execution(route)
                                    self.check()
                                    output = None
                                    try:
                                        read_invoked = True
                                        output = read_call(claimed, route, directory)
                                    except Exception as error:
                                        from backend.investigation_creation.errors import LeaseLostError
                                        from backend.task_admission.store import AdmissionError
                                        if isinstance(error, (LeaseLostError, AdmissionError)):
                                            raise
                                        if operation.confirms_uncommitted_launch(error, route_id=route_id, health=self.health):
                                            # This exception survived every adapter finalizer;
                                            # cleanup errors replace it and cannot use the latch.
                                            launch_uncommitted = True
                                            raise RecoveryDeferred('collection_launch_uncommitted') from error
                                        original_error = error
                                        if isinstance(error, CrawlerReadError):
                                            if getattr(error, 'partial_output_unknown', False):
                                                hook_error = error
                                            partial = getattr(error, 'partial_output', None)
                                            if isinstance(partial, CrawlOutput):
                                                output = partial
                                    # Capture returned data privately before delivery. It is
                                    # not reusable until a verified receipt is in the ledger.
                                    raw = asdict(output) if isinstance(output, CrawlOutput) else None
                                    if raw is not None:
                                        raw['output_dir'] = str(raw['output_dir'])
                                    envelope = dict(empty_policy='producer_receipt' if phase == 'creator' else 'retry_v1', work_id=work_id, payload_hash=payload_hash,
                                        account_id=account_id, attempt_id=attempt_id, output=raw,
                                        route_id=route_id, exit_id=observed_exit, exit_generation=generation,
                                        delivery_pending=(original_error is None and after_read_before_close is not None)
                                                         or hook_error is not None)
                                    publish_json(directory / 'provisional.json', envelope, health=self.health)
                                    if original_error is None and after_read_before_close is not None:
                                        try:
                                            after_read_before_close(output, route, directory)
                                            # The hook adds verified media provenance/local
                                            # paths. Keep provisional input, publish final data.
                                            delivered = asdict(output)
                                            delivered['output_dir'] = str(delivered['output_dir'])
                                            envelope['output'] = delivered
                                            envelope['delivery_pending'] = False
                                        except Exception as error:
                                            hook_error = error
                                except CollectionRouteError as error:
                                    if (prepared is None and not read_invoked
                                            and getattr(error, 'uncommitted_mutation', None) == self.recovery.prepare):
                                        prepare_invoked = False
                                    if prepare_invoked:
                                        if (prepared is None or not prepared.get('launch_allowed')
                                                or (read_invoked and not launch_uncommitted)):
                                            raise
                                    elif getattr(error, 'reason', None) not in {
                                            'database_read_budget_unavailable', 'database_read_wait_exhausted',
                                            'database_mutation_wait_exhausted', 'database_busy_reconcile_before_resume',
                                            'wait_budget_exhausted'}:
                                        raise
                                    # No prepare or READ was invoked. Exit the original
                                    # Route normally before declaring a non-auth outcome.
                                    preprepare_error = error
                            if preprepare_error is not None:
                                self.check()
                                claimed.operation.confirm_non_auth_failure()
                                if not prepare_invoked:
                                    raise preprepare_error
                        except RouteCapacityBusy as error:
                            # Only pre-body capacity rejection is safe to retry.
                            if attempt_id in self.recovery.snapshot()['attempts']:
                                raise
                            claimed.operation.confirm_non_auth_failure()
                            capacity_busy = error
                        if capacity_busy is None and preprepare_error is None:
                            try:
                                operation.confirm_safe_end()
                            except RuntimeError as error:
                                raise RecoveryDeferred('read_safe_end_unconfirmed') from error
                            receipt = operation.receipt
                            failure = operation.failure_evidence
                            if (receipt is None or failure.outcome == Outcome.UNKNOWN
                                    or failure.effect != Effect.READ):
                                raise RecoveryDeferred('read_result_unknown')
                            if receipt['status'] == 'success' and raw is None:
                                raise RecoveryDeferred('successful_output_missing')
                            publish_json(directory / 'result.json', envelope, health=self.health)
                            path = directory / 'result.json'
                            self._write(self.recovery.record_read_result, _key('result', attempt_id), attempt_id,
                                receipt=receipt, output_ref=str(path), output_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                            if hook_error is not None:
                                # The child READ is known, but the parent hook may
                                # have an unknown side effect. Keep both owners pending.
                                raise RecoveryDeferred('delivery_pending_original_account') from hook_error
                            if failure.kind == FailureKind.VERIFICATION:
                                # Record the risk boundary before releasing the
                                # account. Unknown notification keeps its original
                                # pending operation/FD, including after a crash.
                                try:
                                    self._verification_stop(attempt_id, account_id, claimed, route=route)
                                    claimed.operation.confirm_non_auth_failure()
                                except CrawlerVerificationError as error:
                                    original_error = error
                                    if error.account_risk_recorded:
                                        claimed.operation.confirm_non_auth_failure()
                                    raise
                            if failure.kind == FailureKind.VERIFICATION:
                                pass  # Isolated and settled above; use the shared selection below.
                            elif failure.kind == FailureKind.AUTH_INVALID:
                                claimed.operation.confirm_auth_invalid(failure,
                                    expected_auth_revision=claimed.account['auth_state_revision'],
                                    profile_generation=claimed.account['profile_generation'])
                            elif receipt['status'] == 'success':
                                claimed.operation.confirm_success()
                            else:
                                claimed.operation.confirm_non_auth_failure()
                if preprepare_error is not None:
                    self.check()
                    self._write(self.recovery.settle, _key('not-started', attempt_id), attempt_id,
                        outcome=Outcome.NOT_STARTED, evidence_ref='runner:unstarted:' + attempt_id,
                        old_operation_ended=True, reconciled=True)
                    if launch_uncommitted:
                        launch_retry_account = account_id
                        waiting = self._wait('collection_launch_uncommitted')
                        self.wait_pause(min(.01, waiting['remaining_ms'] / 1000))
                        self.wait_event('end', 'collection_launch_uncommitted')
                        continue
                    raise preprepare_error
                if capacity_busy is not None:
                    waiting = self._wait(capacity_busy.reason)
                    self.check()
                    self.wait_pause(min(1, waiting['remaining_ms'] / 1000))
                    self.wait_event('end', capacity_busy.reason)
                    continue
            except (AccountWaitDeferred, AccountOperationPending, RecoveryBlocked) as error:
                if isinstance(original_error, CrawlerVerificationError):
                    self._verification_stop(attempt_id, account_id, claimed)
                reason = ('delivery_pending_original_account' if hook_error is not None
                          else getattr(error, 'reason', 'original_operation_pending'))
                self._wait(reason)
                raise RecoveryDeferred(reason) from error
            # Reacquiring an account or waiting for Route capacity is not a READ
            # outcome. Release the local binding only after its known receipt
            # and account/Route settlement, before applying normal recovery policy.
            launch_retry_account = None
            if receipt['status'] == 'success' and not read_is_empty(self.recovery.snapshot()['attempts'][attempt_id]):
                self._finish_read(attempt_id, self.recovery.snapshot()['attempts'][attempt_id])
                return self._load(attempt_id, self.recovery.snapshot()['attempts'][attempt_id], work_id, payload_hash)
            self._finish_read(attempt_id, self.recovery.snapshot()['attempts'][attempt_id])
            self._selection(self.recovery.snapshot(), work_id)
