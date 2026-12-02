"""Local operation identity for pending-result checks, never an authorization grant."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path

_operation = ContextVar('account_operation_identity', default=None)
_protected = ContextVar('protected_account_operation', default=None)


def account_database(account_store=None):
    if account_store is None:
        from .crawler_account_store import crawler_account_store
        account_store = crawler_account_store
    return Path(account_store.db_path).expanduser().resolve()


@contextmanager
def account_operation_identity(store, intent):
    value = dict(intent)
    value['_owned_bundles'] = []
    value['_borrowed_routes'] = []
    marker = _operation.set((account_database(store), value))
    try:
        yield
    finally:
        _operation.reset(marker)


def current_account_operation(account_id=None, *, account_store=None):
    value = _operation.get()
    if value is None:
        return None
    database, intent = value
    if account_id is not None and intent['account_id'] != account_id:
        return None
    if database != account_database(account_store):
        return None
    return dict(intent)


def current_protected_account_binding():
    """Identity only; callers still check the real FD, pending DB row and grants."""
    value = _protected.get()
    current = _operation.get()
    if value is None or current is None or value[0] != current[0]:
        return None
    if any(value[1].get(key) != current[1].get(key) for key in
           ('operation_token', 'begin_nonce', 'account_id', 'job_id', 'owner_id')):
        return None
    return value[0], dict(value[1])


def register_account_operation_bundle(bundle):
    value = _operation.get()
    if value is not None and value[1]['account_id'] == bundle.account_id:
        if value[0] != account_database(getattr(bundle, 'account_store', None)):
            raise ValueError('account operation database mismatch')
        if bundle not in value[1]['_owned_bundles']:
            value[1]['_owned_bundles'].append(bundle)


def register_account_operation_borrower(borrower):
    value = _operation.get()
    if value is not None and value[1]['account_id'] == borrower.account_id:
        value[1]['_borrowed_routes'].append(borrower)


def _account_stopped(account_id):
    from .crawler_route import assert_fresh_account_stopped, CollectionRouteError
    try:
        assert_fresh_account_stopped(account_id, timeout=.05)
    except CollectionRouteError:
        return False
    return True


def account_operation_drain_check():
    """Capture operation-local references for later bounded owner polling."""
    value = _operation.get()
    if value is None:
        raise ValueError('account operation identity required')
    intent = value[1]
    owned, borrowed = intent['_owned_bundles'], intent['_borrowed_routes']
    def drained():
        if not owned and not borrowed:
            return _account_stopped(intent['account_id'])
        return (all(not bundle.pass_fds for bundle in owned)
                and all(not borrower._active and not borrower._bundle.pass_fds
                        for borrower in borrowed))
    return drained


def guard_account_operation(account_id, *, account_store=None, allowed_token=None):
    from .account_operation_store import guard_account_operations
    if allowed_token is None:
        intent = current_account_operation(account_id, account_store=account_store)
        allowed_token = intent['operation_token'] if intent else None
    guard_account_operations(account_database(account_store), account_id,
                             allowed_token=allowed_token)


class AccountOperationHandle:
    """Explicit producer result for one immutable account/profile attempt."""
    def __init__(self, intent):
        self.intent = intent
        self.token = intent['operation_token']
        self.outcome = None
        self.message = ''

    def _confirm(self, outcome, message=''):
        if self.outcome is not None and (self.outcome, self.message) != (outcome, message):
            from .account_operation_store import AccountOperationConflict
            raise AccountOperationConflict()
        self.outcome, self.message = outcome, message

    def confirm_success(self):
        self._confirm('completed')

    def confirm_non_auth_failure(self):
        # Producer has reconciled the operation; an arbitrary exception is NOT
        # evidence for this result, including cancellation/unknown reads.
        self._confirm('non_auth_error')

    def confirm_auth_invalid(self, evidence, *, expected_auth_revision, profile_generation):
        from .collection_recovery import FailureEvidence, FailureKind, FaultScope, Outcome
        from .account_operation_store import AccountOperationConflict
        if (not isinstance(evidence, FailureEvidence)
                or evidence.kind != FailureKind.AUTH_INVALID
                or evidence.scope != FaultScope.ACCOUNT or evidence.outcome == Outcome.UNKNOWN
                or evidence.source != 'platform_adapter' or evidence.code != 'ACCOUNT_AUTH_INVALID'
                or evidence.account_id != self.intent['account_id']
                or evidence.operation_token != self.token
                or expected_auth_revision != self.intent['expected_auth_revision']
                or profile_generation != self.intent['profile_generation']):
            raise AccountOperationConflict()
        self._confirm('auth_failed', evidence.code)


@contextmanager
def protected_account_operation(accounts, account_id, *, token, job_id, owner_id,
                                stopped_check=None, cancelled_check=None):
    """Use inside an account FD lease. Never infer an outcome from exceptions.

    The owner retains a duplicate FD until drain. A confirmed cancellation can
    release a drained FD for login recovery while the durable intent stays pending.
    An unknown begin is read back before collection can start.
    """
    from backend.task_admission.resources import ExecutionLeaseBundle, _held, account_lock_path
    from .account_operation_store import AccountOperationPending, AccountOperationConflict
    path = account_lock_path('dy', account_id).resolve()
    fd = next((h for key, h in _held.get() if key == path and not h.closed), None)
    if fd is None:
        raise AccountOperationConflict()
    if accounts.get_account_operation(token) is not None:
        raise AccountOperationPending()  # Reconcile the old attempt; never rerun its body.
    bundle = ExecutionLeaseBundle(job_id, owner_id, account_id)
    bundle.account_store = accounts
    if not bundle.acquire(account_handle=fd):
        raise AccountOperationPending()
    from uuid import uuid4
    begin_nonce = uuid4().hex
    state = {'handle': None, 'begin_confirmed': False, 'check': stopped_check}

    def settle(*, maintenance=False):
        current = accounts.get_account_operation(token, timeout=.05)
        if current is None:
            return not state['begin_confirmed']
        if current['begin_nonce'] != begin_nonce:
            # This invocation never created that intent or ran its body. Drop
            # only our duplicate FD; do not settle another invocation's result.
            return not state['begin_confirmed']
        # Token reuse from another identity must never authorize maintenance.
        if (current['account_id'], current['job_id'], current['owner_id']) != (account_id, job_id, owner_id):
            return False
        handle = state['handle']
        if state['check'] is not None and state['check']() is not True:
            return False
        if handle is None:
            # Begin's reply was lost, but no body ran. Reconcile that fact only.
            outcome, message = 'non_auth_error', ''
        elif handle.outcome is None:
            # The original call must still report pending. Only its cleanup poll
            # can release the FD. Closed local handles do not prove that a
            # durable route or the profile browser has stopped.
            return (maintenance and current['state'] == 'pending' and state['check'] is not None
                    and cancelled_check is not None and cancelled_check() is True
                    and _account_stopped(account_id))
        else:
            outcome, message = handle.outcome, handle.message
        if current['state'] != 'pending':
            return current['state'] == outcome and current['error_code'] == ('AUTHENTICATION_FAILED' if outcome == 'auth_failed' else '')
        accounts.settle_account_operation(token, outcome=outcome, message=message, begin_nonce=begin_nonce, timeout=.05)
        return True

    bundle.add_closer(settle, retry=partial(settle, maintenance=True))
    try:
        intent = accounts.begin_account_operation(account_id, token, job_id=job_id, owner_id=owner_id, begin_nonce=begin_nonce)
        state['begin_confirmed'] = True
        handle = state['handle'] = AccountOperationHandle(intent)
        with account_operation_identity(accounts, intent):
            if stopped_check is None:
                state['check'] = account_operation_drain_check()
            protected_marker = _protected.set((account_database(accounts), dict(intent)))
            try:
                yield handle
            finally:
                _protected.reset(protected_marker)
    finally:
        try:
            if bundle.close() is not True:
                raise AccountOperationPending()
        except Exception as error:
            raise AccountOperationPending() from error


def guard_login_recovery(account_id, login_operation_id, *, account_store):
    """A human-login hint alone never bypasses pending collection isolation."""
    from .account_operation_store import AccountOperationStore, AccountOperationPending
    import json
    from contextlib import closing
    if account_store is None:
        guard_account_operation(account_id)
        return
    with closing(account_store._connect(timeout=.05)) as conn:
        pending = AccountOperationStore(account_store).pending(account_id, connection=conn)
        if not pending:
            return
        proof = conn.execute('SELECT * FROM crawler_account_auth_recoveries WHERE login_operation_id=?', (login_operation_id,)).fetchone()
        if proof is None:
            raise AccountOperationPending()
        login = conn.execute('SELECT * FROM crawler_login_operations WHERE id=?', (login_operation_id,)).fetchone()
        if (proof is None or login is None or proof['account_id'] != account_id
                or login['account_id'] != account_id or login['stage'] != 'created'
                or sorted(json.loads(proof['pending_tokens'])) != sorted(row['operation_token'] for row in pending)):
            raise AccountOperationPending()
