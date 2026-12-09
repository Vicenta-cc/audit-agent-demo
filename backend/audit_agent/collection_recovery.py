"""Shared recovery decisions; no leases, sleeps, I/O or exception text parsing.

Producers supply typed facts. A decision is not authority to use an account:
acquisition must recheck the Run, grant, fixed exit and resource ownership.
Ordinary and geographic executors retain their own progress protocols.
"""
from dataclasses import dataclass
from enum import StrEnum


class FailureKind(StrEnum):
    BUSY = 'busy'
    AUTH_INVALID = 'auth_invalid'
    BROWSER_START = 'browser_start'
    STARTUP_REJECTED = 'startup_rejected'
    SEARCH_TIMEOUT = 'search_timeout'
    NETWORK = 'network'
    EMPTY = 'empty'
    EMPTY_OUTPUT = 'empty_output'
    SQLITE_BUSY = 'sqlite_busy'
    UNKNOWN_RESULT = 'unknown_result'
    CLOSE_PENDING = 'close_pending'
    SHARED_EXIT = 'shared_exit'
    RATE_LIMIT = 'rate_limit'
    REQUEST_BUDGET = 'request_budget'
    VERIFICATION = 'verification'
    ACCOUNT_REVOKED = 'account_revoked'
    EXECUTION_LOST = 'execution_lost'
    CANCELLED = 'cancelled'
    EXIT_CHANGED = 'exit_changed'
    UNKNOWN = 'unknown'


class FaultScope(StrEnum):
    ACCOUNT = 'account'
    BROWSER = 'browser'
    SHARED = 'shared'
    UNKNOWN = 'unknown'


class Outcome(StrEnum):
    NOT_STARTED = 'not_started'
    ROLLED_BACK = 'rolled_back'
    COMMITTED = 'committed'
    UNKNOWN = 'unknown'


class Effect(StrEnum):
    READ = 'read'
    MUTATION = 'mutation'


class Action(StrEnum):
    CONTINUE = 'continue'
    RETRY_CURRENT = 'retry_current'
    SWITCH_ACCOUNT = 'switch_account'
    WAIT_AND_RESUME = 'wait_and_resume'
    STOP_OR_DEFER = 'stop_or_defer'


@dataclass(frozen=True)
class BudgetPlan:
    """Frozen once per Run. Existing request-kind caps remain authoritative."""
    work_units: int
    eligible_accounts: tuple[str, ...]
    short_retry_limit: int
    wait_limit_ms: int = 3_600_000
    protocol_version: int = 1

    def __post_init__(self):
        for name in ('work_units', 'short_retry_limit', 'wait_limit_ms', 'protocol_version'):
            if type(getattr(self, name)) is not int:
                raise ValueError(f'{name} must be an integer')
        if self.work_units < 1 or self.short_retry_limit < 0 or self.wait_limit_ms != 3_600_000:
            raise ValueError('invalid frozen recovery budget')
        if self.protocol_version != 1:
            raise ValueError('unsupported recovery protocol')
        if (not isinstance(self.eligible_accounts, tuple) or not self.eligible_accounts
                or any(not isinstance(a, str) or not a for a in self.eligible_accounts)
                or len(set(self.eligible_accounts)) != len(self.eligible_accounts)):
            raise ValueError('a nonempty distinct frozen account pool is required')

    @property
    def launch_limit(self):
        return self.work_units * len(self.eligible_accounts) * (self.short_retry_limit + 1)


@dataclass(frozen=True)
class FailureEvidence:
    kind: FailureKind
    scope: FaultScope = FaultScope.UNKNOWN
    outcome: Outcome = Outcome.UNKNOWN
    effect: Effect = Effect.READ
    source: str = ''
    code: str = ''
    phase: str = ''
    account_id: str = ''
    operation_token: str = ''
    receipt_ref: str = ''
    shared_key: str = ''

    def __post_init__(self):
        for name, cls in (('kind', FailureKind), ('scope', FaultScope),
                          ('outcome', Outcome), ('effect', Effect)):
            if not isinstance(getattr(self, name), cls):
                raise ValueError(f'{name} requires a typed value')


