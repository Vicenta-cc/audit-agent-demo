"""Opt-in recovery accounting. No platform calls, leases, sleeps or entry points.

All mutations fence the Run in its own SQLite database. Receipts acknowledge
accounting only: a replayed prepare never grants another external execution.
Caller-supplied receipt/probe references must come from trusted reconciliation.
"""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .collection_recovery import read_is_success, read_needs_recovery, read_output_metadata
from .collection_busy_intent import WAIT_CAP_MS, make_intent, validate_intent
from .collection_recovery import Action, BudgetPlan, Effect, FailureKind, FaultScope, Outcome, is_search_read_timeout, is_transport_read_failure, transport_recovered
from backend.investigation_creation.errors import LeaseLostError


class RecoveryConflict(ValueError):
    pass


class RecoveryBlocked(RuntimeError):
    pass


class RecoveryMutationBusy(sqlite3.OperationalError):
    """Exact ledger mutation did not commit; emitted after successful cleanup.

    The retry capability is process-local and must never be serialized as launch
    authority. Only BEGIN BUSY or active-transaction COMMIT BUSY qualifies.
    """
    phase = 'begin_not_started_closed'

    def __init__(self, operation_token, payload_hash, retry, busy_event_token):
        self.operation_token, self.payload_hash = operation_token, payload_hash
        self.retry = retry
        self.busy_event_token = busy_event_token
        self.sqlite_errorcode = sqlite3.SQLITE_BUSY
        super().__init__('Recovery mutation busy; rollback/close confirmed')


class RecoveryBeginBusy(RecoveryMutationBusy):
    phase = 'begin_not_started_closed'


class RecoveryCommitBusy(RecoveryMutationBusy):
    phase = 'commit_busy_rolled_back_closed'


class RecoveryCommitUnknown(RuntimeError):
    def __init__(self, operation_token, payload_hash, *, phase='commit'):
        self.operation_token, self.payload_hash = operation_token, payload_hash
        self.phase = phase
        super().__init__('Recovery commit outcome unknown; query the original receipt')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _text(value):
    if not isinstance(value, str) or not value:
        raise ValueError('nonempty identity required')
    return value


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError('nonnegative integer required')
    return value


