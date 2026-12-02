"""One authorized account at a time, for the opt-in recovery protocol.

Initial admission remains in Scheduler. This collector waits only after a full
mid-collection scan and uses the selected Run waiting protocol.
It never marks task failure or creates a Run/admission/resume command.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
import hashlib
import json
import math
import time
from uuid import uuid4

from backend.task_admission.execution import assert_collection_task
from backend.task_admission.resources import account_lease
from backend.task_admission.store import AdmissionError
from .account_operation_guard import protected_account_operation
from .account_operation_store import AccountOperationStore
from .crawler_route import authorize_route_owner, resolve_account_route


class AccountWaitDeferred(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ClaimedAccount:
    account: dict
    auth_state: dict
    operation: object


def account_auth_generation(account):
    """Opaque recovery-budget identity for the credential/Profile pair."""
    return json.dumps([account['auth_state_revision'], account['profile_generation']],
                      separators=(',', ':'), ensure_ascii=False)


class OnDemandAccountPool:
    """Account membership is not ownership or permission to start a request.

    A caller closes its actual Route inside claim(), confirms the typed result
    on operation, then leaves the context. Unknown results retain the original
    intent. The FD can be handed to login recovery after cancellation and drain.
    Run attempt preparation and platform requests remain the
    executor's responsibility, with their original payload/receipt identities.
    """
    def __init__(self, *, accounts, cipher, recovery, execution, health, job_id, ledger_write,
                 preferred_id='', poll_seconds=1.0, clock_ms=None, sleep=time.sleep,
                 wait_event=None, wait_active=None, wait_pause=None, retry_check=None):
        if not math.isfinite(poll_seconds) or not 0 < poll_seconds <= 1:
            raise ValueError('account polling must be positive and at most one second')
        if (execution[1:] != (recovery.run_id, recovery.claim_token)
                or health.run_id != recovery.run_id or health.claim_token != recovery.claim_token
                or health.store.db_path.resolve() != recovery.db_path.resolve()
                or execution[0].db_path.resolve() != recovery.db_path.resolve()):
            raise ValueError('pool, Run ledger and execution must have one identity')
        self.accounts, self.cipher, self.recovery = accounts, cipher, recovery
        self.execution, self.health, self.job_id = execution, health, job_id
        self.preferred_id, self.poll_seconds = preferred_id, poll_seconds
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.sleep = sleep
        if not callable(ledger_write):
            raise ValueError('explicit recovery ledger writer required')
        self.ledger_write = ledger_write
        self.wait_event = wait_event
        self.wait_active = wait_active or (lambda state: state['active_wait'] is not None)
        self.wait_pause = wait_pause or (lambda seconds: self.sleep(seconds))
        self.retry_check = retry_check or (lambda callback: callback())

    def _check(self):
        def check():
            self.health.checkpoint()
            return assert_collection_task(self.job_id, self.execution)
        return self.retry_check(check)

    def _authorized(self, account_id, owner):
        admission = self.execution[0]
        try:
            def validate():
                with closing(admission.connect(timeout=.2)) as db:
                    admission.validate_user(db, owner, account_id)
            self.retry_check(validate)
        except AdmissionError as error:
            if error.code == 'CRAWLER_ACCOUNT_FORBIDDEN':
                return False
            raise
        return True

    def _wait_event(self, event, reason):
        # Each observed time sample is a distinct immutable accounting event.
        # An uncertain write propagates its original token/hash for reconciliation;
        # it is never silently retried with a new sample or token.
        result = (self.wait_event(event, reason) if self.wait_event is not None else
                  self.ledger_write(self.recovery.wait, uuid4().hex, event=event, now_ms=self.clock_ms(), reason=reason))
        if result['deferred']:
            raise AccountWaitDeferred('wait_clock_unverified' if result.get('clock_regressed')
                                      else 'wait_budget_exhausted')
        return result

    def _state(self, owner):
        state = self.recovery.snapshot()
        if state is None:
            raise ValueError('freeze recovery budget before requesting an account')
        if self.check_refresh_stops(state):
            raise AccountWaitDeferred('fixed_exit_not_valid')
        if state['wait_clock_regressed']:
            raise AccountWaitDeferred('wait_clock_unverified')
        if any(a['status'] != 'settled' for a in state['attempts'].values()):
            raise AccountWaitDeferred('reconcile_original_attempt')
        if AccountOperationStore(self.accounts).pending_for_job(self.job_id, owner):
            raise AccountWaitDeferred('reconcile_original_account_operation')
        if state['shared_cooldowns']:
            raise AccountWaitDeferred('shared_recovery_probe_required')
        if state['launches'] >= state['launch_limit']:
            raise AccountWaitDeferred('launch_budget_exhausted')
        return state

    def _refresh_progress(self, phase, evidence):
        from .collection_recovery_store import RecoveryCommitUnknown
        identity = 'account-refresh:' + evidence['claim']
        progress_id = identity + ':' + phase
        try:
            self.ledger_write(self.recovery.progress, progress_id, progress_id=progress_id,
                incident_id=identity, evidence_ref=json.dumps(evidence, sort_keys=True, separators=(',', ':')))
        except RecoveryCommitUnknown as error:
            if self.recovery.receipt(error.operation_token, error.payload_hash) is None:
                raise

    def check_refresh_stops(self, state):
        """Exact Run refresh proof: hard-stop, terminal, or still unknown."""
        for key, record in state.get('progress_ids', {}).items():
            if not key.startswith('account-refresh:') or not key.endswith(':start'):
                continue
            evidence = json.loads(record['evidence_ref'])
            if evidence['run_id'] != self.recovery.run_id or evidence['job_id'] != self.job_id:
                continue
            prefix = key[:-5]
            if state['progress_ids'].get(prefix + 'stop') is not None:
                return True
            if state['progress_ids'].get(prefix + 'finish') is not None:
                continue
            with self.accounts._connect() as db:
                refresh = db.execute('SELECT claim,state FROM crawler_exit_refreshes WHERE account_id=?',
                                     (evidence['account_id'],)).fetchone()
                matched = db.execute("""SELECT 1 FROM crawler_accounts a
                    JOIN proxy_resources p ON p.id=a.proxy_id
                    WHERE a.id=? AND a.proxy_id=? AND a.binding_revision=? AND p.config_revision=?
                    AND p.status='exit_changed' AND p.stop_reason='PROXY_EXIT_CHANGED'""",
                    (evidence['account_id'], evidence['proxy_id'],
                     evidence['binding_revision'], evidence['config_revision'])).fetchone() if evidence['proxy_id'] else None
            if refresh and refresh['claim'] == evidence['claim']:
                if matched:
                    return True
                # Cleanup also writes uncertain after proving child stop only.
                # Known False needs this Run's finish receipt above; an exact
                # success row alone can prove a completed refresh.
                if refresh['state'] == 'success':
                    continue
                if getattr(self, '_active_refresh_claim', None) == evidence['claim']:
                    continue
            # A replaced claim/config cannot erase an unfinished original echo.
            raise AccountWaitDeferred('reconcile_original_account_operation')
        return False

    def refresh_stale_routes(self, *, exclude_ids=(), exclude_generations=(), required_id=None):
        """One bounded frozen-pool scan; echo only, never a collection lease.

        Also used before resolving a pool-unavailable disposition. Unknown
        refreshes keep their original durable claim and cannot be replayed.
        """
        from .account_rotation import AccountRotationManager
        from .crawler_route import CollectionRouteError
        row = self._check()
        state = self._state(row['owner_id'])
        for account in self.accounts.stale_route_candidates('dy'):
            account_id = account['id']
            generation = account_auth_generation(account)
            if (account_id not in state['plan']['eligible_accounts']
                    or account_id in exclude_ids
                    or required_id is not None and account_id != required_id
                    or (account_id, generation) in exclude_generations
                    or json.dumps([account_id, generation], separators=(',', ':'),
                                  ensure_ascii=False) in state['auth_invalid']
                    or max(state['cooldowns'].get('pool', 0),
                           state['cooldowns'].get('account:' + account_id, 0)) > self.clock_ms()
                    or not self._authorized(account_id, row['owner_id'])):
                continue
            with account_lease('dy', account_id, account_store=self.accounts) as acquired:
                if not acquired:
                    continue
                current = self._check()
                if not self._authorized(account_id, current['owner_id']):
                    continue
                def checkpoint():
                    current = self._check()
                    self._state(current['owner_id'])
                    if not self._authorized(account_id, current['owner_id']):
                        raise AdmissionError(code='CRAWLER_ACCOUNT_FORBIDDEN')
                    self._wait_event('checkpoint', 'account_pool')
                # Refresh is account availability work. Use the existing
                # resumable wait; ending it never authorizes a READ.
                self._wait_event('begin', 'account_pool')
                refresh_evidence = None
                def on_claim(ident, claim):
                    nonlocal refresh_evidence
                    current = self.accounts.get(ident)
                    with self.accounts._connect() as db:
                        proxy = db.execute('SELECT config_revision,observed_exit_ip,shared_exit_generation FROM proxy_resources WHERE id=?',
                                           (current['proxy_id'],)).fetchone() if current.get('proxy_id') else None
                    self._active_refresh_claim = claim
                    refresh_evidence = dict(run_id=self.recovery.run_id, job_id=self.job_id,
                        account_id=ident, claim=claim, proxy_id=current.get('proxy_id'),
                        binding_revision=current['binding_revision'], route_mode=current['route_mode'],
                        exit_generation=proxy['shared_exit_generation'] if proxy else current.get('shared_exit_generation'),
                        config_revision=proxy['config_revision'] if proxy else None,
                        old_exit=proxy['observed_exit_ip'] if proxy else current.get('shared_exit_key'))
                    self._refresh_progress('start', refresh_evidence)
                def on_finish(ident, claim, success):
                    self._refresh_progress('finish', dict(refresh_evidence, success=success))
                try:
                    AccountRotationManager(self.accounts, self.cipher).refresh_authorized(
                        'dy', row['owner_id'], {account_id}, checkpoint=checkpoint, on_claim=on_claim, on_finish=on_finish)
                except CollectionRouteError as error:
                    # No proof of successful refresh: original claim remains
                    # quarantined; it is not a reason to switch exits or probe again.
                    if error.code == 'PROXY_EXIT_CHANGED' and refresh_evidence is not None:
                        self._refresh_progress('stop', refresh_evidence)
                        raise
                    checkpoint()
                    if error.code not in {'PROXY_BUSY', 'PROXY_UNAVAILABLE'}:
                        raise
                finally:
                    self._active_refresh_claim = None

    def refresh_pending(self, account_id):
        with self.accounts._connect() as db:
            return db.execute(
                "SELECT 1 FROM crawler_exit_refreshes WHERE account_id=? AND state='claimed'",
                (account_id,)).fetchone() is not None

    @contextmanager
    def claim(self, token, *, exclude_ids=(), exclude_generations=(), required_id=None, preferred_id=None):
        """Scan eligible candidates once before waiting; never prelease backups.

        required_id is for an operation still bound to an identity, not an
        immutable whole-task binding. A new search session omits required_id.
        """
        if not isinstance(token, str) or not token:
            raise ValueError('stable account-operation token required')
        excluded = frozenset(exclude_ids)
        failed_generations = frozenset(exclude_generations)
        while True:
            row = self._check()
            state = self._state(row['owner_id'])
            if self.wait_active(state):
                self._wait_event('checkpoint', 'account_pool')
                state = self.recovery.snapshot()
            self.refresh_stale_routes(exclude_ids=excluded,
                exclude_generations=failed_generations, required_id=required_id)
            candidates = [a for a in self.accounts.available_accounts('dy')
                if a['id'] in state['plan']['eligible_accounts'] and a['id'] not in excluded
                and (required_id is None or a['id'] == required_id)]
            preferred = self.preferred_id if preferred_id is None else preferred_id
            candidates.sort(key=lambda a: (a['id'] != preferred, *self.accounts.fair_key(a)))
            for candidate in candidates:
                row = self._check()
                account_id = candidate['id']
                if not self._authorized(account_id, row['owner_id']):
                    continue
                with account_lease('dy', account_id, account_store=self.accounts) as acquired:
                    if not acquired:
                        continue
                    row = self._check()
                    if not self._authorized(account_id, row['owner_id']):
                        continue
                    if self.refresh_pending(account_id):
                        continue
                    available = {a['id']: a for a in self.accounts.available_accounts('dy')}
                    if account_id not in available:
                        continue
                    account = available[account_id]
                    now = self.clock_ms()
                    if (state['cooldowns'].get('pool', 0) > now
                            or state['cooldowns'].get('account:' + account_id, 0) > now):
                        continue
                    generation = account_auth_generation(account)
                    if (account_id, generation) in failed_generations:
                        continue
                    if json.dumps([account_id, generation], separators=(',', ':'),
                                  ensure_ascii=False) in state['auth_invalid']:
                        continue
                    # The actual Route still obtains fresh request/exit authority
                    # inside the executor; no old Route object is carried here.
                    snapshot = resolve_account_route(account_id, account_store=self.accounts)
                    if snapshot:
                        authorize_route_owner(account_id, None if snapshot.route_mode in
                            {'direct_degraded', 'legacy_direct'} else snapshot.proxy_id,
                            row['owner_id'], account_store=self.accounts)
                    auth = self.cipher.decrypt(self.accounts.get_auth_state_ciphertext(account_id))
                    if not isinstance(auth, dict):
                        raise ValueError('account credentials could not be decoded')
                    if self.wait_active(self.recovery.snapshot()):
                        self._wait_event('end', 'account_pool')
                    self._check()
                    if not self._authorized(account_id, row['owner_id']):
                        continue
                    # One caller operation can skip a candidate revoked during
                    # final checks. Each candidate gets a distinct stable intent;
                    # replaying any already-used intent never reruns its body.
                    intent_token = hashlib.sha256(json.dumps([
                        self.recovery.run_id, self.job_id, token, account_id],
                        separators=(',', ':')).encode()).hexdigest()
                    cancelled = partial(self.execution[0].released_after_user_cancel,
                        row['id'], row['task_id'], self.job_id, row['owner_id'])
                    with protected_account_operation(self.accounts, account_id, token=intent_token,
                            job_id=self.job_id, owner_id=row['owner_id'], cancelled_check=cancelled) as operation:
                        try:
                            self._check()
                            permitted = self._authorized(account_id, row['owner_id'])
                        except BaseException:
                            # This boundary has not yielded or spawned anything.
                            operation.confirm_non_auth_failure()
                            raise
                        if not permitted:
                            operation.confirm_non_auth_failure()
                            continue
                        yield ClaimedAccount(account, auth, operation)
                        return
            self.ledger_write(self.recovery.record_busy_scan, uuid4().hex)
            waiting = self._wait_event('begin', 'account_pool')
            self._check()
            self.wait_pause(min(self.poll_seconds, waiting['remaining_ms'] / 1000))