@dataclass(frozen=True)
class RecoveryContext:
    """Current checked facts plus durable counters, never stale launch permits."""
    plan: BudgetPlan
    launches: int = 0
    local_retries: int = 0
    waited_ms: int = 0
    execution_valid: bool = False
    account_authorized: bool = False
    exit_valid: bool = False
    old_operation_ended: bool = False
    result_reconciled: bool = False
    auth_settled: bool = False
    safety_checks_clear: bool = False
    request_headroom: bool = False
    other_eligible_available: bool = False
    account_bound: bool = True
    account_switch_allowed: bool = False
    shared_cooldown_active: bool = False
    local_retry_limit: int | None = None
    shared_recovery_confirmed: bool = False
    diagnostic_timeout_allowed: bool = False
    diagnostic_accounts_used: int = 0

    def __post_init__(self):
        if not isinstance(self.plan, BudgetPlan):
            raise ValueError('frozen budget plan required')
        for name in ('launches', 'local_retries', 'waited_ms', 'diagnostic_accounts_used'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError(f'{name} must be a nonnegative integer')
        if self.local_retry_limit is not None and (type(self.local_retry_limit) is not int
                or not 0 <= self.local_retry_limit <= self.plan.short_retry_limit):
            raise ValueError('local retry limit must fit frozen plan')
        for name in ('execution_valid', 'account_authorized', 'exit_valid',
                     'old_operation_ended', 'result_reconciled', 'auth_settled',
                     'safety_checks_clear', 'request_headroom', 'other_eligible_available',
                     'account_bound', 'account_switch_allowed', 'shared_cooldown_active',
                     'diagnostic_timeout_allowed', 'shared_recovery_confirmed'):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f'{name} requires a checked boolean fact')


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    prerequisite: str = ''


def is_search_read_timeout(kind, scope, phase, code):
    """Narrow failure classification, never a grant to replay an operation."""
    return (kind == FailureKind.SEARCH_TIMEOUT and phase == 'search' and code == 'READ_TIMEOUT'
            and scope in {FaultScope.UNKNOWN, FaultScope.ACCOUNT, FaultScope.BROWSER})



def is_transport_read_failure(kind, scope, phase, code):
    """Known transport failure; shared recovery proof is still mandatory."""
    return (kind == FailureKind.NETWORK and scope == FaultScope.SHARED
            and phase in {'search', 'detail', 'creator', 'homepage', 'browser_start', 'login_readiness'}
            and code in {'PROXY_TRANSPORT_FAILED', 'PROXY_CONNECTION_REFUSED'})


def transport_recovered(state, attempt):
    key = attempt.get('shared_fault_key')
    proof = state.get('shared_recoveries', {}).get(key, {})
    return bool(key and key not in state.get('shared_cooldowns', {})
                and attempt.get('sequence') in proof.get('attempt_sequences', [])
                and proof.get('recovered') is True and proof.get('probe_receipt'))