class CollectionRecoveryStore:
    """local_health_check must be a fast in-memory check (LeaseHeartbeat.check).

    Do not pass checkpoint/checkpoint_once: mutations call this inside the Run
    writer transaction, where callbacks must not open a DB or wait on resources.
    """
    def __init__(self, db_path, run_id, claim_token, *, local_health_check):
        self.db_path = Path(db_path)
        self.run_id, self.claim_token = _text(run_id), _text(claim_token)
        if not callable(local_health_check):
            raise ValueError('explicit fast local health check required')
        self.local_health_check = local_health_check

    @staticmethod
    def install(db_path, *, check=lambda: None, deadline=None, before_wait=lambda: None):
        """Explicit caller opt-in; never invoked by construction or mutation."""
        import time
        # Standalone migration callers have a small bounded window. Production
        # callers supply their already confirmed execution deadline and journal.
        deadline = time.monotonic() + 1 if deadline is None else deadline
        while True:
            check()
            if time.monotonic() >= deadline:
                error = sqlite3.OperationalError('recovery schema initialization deadline exceeded')
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                error.sqlite_errorname = 'SQLITE_BUSY'
                raise error
            db = sqlite3.connect(db_path, timeout=0)
            busy = None
            try:
                names = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('collection_recovery_runs','collection_recovery_receipts')").fetchall()}
                if len(names) == 2:
                    return
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS collection_recovery_runs '
                           '(run_id TEXT PRIMARY KEY, protocol INTEGER NOT NULL, state TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS collection_recovery_receipts '
                           '(run_id TEXT NOT NULL, token TEXT NOT NULL, payload_hash TEXT NOT NULL, '
                           'result TEXT NOT NULL, PRIMARY KEY(run_id, token))')
                db.commit()
            except sqlite3.OperationalError as error:
                if getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                    raise
                busy = error
            finally:
                try:
                    if db.in_transaction:
                        db.rollback()
                        if db.in_transaction:
                            raise RecoveryBlocked('schema rollback unconfirmed')
                finally:
                    db.close()
            if busy is None:
                return
            wait_deadline = before_wait()
            if wait_deadline is not None:
                deadline = min(deadline, wait_deadline)
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise busy
            time.sleep(min(.01, remaining))

    @staticmethod
    def fingerprint(operation, payload):
        return hashlib.sha256(_json({'operation': operation, 'payload': payload}).encode()).hexdigest()

    def _state(self, db):
        row = db.execute('SELECT protocol,state FROM collection_recovery_runs WHERE run_id=?',
                         (self.run_id,)).fetchone()
        if row is None:
            return None
        if row[0] not in (1, 2):
            raise RecoveryConflict('unsupported recovery protocol')
        state = json.loads(row[1])
        expected_protocol = self._record_protocol(state)
        if row[0] != expected_protocol:
            raise RecoveryConflict('recovery record protocol mismatch')
        if state['plan']['protocol_version'] != 1:
            raise RecoveryConflict('unsupported recovery protocol')
        self._validate_wait_policy(state)
        state.setdefault('works', {})
        return state

    @staticmethod
    def _record_protocol(state):
        # Existing readers reject version 2 rather than silently skipping the
        # effective action stored in a WAIT resolution. The frozen budget is unchanged.
        return 2 if any('decision' in a.get('disposition_resolution', {})
                        for a in state.get('attempts', {}).values()) else 1

    def snapshot(self):
        reader = getattr(self, 'read_recovery', None)
        return reader(self._snapshot) if reader is not None else self._snapshot()

    def _snapshot(self):
        db = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)
        try:
            state = self._state(db)
        except sqlite3.Error as error:
            # Only a successfully closed read permits a caller-specific retry.
            # A close failure replaces the original error and carries no proof.
            db.close()
            error.recovery_snapshot_read_closed = True
            raise
        except BaseException:
            db.close()
            raise
        else:
            db.close()
            return state

    def receipt(self, operation_token, payload_hash):
        reader = getattr(self, 'read_recovery', None)
        return (reader(self._receipt, operation_token, payload_hash) if reader is not None
                else self._receipt(operation_token, payload_hash))

    def _receipt(self, operation_token, payload_hash):
        """Read exact result before deciding what an unknown COMMIT did."""
        db = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)
        try:
            self._state(db)  # Reject incompatible persisted protocol even on replay.
            row = db.execute('SELECT payload_hash,result FROM collection_recovery_receipts '
                             'WHERE run_id=? AND token=?', (self.run_id, _text(operation_token))).fetchone()
            if row is None:
                return None
            if row[0] != payload_hash:
                raise RecoveryConflict('operation token payload mismatch')
            result = json.loads(row[1])
            return {**result, 'replayed': True, 'launch_allowed': False}
        except sqlite3.Error as error:
            db.close()
            error.recovery_snapshot_read_closed = True
            raise
        finally:
            db.close()

    def _commit(self, db):
        db.commit()

    def remaining_wait_ms(self, intents, limit, *, now_ms):
        """Read acknowledged usage plus crash debt before another physical wait.

        This works before schema initialization. Failure to read the budget is
        not authority to grant a new window. Every connection closes before sleep.
        """
        db = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)
        try:
            db.execute('BEGIN')
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            state = self._state(db) if 'collection_recovery_runs' in names else None
            used = 0
            if state is not None:
                limit = min(limit, state['plan']['wait_limit_ms'])
                used = state['wait_used_ms']
                if state['active_wait'] is not None:
                    active = state['active_wait']
                    used += max(0, now_ms - active['last_ms'] - active.get('busy_credit_ms', 0))
            for intent in intents:
                validate_intent(intent, self.run_id)
                receipt = None
                if 'collection_recovery_receipts' in names:
                    receipt = db.execute('SELECT payload_hash FROM collection_recovery_receipts '
                        'WHERE run_id=? AND token=?', (self.run_id, intent['event_token'])).fetchone()
                if receipt is None:
                    used += intent['upper_bound_ms']
                elif receipt[0] != self.fingerprint('busy_wait', intent) or state is None:
                    raise RecoveryConflict('wait accounting receipt identity mismatch')
            return max(0, limit - used)
        finally:
            db.close()

    def _mutate(self, token, operation, payload, change, *, busy_wait_ms=0, busy_event_token=None, busy_intent=None):
        token = _text(token)
        fingerprint = self.fingerprint(operation, payload)
        busy_wait_ms = _number(busy_wait_ms)
        receipt_token, receipt_hash = token, fingerprint
        if busy_wait_ms:
            receipt_token = _text(busy_event_token)
            busy_intent = busy_intent or make_intent(self.run_id, self.claim_token,
                token, fingerprint, receipt_token, WAIT_CAP_MS)
            validate_intent(busy_intent, self.run_id)
            if (busy_intent['claim_token'] != self.claim_token
                    or busy_intent['operation_token'] != token
                    or busy_intent['payload_hash'] != fingerprint
                    or busy_intent['event_token'] != receipt_token
                    or busy_wait_ms > busy_intent['upper_bound_ms']):
                raise RecoveryConflict('BUSY retry intent binding mismatch')
            receipt_hash = self.fingerprint('busy_wait', busy_intent)
        self.local_health_check()
        db = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0)
        try:
            try:
                db.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as error:
                if ((getattr(error, 'sqlite_errorcode', 0) & 255) == sqlite3.SQLITE_BUSY
                        and not db.in_transaction):
                    # finally must close successfully before this proof escapes.
                    busy_event_token = busy_event_token or 'busy-wait:' + uuid4().hex
                    raise RecoveryBeginBusy(token, fingerprint,
                        lambda elapsed_ms=0, intent=busy_intent: self._mutate(token, operation, payload, change,
                            busy_wait_ms=elapsed_ms, busy_event_token=busy_event_token, busy_intent=intent),
                        busy_event_token) from error
                raise
            owned = db.execute("SELECT 1 FROM investigation_runs WHERE id=? AND claim_token=? "
                               "AND status='RUNNING'", (self.run_id, self.claim_token)).fetchone()
            if owned is None:
                raise LeaseLostError('Recovery mutation requires the current RUNNING claim')
            state = self._state(db)
            prior = db.execute('SELECT payload_hash,result FROM collection_recovery_receipts '
                               'WHERE run_id=? AND token=?', (self.run_id, token)).fetchone()
            if prior and prior[0] != fingerprint:
                raise RecoveryConflict('operation token payload mismatch')
            if busy_wait_ms:
                waited = db.execute('SELECT payload_hash,result FROM collection_recovery_receipts '
                                    'WHERE run_id=? AND token=?',
                                    (self.run_id, receipt_token)).fetchone()
                if waited:
                    if waited[0] != receipt_hash:
                        raise RecoveryConflict('busy event token payload mismatch')
                    evidence = json.loads(waited[1])
                    result = evidence.get('operation_result', evidence)
                    return {**result, 'replayed': True, 'launch_allowed': False}
            elif prior:
                return {**json.loads(prior[1]), 'replayed': True, 'launch_allowed': False}
            was_unfrozen = state is None
            if busy_wait_ms and state is not None:
                state['wait_used_ms'] = min(state['plan']['wait_limit_ms'],
                                            state['wait_used_ms'] + busy_wait_ms)
            if busy_wait_ms and state is not None and state['wait_used_ms'] >= state['plan']['wait_limit_ms']:
                result = {'busy_wait_exhausted': True, 'launch_allowed': False}
            elif prior:
                result = {**json.loads(prior[1]), 'launch_allowed': False}
            else:
                state, result = change(state)
            if busy_wait_ms and was_unfrozen:
                # Freeze is the sole mutation allowed without a prior budget.
                # Its confirmed lock wait belongs to that same frozen budget.
                state['wait_used_ms'] = min(state['plan']['wait_limit_ms'], busy_wait_ms)
                if state['wait_used_ms'] >= state['plan']['wait_limit_ms']:
                    result = {**result, 'busy_wait_exhausted': True, 'launch_allowed': False}
            if busy_wait_ms and state['active_wait'] is not None:
                # First apply the original operation's timestamp using only
                # earlier credit. This new interval happened AFTER that timestamp;
                # it must not erase preceding elapsed time (especially wait end).
                # A newly opened wait needs the same future-checkpoint credit.
                state['active_wait']['busy_credit_ms'] = (
                    state['active_wait'].get('busy_credit_ms', 0) + busy_wait_ms)
            self._validate_wait_policy(state)
            self.local_health_check()
            db.execute('INSERT INTO collection_recovery_runs VALUES(?,?,?) '
                       'ON CONFLICT(run_id) DO UPDATE SET protocol=excluded.protocol,state=excluded.state',
                       (self.run_id, self._record_protocol(state), _json(state)))
            if prior is None:
                db.execute('INSERT INTO collection_recovery_receipts VALUES(?,?,?,?)',
                           (self.run_id, token, fingerprint, _json(result)))
            if busy_wait_ms:
                event_result = dict(busy_event_token=receipt_token, busy_charged_ms=busy_wait_ms,
                    busy_accounting_conservative=False, operation_result=result, launch_allowed=False)
                # A prior business receipt cannot acknowledge this invocation's
                # new physical wait. Both receipts and its debit commit together.
                db.execute('INSERT INTO collection_recovery_receipts VALUES(?,?,?,?)',
                           (self.run_id, receipt_token, receipt_hash, _json(event_result)))
            self.local_health_check()
            try:
                self._commit(db)
            except Exception as error:
                if (isinstance(error, sqlite3.OperationalError)
                        and getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY
                        and db.in_transaction):
                    # SQLite explicitly leaves this transaction active. Do not
                    # sleep while holding the writer: rollback/close below must
                    # succeed before the exact retry capability can escape.
                    busy_event_token = busy_event_token or 'busy-wait:' + uuid4().hex
                    raise RecoveryCommitBusy(token, fingerprint,
                        lambda elapsed_ms=0, intent=busy_intent: self._mutate(token, operation, payload, change,
                            busy_wait_ms=elapsed_ms, busy_event_token=busy_event_token, busy_intent=intent),
                        busy_event_token) from error
                raise RecoveryCommitUnknown(receipt_token, receipt_hash) from error
            return {**result, 'replayed': prior is not None}
        finally:
            try:
                try:
                    if db.in_transaction:
                        db.rollback()
                        if db.in_transaction:
                            raise RecoveryBlocked('recovery rollback unconfirmed')
                finally:
                    db.close()
            except Exception as error:
                # Cleanup failure must not discard the original receipt identity
                # or falsely certify a safe BEGIN/body replay.
                raise RecoveryCommitUnknown(receipt_token, receipt_hash, phase='cleanup') from error

    def reconcile_busy_intent(self, intent):
        """Debit missing accounting evidence under the current claim, never replay work."""
        validate_intent(intent, self.run_id)
        def change(state):
            self._required(state)
            amount = intent['upper_bound_ms']
            state['wait_used_ms'] = min(state['plan']['wait_limit_ms'],
                                        state['wait_used_ms'] + amount)
            # An uncertain upper bound is not real elapsed time. Never credit it
            # against a future active-wait checkpoint.
            return state, dict(busy_event_token=intent['event_token'],
                busy_charged_ms=amount, busy_accounting_conservative=True,
                busy_wait_exhausted=state['wait_used_ms'] >= state['plan']['wait_limit_ms'],
                launch_allowed=False)
        return self._mutate(intent['event_token'], 'busy_wait', intent, change)

    def finish_schema_wait(self, intent, elapsed_ms):
        """Account a completed schema wait; an interrupted one uses its bound."""
        validate_intent(intent, self.run_id)
        elapsed_ms = max(1, _number(elapsed_ms))
        if elapsed_ms > intent['upper_bound_ms']:
            raise RecoveryConflict('schema wait exceeded confirmed bound')
        def change(state):
            self._required(state)
            state['wait_used_ms'] = min(state['plan']['wait_limit_ms'],
                                       state['wait_used_ms'] + elapsed_ms)
            return state, dict(busy_event_token=intent['event_token'],
                busy_charged_ms=elapsed_ms, busy_accounting_conservative=False,
                busy_wait_exhausted=state['wait_used_ms'] >= state['plan']['wait_limit_ms'],
                launch_allowed=False)
        # This acknowledges the schema wait. A lock encountered while recording
        # it is a separate physical wait and must receive its own immutable event.
        return self._mutate(intent['event_token'], 'busy_wait', intent, change)

    def finish_read_wait(self, intent, elapsed_ms):
        """Settle a closed-read wait once; its interval is already in wall time."""
        validate_intent(intent, self.run_id)
        elapsed_ms = max(1, _number(elapsed_ms))
        if elapsed_ms > intent['upper_bound_ms']:
            raise RecoveryConflict('read wait exceeded confirmed bound')
        def change(state):
            self._required(state)
            state['wait_used_ms'] = min(state['plan']['wait_limit_ms'], state['wait_used_ms'] + elapsed_ms)
            if state['active_wait'] is not None:
                state['active_wait']['busy_credit_ms'] = state['active_wait'].get('busy_credit_ms', 0) + elapsed_ms
            return state, dict(busy_event_token=intent['event_token'], busy_charged_ms=elapsed_ms,
                busy_accounting_conservative=False,
                busy_wait_exhausted=state['wait_used_ms'] >= state['plan']['wait_limit_ms'], launch_allowed=False)
        return self._mutate(intent['event_token'], 'busy_wait', intent, change)

    @staticmethod
    def _required(state):
        if state is None:
            raise RecoveryConflict('budget must be frozen first')
        return state

    @staticmethod
    def _validate_wait_policy(state):
        policy = state.get('wait_policy')
        if policy is not None and policy != 'claim_local_v1':
            raise RecoveryConflict('unsupported recovery wait policy')
        if 'wait_policy' in state and policy is None:
            raise RecoveryConflict('unsupported recovery wait policy')
        if policy == 'claim_local_v1' and (state.get('wait_used_ms', 0) != 0
                or state.get('active_wait') is not None
                or state.get('wait_high_water_ms', 0) != 0
                or state.get('wait_clock_regressed', False)):
            raise RecoveryConflict('local wait policy has contradictory legacy wait state')

    def freeze(self, token, plan: BudgetPlan, *, wait_policy=None):
        if not isinstance(plan, BudgetPlan):
            raise ValueError('typed BudgetPlan required')
        if wait_policy not in (None, 'claim_local_v1'):
            raise RecoveryConflict('unsupported recovery wait policy')
        plan_payload = json.loads(_json(asdict(plan)))
        payload = dict(plan_payload)
        if wait_policy is not None:
            payload['wait_policy'] = wait_policy
        def change(state):
            if state is not None:
                if state['plan'] != plan_payload or state.get('wait_policy') != wait_policy:
                    raise RecoveryConflict('frozen budget cannot change')
            else:
                state = dict(plan=plan_payload, launch_limit=plan.launch_limit, launches=0,
                    busy_scans=0, local_retries=0, auth_failures=0, incidents={}, progress_ids={},
                    attempts={}, works={}, auth_invalid={}, cooldowns={}, shared_faults={}, shared_cooldowns={},
                    wait_used_ms=0, wait_high_water_ms=0, wait_clock_regressed=False, active_wait=None)
                if wait_policy is not None:
                    state['wait_policy'] = wait_policy
            return state, {'launch_limit': state['launch_limit']}
        return self._mutate(token, 'freeze', payload, change)

    def bind_work(self, token, *, work_id, descriptor: dict):
        """Bind immutable non-secret input; this grants no launch authority."""
        if not isinstance(descriptor, dict):
            raise ValueError('work descriptor must be an object')
        encoded = _json(descriptor)
        if len(encoded.encode()) > 65536:
            raise ValueError('work descriptor too large')
        canonical = json.loads(encoded)
        def check(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key.lower() in {'password', 'cookie', 'cookies', 'authorization',
                                       'access_token', 'refresh_token', 'secret', 'credentials'}:
                        raise ValueError('credentials forbidden in work descriptor')
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(canonical)
        payload = dict(work_id=_text(work_id), descriptor=canonical,
                       payload_hash=hashlib.sha256(encoded.encode()).hexdigest())
        def change(state):
            self._required(state)
            work = dict(descriptor=canonical, payload_hash=payload['payload_hash'])
            previous = state.setdefault('works', {}).get(work_id)
            if previous is not None and previous != work:
                raise RecoveryConflict('work descriptor cannot change')
            state['works'][work_id] = work
            return state, {'work_id': work_id, 'payload_hash': payload['payload_hash']}
        return self._mutate(token, 'bind_work', payload, change)

    def prepare(self, token, *, account_id, auth_generation, route_id, incident_id, phase,
                effect: Effect, now_ms, work_id=None, payload_hash=None, account_operation_token=None):
        if not isinstance(effect, Effect):
            raise ValueError('typed Effect required')
        payload = dict(account_id=_text(account_id), auth_generation=_text(auth_generation),
            route_id=_text(route_id), incident_id=_text(incident_id), phase=_text(phase),
            effect=effect.value, now_ms=_number(now_ms))
        links = (work_id, payload_hash, account_operation_token)
        if any(value is not None for value in links):
            if not all(value is not None for value in links) or effect != Effect.READ:
                raise ValueError('bound READ requires all work identities')
            payload.update(work_id=_text(work_id), payload_hash=_text(payload_hash),
                           account_operation_token=_text(account_operation_token))
        def change(state):
            self._required(state)
            if work_id is not None:
                work = state.get('works', {}).get(work_id)
                if work is None or work['payload_hash'] != payload_hash:
                    raise RecoveryConflict('bound work hash mismatch')
                if any(a.get('work_id') == work_id and
                       read_is_success(a)
                       for a in state['attempts'].values()):
                    raise RecoveryBlocked('reuse successful work result before another producer launch')
            self._validate_wait_policy(state)
            if state.get('wait_policy') != 'claim_local_v1':
                if state['wait_used_ms'] >= state['plan']['wait_limit_ms']:
                    raise RecoveryBlocked('wait budget exhausted')
                if state['active_wait'] is not None or state['wait_clock_regressed']:
                    raise RecoveryBlocked('end or reconcile the active wait before launching')
            if account_id not in state['plan']['eligible_accounts']:
                raise RecoveryBlocked('account outside frozen eligible pool')
            if any(a['status'] != 'settled' for a in state['attempts'].values()):
                raise RecoveryBlocked('reconcile pending or unknown original attempt first')
            if state['launches'] >= state['launch_limit']:
                raise RecoveryBlocked('launch budget exhausted')
            if _json([account_id, auth_generation]) in state['auth_invalid']:
                raise RecoveryBlocked('authentication generation isolated')
            if any(deadline > now_ms for key, deadline in state['cooldowns'].items()
                   if key in ('pool', 'account:' + account_id)) or state['shared_cooldowns']:
                raise RecoveryBlocked('cooldown requires waiting or a trusted shared probe')
            sequences = [a.get('sequence') for a in state['attempts'].values()]
            if (any(type(n) is not int or n < 1 for n in sequences)
                    or len(sequences) != state['launches']
                    or sorted(sequences) != list(range(1, state['launches'] + 1))):
                raise RecoveryBlocked('reconcile attempts without trustworthy sequence')
            attempt = dict(payload, sequence=state['launches'] + 1,
                           creating_claim=self.claim_token, status='pending', outcome=None)
            state['attempts'][token] = attempt
            state['launches'] += 1
            return state, {'attempt_id': token, 'launch_allowed': True, 'attempt': attempt}
        return self._mutate(token, 'prepare', payload, change)

    def record_read_result(self, token, attempt_id, *, receipt: dict, output_ref: str,
                           output_sha256: str):
        """Persist terminal READ evidence without settling or replaying delivery."""
        if not isinstance(receipt, dict):
            raise ValueError('typed terminal receipt required')
        record = json.loads(_json(receipt))
        fields = {'version', 'identity', 'status', 'kind', 'scope', 'code',
                  'cleanup_complete', 'producer_phase', 'internal_startup_retries', 'effect'}
        if record.get('kind') == 'startup_rejected':
            fields.add('startup_rejection')
        if (set(record) != fields or type(record['version']) is not int or record['version'] != 1
                or record['cleanup_complete'] is not True
                or type(record['internal_startup_retries']) is not int
                or record['internal_startup_retries'] != 0
                or record['status'] not in {'success', 'failed'}
                or record['effect'] != Effect.READ.value
                or record['producer_phase'] not in {'browser_start', 'homepage', 'login_readiness',
                                                     'search', 'detail', 'creator', 'unknown'}
                or not isinstance(record['code'], str) or len(record['code']) > 128
                or len(_json(record).encode()) > 8192):
            raise ValueError('known terminal READ receipt required')
        kind = FailureKind(record['kind'])
        FaultScope(record['scope'])
        if kind in {FailureKind.UNKNOWN, FailureKind.UNKNOWN_RESULT, FailureKind.SQLITE_BUSY}:
            raise ValueError('unknown results require original reconciliation')
        if ((record['status'] == 'success' and
             (kind != FailureKind.EMPTY or record['code'] != 'READ_COMPLETE'))
                or (record['status'] == 'failed' and kind == FailureKind.EMPTY)):
            raise ValueError('terminal status and failure kind disagree')
        if (not isinstance(output_sha256, str) or len(output_sha256) != 64
                or any(c not in '0123456789abcdef' for c in output_sha256)):
            raise ValueError('output SHA256 required')
        result = dict(receipt=record, output_ref=_text(output_ref), output_sha256=output_sha256)
        # New envelopes opt in without reinterpreting historical empty successes.
        path = Path(output_ref)
        if path.is_file():
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != output_sha256:
                raise RecoveryConflict('read output hash mismatch')
            envelope = json.loads(data)
            try:
                result.update(read_output_metadata(record, envelope))
            except ValueError as error:
                raise RecoveryConflict(str(error)) from error
        payload = dict(attempt_id=_text(attempt_id), **result)
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            expected = dict(operation_token=attempt.get('account_operation_token'),
                account_id=attempt['account_id'], phase=attempt['phase'],
                attempt_id=attempt_id, payload_hash=attempt.get('payload_hash'))
            if (not attempt.get('work_id') or attempt['effect'] != Effect.READ.value
                    or record['identity'] != expected):
                raise RecoveryConflict('read receipt identity mismatch')
            previous = attempt.get('read_result')
            if kind == FailureKind.STARTUP_REJECTED:
                from .crawler_read_operation import ReadIdentity, validate_terminal_receipt, current_read_operation
                validate_terminal_receipt(_json(record), ReadIdentity(**expected))
                proof = record['startup_rejection']
                if (proof['route']['operation_id'] != attempt['route_id']
                        or proof['execution']['run_id'] != self.run_id):
                    raise RecoveryConflict('startup rejection binding mismatch')
                if previous is None:
                    operation = current_read_operation()
                    if (proof['execution']['claim_token'] != self.claim_token or operation is None
                            or operation.receipt != record
                            or not operation.accepts_startup_rejection(record)):
                        raise RecoveryConflict('parent startup rejection unconfirmed')
            if previous is not None and previous != result:
                raise RecoveryConflict('read result is immutable')
            if previous is None and attempt['status'] == 'settled':
                raise RecoveryConflict('settled attempt cannot acquire new read evidence')
            attempt['read_result'] = result
            return state, {'attempt_id': attempt_id, 'read_result': result}
        return self._mutate(token, 'record_read_result', payload, change)

    def mark_unknown(self, token, attempt_id):
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            if attempt['status'] == 'settled':
                raise RecoveryConflict('settled attempt cannot become unknown')
            attempt['status'], attempt['outcome'] = 'unknown', Outcome.UNKNOWN.value
            return state, {'attempt_id': attempt_id, 'status': 'unknown'}
        return self._mutate(token, 'unknown', {'attempt_id': _text(attempt_id)}, change)

    def settle(self, token, attempt_id, *, outcome: Outcome, evidence_ref,
               old_operation_ended, reconciled, abandon=False):
        if not isinstance(outcome, Outcome) or type(old_operation_ended) is not bool or type(reconciled) is not bool or type(abandon) is not bool:
            raise ValueError('typed reconciliation evidence required')
        payload = dict(attempt_id=_text(attempt_id), outcome=outcome.value,
            evidence_ref=_text(evidence_ref), old_operation_ended=old_operation_ended,
            reconciled=reconciled, abandon=abandon)
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            if attempt['status'] == 'settled':
                raise RecoveryConflict('attempt already settled')
            if not old_operation_ended or not reconciled:
                raise RecoveryBlocked('original operation must end and reconcile')
            if attempt.get('work_id') and outcome == Outcome.COMMITTED and not attempt.get('read_result'):
                raise RecoveryBlocked('bound committed read requires durable terminal receipt')
            if attempt.get('read_result') and outcome != Outcome.COMMITTED:
                raise RecoveryConflict('known read result cannot be abandoned or rolled back')
            if outcome == Outcome.UNKNOWN:
                if not abandon or attempt['effect'] != Effect.READ.value:
                    raise RecoveryBlocked('unknown mutation needs a receipt or rollback proof')
            elif abandon:
                raise RecoveryConflict('abandon applies only to reconciled unknown reads')
            attempt.update(status='settled', outcome=outcome.value,
                           settlement=payload, settled_by_claim=self.claim_token)
            return state, {'attempt_id': attempt_id, 'status': 'settled'}
        return self._mutate(token, 'settle', payload, change)

    def record_disposition(self, token, attempt_id, *, action: Action, reason, reconciled_wait=None):
        """Atomically persist the decision and charge its one local retry."""
        if not isinstance(action, Action):
            raise ValueError('typed recovery action required')
        decision = dict(attempt_id=_text(attempt_id), action=action.value, reason=_text(reason))
        payload = dict(decision)
        if reconciled_wait is not None:
            payload['reconciled_wait'] = reconciled_wait
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            if (attempt['status'] != 'settled' or attempt.get('effect') != Effect.READ.value
                    or not read_needs_recovery(attempt)):
                raise RecoveryBlocked('disposition requires settled failed READ')
            previous = attempt.get('disposition')
            if reconciled_wait is not None:
                result = attempt.get('read_result', {})
                receipt = result.get('receipt', {})
                network = (is_transport_read_failure(receipt.get('kind'), receipt.get('scope'),
                    receipt.get('producer_phase'), receipt.get('code')) and transport_recovered(state, attempt))
                timeout = is_search_read_timeout(receipt.get('kind'), receipt.get('scope'),
                    receipt.get('producer_phase'), receipt.get('code'))
                if (not previous or previous.get('action') != Action.WAIT_AND_RESUME.value
                        or not ((timeout and previous.get('reason') == 'fault_scope_unconfirmed')
                                or (network and previous.get('reason') == 'shared_resource_cooldown'))
                        or receipt.get('status') != 'failed' or receipt.get('cleanup_complete') is not True
                        or receipt.get('effect') != Effect.READ.value or attempt.get('outcome') != Outcome.COMMITTED.value
                        or reconciled_wait != result or not result.get('output_sha256')
                        or any(a['status'] != 'settled' for a in state['attempts'].values())
                        or state['shared_cooldowns']
                        or action not in {Action.RETRY_CURRENT, Action.SWITCH_ACCOUNT, Action.STOP_OR_DEFER}):
                    raise RecoveryBlocked('search timeout wait evidence unresolved')
                resolution = attempt.get('disposition_resolution')
                if resolution is not None:
                    if (resolution.get('decision') != decision
                            or resolution.get('output_sha256') != result['output_sha256']):
                        raise RecoveryConflict('wait resolution is immutable')
                    return state, decision
            elif previous is not None:
                if previous != decision:
                    raise RecoveryConflict('attempt disposition is immutable')
                return state, previous
            if action == Action.RETRY_CURRENT:
                key = _json([attempt['incident_id'], attempt['account_id']])
                count = state['incidents'].get(key, 0)
                if count >= state['plan']['short_retry_limit']:
                    raise RecoveryBlocked('local retry budget exhausted')
                state['incidents'][key] = count + 1
                state['local_retries'] += 1
            if reconciled_wait is not None:
                attempt['disposition_resolution'] = dict(reason='transport_read_reconciled' if network else 'search_timeout_reconciled',
                    decision=decision, evidence_ref=result['output_ref'], output_sha256=result['output_sha256'],
                    resolved_by_claim=self.claim_token)
            else:
                attempt['disposition'] = decision
            return state, decision
        return self._mutate(token, 'disposition', payload, change)

    def finish_read(self, token, attempt_id, *, exit_id):
        """Atomically account for a proven terminal READ and settle its Run row.

        The caller has already reconciled the original account operation under
        its exclusive stopped-resource proof. No request or account is acquired
        here. Combining the counters and settlement prevents crash double debit.
        """
        payload = dict(attempt_id=_text(attempt_id), exit_id=_text(exit_id))
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            result = attempt.get('read_result')
            if attempt['effect'] != Effect.READ.value or not result:
                raise RecoveryBlocked('terminal READ evidence required')
            if attempt['status'] == 'settled':
                if attempt['outcome'] != Outcome.COMMITTED.value:
                    raise RecoveryConflict('unknown outcome cannot become committed')
                return state, {'attempt_id': attempt_id, 'status': 'settled'}
            receipt = result['receipt']
            account, generation, now = attempt['account_id'], attempt['auth_generation'], attempt['now_ms']
            kind = FailureKind(receipt['kind'])
            if kind == FailureKind.AUTH_INVALID:
                key = _json([account, generation])
                # Earlier versions may have persisted this charge before dying
                # between auth_failure() and settle(). Preserve that exact debit.
                if key not in state['auth_invalid']:
                    state['auth_failures'] += 1
                    state['auth_invalid'][key] = dict(account_id=account,
                        auth_generation=generation, cooldown_until_ms=now)
                state['cooldowns']['account:' + account] = max(now, state['cooldowns'].get('account:' + account, 0))
            if kind in {FailureKind.NETWORK, FailureKind.SEARCH_TIMEOUT, FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT}:
                key = _json([exit_id, receipt['producer_phase'], kind.value, receipt['code'] or kind.value])
                attempt['shared_fault_key'] = key
                accounts = state['shared_faults'].setdefault(key, [])
                if account not in accounts:
                    accounts.append(account)
                # Matching generic READ timeouts are correlation, not proof of
                # a shared outage. Keep the observations and all explicit guards.
                bounded_timeout = is_search_read_timeout(kind, receipt['scope'], receipt['producer_phase'], receipt['code'])
                if (receipt['scope'] == FaultScope.SHARED
                        or kind in {FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT}
                        or (len(accounts) >= 2 and not bounded_timeout)):
                    state['shared_cooldowns'][key] = max(now, state['shared_cooldowns'].get(key, 0))
            attempt.update(status='settled', outcome=Outcome.COMMITTED.value,
                settled_by_claim=self.claim_token, settlement=dict(attempt_id=attempt_id,
                    outcome=Outcome.COMMITTED.value, evidence_ref=result['output_ref'],
                    old_operation_ended=True, reconciled=True, abandon=False))
            return state, {'attempt_id': attempt_id, 'status': 'settled'}
        return self._mutate(token, 'finish_read', payload, change)

    def resume_pool_disposition(self, token, attempt_id, *, account_id, auth_generation):
        """Record a checked candidate, not an account lease or launch permit."""
        payload = dict(attempt_id=_text(attempt_id), account_id=_text(account_id),
                       auth_generation=_text(auth_generation), reason='authorized_pool_available')
        def change(state):
            attempt = self._required(state)['attempts'][attempt_id]
            decision = attempt.get('disposition', {})
            if (attempt['status'] != 'settled' or decision.get('action') != Action.WAIT_AND_RESUME.value
                    or decision.get('reason') != 'eligible_pool_unavailable'
                    or account_id not in state['plan']['eligible_accounts']
                    or _json([account_id, auth_generation]) in state['auth_invalid']
                    or any(a.get('work_id') == attempt['work_id']
                        and (a['account_id'], a['auth_generation']) == (account_id, auth_generation)
                        and read_needs_recovery(a)
                        for a in state['attempts'].values())
                    or state['shared_cooldowns']):
                raise RecoveryBlocked('pool wait prerequisites unresolved')
            previous = attempt.get('disposition_resolution')
            if previous is not None and previous != payload:
                raise RecoveryConflict('wait resolution is immutable')
            attempt['disposition_resolution'] = payload
            return state, payload
        return self._mutate(token, 'resume_pool_disposition', payload, change)

    def record_busy_scan(self, token):
        def change(state):
            self._required(state)['busy_scans'] += 1
            return state, {'busy_scans': state['busy_scans']}
        return self._mutate(token, 'busy_scan', {}, change)

    def record_local_retry(self, token, *, incident_id, account_id):
        payload = dict(incident_id=_text(incident_id), account_id=_text(account_id))
        def change(state):
            self._required(state)
            if account_id not in state['plan']['eligible_accounts']:
                raise RecoveryConflict('retry account outside frozen pool')
            key = _json([incident_id, account_id])
            count = state['incidents'].get(key, 0)
            if count >= state['plan']['short_retry_limit']:
                raise RecoveryBlocked('local retry budget exhausted for this incident/account')
            state['incidents'][key] = count + 1
            state['local_retries'] += 1
            return state, {'local_retries': count + 1}
        return self._mutate(token, 'local_retry', payload, change)

    def progress(self, token, *, progress_id, incident_id, evidence_ref):
        payload = dict(progress_id=_text(progress_id), incident_id=_text(incident_id),
                       evidence_ref=_text(evidence_ref))
        def change(state):
            self._required(state)
            previous = state['progress_ids'].get(progress_id)
            if previous is not None and previous != payload:
                raise RecoveryConflict('durable progress identity cannot change')
            if previous is None:
                state['progress_ids'][progress_id] = payload
                state['incidents'] = {key: value for key, value in state['incidents'].items()
                                      if json.loads(key)[0] != incident_id}
            return state, {'progress_id': progress_id}
        return self._mutate(token, 'progress', payload, change)

    def auth_failure(self, token, *, account_id, auth_generation, cooldown_until_ms):
        payload = dict(account_id=_text(account_id), auth_generation=_text(auth_generation),
                       cooldown_until_ms=_number(cooldown_until_ms))
        def change(state):
            self._required(state)
            if account_id not in state['plan']['eligible_accounts']:
                raise RecoveryConflict('auth failure account outside frozen pool')
            state['auth_failures'] += 1
            state['auth_invalid'][_json([account_id, auth_generation])] = payload
            key = 'account:' + account_id
            state['cooldowns'][key] = max(cooldown_until_ms, state['cooldowns'].get(key, 0))
            return state, {'isolated_generation': auth_generation}
        return self._mutate(token, 'auth_failure', payload, change)

    def cooldown(self, token, *, account_id=None, until_ms):
        key = 'account:' + _text(account_id) if account_id is not None else 'pool'
        payload = dict(key=key, until_ms=_number(until_ms))
        def change(state):
            self._required(state)['cooldowns'][key] = max(until_ms, state['cooldowns'].get(key, 0))
            return state, payload
        return self._mutate(token, 'cooldown', payload, change)

    def shared_fault(self, token, *, account_id, exit_id, phase, signature: FailureKind, code, until_ms):
        if signature not in {FailureKind.NETWORK, FailureKind.SEARCH_TIMEOUT,
                              FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT} or not isinstance(signature, FailureKind):
            raise ValueError('typed transport or confirmed shared failure required')
        payload = dict(account_id=_text(account_id), exit_id=_text(exit_id), phase=_text(phase),
                       signature=signature.value, code=_text(code), until_ms=_number(until_ms))
        key = _json([exit_id, phase, signature.value, code])
        def change(state):
            self._required(state)
            accounts = state['shared_faults'].setdefault(key, [])
            if account_id not in state['plan']['eligible_accounts']:
                raise RecoveryConflict('fault account outside frozen pool')
            if account_id not in accounts:
                accounts.append(account_id)
            if len(accounts) >= 2 or signature in {FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT}:
                state['shared_cooldowns'][key] = max(until_ms, state['shared_cooldowns'].get(key, 0))
            return state, {'shared_key': key, 'shared': key in state['shared_cooldowns']}
        return self._mutate(token, 'shared_fault', payload, change)

    def clear_shared(self, token, *, shared_key, probe_receipt, recovered):
        if recovered is not True:
            raise RecoveryBlocked('trusted successful recovery probe required')
        payload = dict(shared_key=_text(shared_key), probe_receipt=_text(probe_receipt), recovered=True)
        def change(state):
            self._required(state)
            if shared_key not in state['shared_cooldowns']:
                raise RecoveryBlocked('no matching shared condition to reconcile')
            state['shared_cooldowns'].pop(shared_key, None)
            state['shared_faults'].pop(shared_key, None)
            state.setdefault('shared_recoveries', {})[shared_key] = dict(payload,
                attempt_sequences=[a['sequence'] for a in state['attempts'].values()
                    if a.get('shared_fault_key') == shared_key and a.get('status') == 'settled'])
            if not state['shared_cooldowns']:
                # WAIT is immutable historical policy. A separate receipt must
                # discharge it, otherwise replay would remain stuck forever.
                for attempt in state['attempts'].values():
                    decision = attempt.get('disposition', {})
                    if (decision.get('action') == Action.WAIT_AND_RESUME.value
                            and decision.get('reason') == 'shared_resource_cooldown'
                            and 'disposition_resolution' not in attempt
                            and not is_transport_read_failure(
                                attempt.get('read_result', {}).get('receipt', {}).get('kind'),
                                attempt.get('read_result', {}).get('receipt', {}).get('scope'),
                                attempt.get('read_result', {}).get('receipt', {}).get('producer_phase'),
                                attempt.get('read_result', {}).get('receipt', {}).get('code'))):
                        attempt['disposition_resolution'] = dict(reason='shared_condition_recovered',
                            evidence_ref=probe_receipt, shared_key=shared_key)
            return state, {'shared_key': shared_key, 'cleared': True}
        return self._mutate(token, 'clear_shared', payload, change)

    def wait(self, token, *, event, now_ms, reason):
        if event not in {'begin', 'checkpoint', 'end'}:
            raise ValueError('unknown wait event')
        payload = dict(event=event, now_ms=_number(now_ms), reason=_text(reason))
        def change(state):
            self._required(state)
            if now_ms < state['wait_high_water_ms']:
                state['wait_clock_regressed'] = True
            now = max(now_ms, state['wait_high_water_ms'])
            state['wait_high_water_ms'] = now
            active = state['active_wait']
            if active is not None:
                elapsed = now - active['last_ms']
                credit = active.pop('busy_credit_ms', 0)
                state['wait_used_ms'] = min(state['plan']['wait_limit_ms'],
                    state['wait_used_ms'] + max(0, elapsed - credit))
                if credit > elapsed:
                    active['busy_credit_ms'] = credit - elapsed
                active['last_ms'] = now
            if event == 'begin' and active is None and state['wait_used_ms'] < state['plan']['wait_limit_ms']:
                state['active_wait'] = dict(reason=reason, last_ms=now, started_by_claim=self.claim_token)
            elif event == 'end':
                state['active_wait'] = None
            elif event == 'checkpoint' and active is None:
                raise RecoveryConflict('no active mid-collection wait')
            remaining = state['plan']['wait_limit_ms'] - state['wait_used_ms']
            return state, dict(waited_ms=state['wait_used_ms'], remaining_ms=remaining,
                               deferred=remaining == 0 or state['wait_clock_regressed'],
                               clock_regressed=state['wait_clock_regressed'],
                               active=state['active_wait'] is not None)
        return self._mutate(token, 'wait', payload, change)
    def reconcile_wait_clock(self, token, *, elapsed_ms, now_ms, evidence_ref):
        """Record a trusted elapsed-time reconciliation, never refill a budget.

        now_ms is the caller's restored monotonic-to-persistent time mapping;
        elapsed_ms accounts for the interval not already charged. A wall-clock
        sample alone cannot clear the latch, even after the clock catches up.
        """
        payload = dict(elapsed_ms=_number(elapsed_ms), now_ms=_number(now_ms),
                       evidence_ref=_text(evidence_ref))
        def change(state):
            self._required(state)
            if not state['wait_clock_regressed'] or now_ms < state['wait_high_water_ms']:
                raise RecoveryConflict('trusted nonregressing time reconciliation required')
            state['wait_used_ms'] = min(state['plan']['wait_limit_ms'], state['wait_used_ms'] + elapsed_ms)
            state['wait_high_water_ms'] = now_ms
            state['wait_clock_regressed'] = False
            if state['active_wait'] is not None:
                state['active_wait']['last_ms'] = now_ms
            return state, dict(waited_ms=state['wait_used_ms'],
                               deferred=state['wait_used_ms'] == state['plan']['wait_limit_ms'])
        return self._mutate(token, 'reconcile_wait_clock', payload, change)