def decide_recovery(failure: FailureEvidence, context: RecoveryContext) -> Decision:
    """Evaluate one incident, with identical rules for every business executor.

    Unknown reads still require an ended old operation and explicit reconciliation
    before abandoning/restarting. Unknown mutations always reconcile the original
    token. A short wait expiring does not make a Run permanently failed.
    """
    if not isinstance(failure, FailureEvidence) or not isinstance(context, RecoveryContext):
        raise TypeError('typed failure evidence and recovery context required')
    f, c = failure, context

    def wait(reason, prerequisite):
        if c.waited_ms >= c.plan.wait_limit_ms:
            return Decision(Action.STOP_OR_DEFER, 'wait_budget_exhausted', prerequisite)
        return Decision(Action.WAIT_AND_RESUME, reason, prerequisite)

    if not c.execution_valid or f.kind in {FailureKind.EXECUTION_LOST, FailureKind.CANCELLED}:
        return Decision(Action.STOP_OR_DEFER, 'execution_not_valid')
    if not c.exit_valid or f.kind == FailureKind.EXIT_CHANGED:
        return Decision(Action.STOP_OR_DEFER, 'fixed_exit_not_valid')
    if f.outcome == Outcome.UNKNOWN and (f.effect == Effect.MUTATION or not c.result_reconciled):
        return wait('outcome_unknown', 'reconcile_original_token')
    if f.outcome == Outcome.COMMITTED and f.effect == Effect.MUTATION:
        if f.receipt_ref:
            return Decision(Action.CONTINUE, 'reuse_committed_receipt')
        return wait('committed_receipt_missing', 'read_original_receipt')
    if f.kind == FailureKind.SQLITE_BUSY:
        return wait('database_busy', 'reconcile_or_confirm_rollback')
    if not c.old_operation_ended or f.kind == FailureKind.CLOSE_PENDING:
        return wait('old_operation_pending', 'finish_original_owner_cleanup')
    if f.kind == FailureKind.REQUEST_BUDGET:
        return Decision(Action.STOP_OR_DEFER, 'request_budget_exhausted')
    if (c.shared_cooldown_active or (f.scope == FaultScope.SHARED and not (
            c.shared_recovery_confirmed and is_transport_read_failure(f.kind, f.scope, f.phase, f.code)))
            or f.kind in {FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT}):
        return wait('shared_resource_cooldown', 'shared_recovery_probe')
    if f.kind == FailureKind.EMPTY:
        if not c.account_authorized:
            return wait('account_authorization_changed', 'recheck_authorized_pool')
        return Decision(Action.CONTINUE, 'normal_empty_result')
    if f.kind in {FailureKind.UNKNOWN, FailureKind.UNKNOWN_RESULT}:
        return wait('insufficient_failure_evidence', 'typed_failure_or_receipt')
    if not c.safety_checks_clear:
        return wait('safety_checks_pending', 'verify_platform_authorization_and_exit')
    if not c.auth_settled:
        return wait('authentication_settlement_pending', 'settle_original_account')
    if not c.request_headroom or c.launches >= c.plan.launch_limit:
        return Decision(Action.STOP_OR_DEFER, 'execution_budget_exhausted')

    def switch_or_wait(reason):
        if not c.account_switch_allowed:
            return wait('account_switch_policy_pending', 'confirm_new_operation_policy')
        if c.other_eligible_available:
            return Decision(Action.SWITCH_ACCOUNT, reason, 'fresh_authorized_exclusive_lease')
        return wait('eligible_pool_unavailable', 'rescan_authorized_pool')

    if f.kind == FailureKind.BUSY:
        if c.account_bound:
            return wait('bound_account_busy', 'resume_or_finish_bound_operation')
        return switch_or_wait('skip_busy_candidate')
    if f.kind == FailureKind.VERIFICATION:
        return switch_or_wait('platform_verification_account_isolated')
    if f.kind in {FailureKind.AUTH_INVALID, FailureKind.ACCOUNT_REVOKED}:
        return switch_or_wait(f.kind.value)
    if not c.account_authorized:
        return switch_or_wait('account_authorization_changed')
    retry_limit = c.plan.short_retry_limit if c.local_retry_limit is None else c.local_retry_limit
    if f.kind == FailureKind.STARTUP_REJECTED:
        if c.local_retries < retry_limit:
            return Decision(Action.RETRY_CURRENT, 'bounded_startup_rejection_retry', 'fresh_authority_check')
        return wait('startup_rejection_retry_exhausted', 'valid_startup_resources')
    if f.kind == FailureKind.EMPTY_OUTPUT:
        if c.local_retries < retry_limit:
            return Decision(Action.RETRY_CURRENT, 'bounded_empty_retry', 'fresh_authority_check')
        return switch_or_wait('empty_retry_exhausted')
    if (f.effect == Effect.READ and f.outcome != Outcome.UNKNOWN
            and is_search_read_timeout(f.kind, f.scope, f.phase, f.code)):
        if c.local_retries < retry_limit:
            return Decision(Action.RETRY_CURRENT, 'bounded_search_timeout_retry', 'fresh_authority_check')
        return switch_or_wait('search_timeout_retry_exhausted')
    if (f.kind == FailureKind.SEARCH_TIMEOUT and f.scope == FaultScope.UNKNOWN
            and f.code == 'PAGE_INITIALIZATION_TIMEOUT' and f.phase == 'homepage'
            and c.diagnostic_timeout_allowed):
        if c.local_retries < retry_limit:
            return Decision(Action.RETRY_CURRENT, 'unknown_scope_bounded_timeout_diagnosis',
                            'fresh_authority_check')
        if c.diagnostic_accounts_used < 2:
            return switch_or_wait('unknown_scope_alternate_account_diagnosis')
        return wait('unknown_scope_diagnostic_accounts_exhausted', 'shared_recovery_probe')
    if f.kind in {FailureKind.BROWSER_START, FailureKind.SEARCH_TIMEOUT, FailureKind.NETWORK}:
        if (f.scope not in {FaultScope.ACCOUNT, FaultScope.BROWSER}
                and not (c.shared_recovery_confirmed
                         and is_transport_read_failure(f.kind, f.scope, f.phase, f.code))):
            return wait('fault_scope_unconfirmed', 'classify_local_or_shared_failure')
        if c.local_retries < retry_limit:
            return Decision(Action.RETRY_CURRENT, 'bounded_local_recovery', 'fresh_authority_check')
        return switch_or_wait('local_recovery_exhausted')
    return wait('insufficient_failure_evidence', 'typed_failure_or_receipt')


def read_output_metadata(receipt, envelope):
    """Derive the same immutable output facts at recording and reconciliation."""
    if envelope.get('empty_policy') == 'retry_v1' and receipt['status'] == 'success':
        contents = (envelope.get('output') or {}).get('contents')
        if not isinstance(contents, list):
            raise ValueError('typed output contents required')
        return {'empty_output': not contents}
    return {}


def read_is_empty(attempt):
    return attempt.get('read_result', {}).get('empty_output') is True


def read_is_success(attempt):
    return (attempt.get('read_result', {}).get('receipt', {}).get('status') == 'success'
            and not read_is_empty(attempt))


def read_needs_recovery(attempt):
    return (attempt.get('read_result', {}).get('receipt', {}).get('status') == 'failed'
            or read_is_empty(attempt))


def effective_disposition(attempt):
    """Historical WAIT stays immutable; its receipt may supply the next action."""
    resolution = attempt.get('disposition_resolution')
    return resolution.get('decision', {}) if resolution else attempt.get('disposition', {})


def verification_notification(state, attempt_id):
    """Check the existing notification receipts; never infer clearance from time."""
    import hashlib
    import json
    attempt = state.get('attempts', {}).get(attempt_id, {})
    evidence = json.dumps({'attempt_id': attempt_id, 'account_id': attempt.get('account_id')},
                          sort_keys=True, separators=(',', ':'))
    keys = [hashlib.sha256(json.dumps(('verification-notify', attempt_id, phase),
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            for phase in ('begin', 'complete')]
    progress = state.get('progress_ids', {})
    return all(progress.get(key) == dict(progress_id=key,
               incident_id='verification-notify:' + attempt_id, evidence_ref=evidence) for key in keys)


def verification_isolation(state, attempt_id):
    """Durable proof of isolation at handoff, independent of later account login."""
    import hashlib
    import json
    attempt = state.get('attempts', {}).get(attempt_id, {})
    key = hashlib.sha256(json.dumps(('verification-isolation', attempt_id),
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    evidence = json.dumps(dict(attempt_id=attempt_id, account_id=attempt.get('account_id'),
        auth_generation=attempt.get('auth_generation')), sort_keys=True, separators=(',', ':'))
    expected = dict(progress_id=key, incident_id='verification-isolation:' + attempt_id,
                    evidence_ref=evidence)
    return (verification_notification(state, attempt_id)
            and state.get('progress_ids', {}).get(key) == expected)


def verification_recorded(state, attempt_id):
    """A settled failed verification READ with identity-matched notification."""
    attempt = state.get('attempts', {}).get(attempt_id, {})
    receipt = attempt.get('read_result', {}).get('receipt', {})
    identity = dict(operation_token=attempt.get('account_operation_token'),
                    account_id=attempt.get('account_id'), phase=attempt.get('phase'),
                    attempt_id=attempt_id, payload_hash=attempt.get('payload_hash'))
    return (attempt.get('status') == 'settled' and receipt.get('kind') == 'verification'
            and receipt.get('status') == 'failed' and receipt.get('identity') == identity
            and receipt.get('cleanup_complete') is True and receipt.get('effect') == 'read'
            and verification_isolation(state, attempt_id))
