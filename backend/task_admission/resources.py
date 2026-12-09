"""Host-local execution and account leases backed by inherited file locks.

A lease expires only when all owners (including crawler children) close their
file descriptors. Database timestamps describe state; they never unlock a live
process. Use one configured runtime on a local filesystem, not across hosts.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import time
import threading
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.audit_agent.config import settings

# Strong ownership must survive exception traceback cleanup and cyclic GC.
_failed_drains = {}
_failed_drains_lock = threading.Lock()
stopped_recovery_only = ContextVar("stopped_recovery_only", default=False)
_cleanup_wakeup = threading.Event()
_cleanup_thread = None
_CLEANUP_MIN_DELAY = 0.1
_CLEANUP_MAX_DELAY = 2.0
_CLEANUP_ROUND_SECONDS = 0.25


def _reset_cleanup_after_fork():
    # A child must never run its parent's callbacks or inherit a locked mutex.
    # Existing bundle descriptors still protect resources until the child exits.
    global _failed_drains, _failed_drains_lock, _cleanup_wakeup, _cleanup_thread
    _failed_drains = {}
    _failed_drains_lock = threading.Lock()
    _cleanup_wakeup = threading.Event()
    _cleanup_thread = None


os.register_at_fork(after_in_child=_reset_cleanup_after_fork)


def _retain_failed_drain(bundle):
    global _cleanup_thread
    if bundle._owner_pid != os.getpid():
        return
    with _failed_drains_lock:
        _failed_drains[id(bundle)] = bundle
        if _cleanup_thread is None or not _cleanup_thread.is_alive():
            _cleanup_thread = threading.Thread(
                target=_retry_owner_drains, name="account-drain-maintenance", daemon=True)
            _cleanup_thread.start()
    _cleanup_wakeup.set()


def _forget_failed_drain(bundle):
    with _failed_drains_lock:
        _failed_drains.pop(id(bundle), None)


def _retry_owner_drains():
    # Retry callbacks are explicitly bounded polls. Ordinary callbacks can wait
    # for browsers, so they are never run by this shared maintenance thread.
    while True:
        _cleanup_wakeup.wait(_CLEANUP_MIN_DELAY)
        _cleanup_wakeup.clear()
        with _failed_drains_lock:
            identifiers = tuple(_failed_drains)
        deadline = time.monotonic() + _CLEANUP_ROUND_SECONDS
        for identifier in identifiers:
            if time.monotonic() >= deadline:
                break
            with _failed_drains_lock:
                bundle = _failed_drains.pop(identifier, None)
                if bundle is not None:
                    # Rotate every inspected item, including not-yet-due ones.
                    # A round ending at its deadline resumes with untouched
                    # accounts instead of repeatedly servicing the same prefix.
                    _failed_drains[identifier] = bundle
            if bundle is None:
                continue
            try:
                if time.monotonic() >= bundle._retry_at:
                    bundle.poll_close()
            except BaseException:
                # The owner retains the original descriptors and durable route
                # evidence; an unknown cleanup result never releases them.
                pass
            finally:
                # Do not keep a just-completed bundle alive during the wait.
                del bundle


def _check_fresh_account(platform, account_id, *, recover_stopped=False, account_store=None, auth_recovery=False):
    if platform != 'dy':
        return True
    from backend.audit_agent.crawler_route import assert_fresh_account_stopped, CollectionRouteError
    from backend.audit_agent.account_operation_store import AccountOperationPending
    try:
        assert_fresh_account_stopped(account_id, recover_stopped=recover_stopped)
        if not auth_recovery:
            from backend.audit_agent.account_operation_guard import guard_account_operation
            guard_account_operation(account_id, account_store=account_store)
        return True
    except AccountOperationPending:
        return False
    except CollectionRouteError as error:
        if error.code != 'PROXY_BUSY':
            raise
        return False


_assigned = ContextVar("assigned_crawler_account", default="")
_held = ContextVar("task_resource_handles", default=())


class ResourceBusy(RuntimeError):
    pass


def lock_root():
    return Path(settings.task_resource_lock_dir).expanduser().resolve()


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def inherited_fds():
    return tuple(handle.fileno() for _, handle in _held.get() if not handle.closed)


@contextmanager
def file_lease(path, *, reentrant=False):
    path = Path(path).resolve()
    if reentrant and any(key == path for key, _ in _held.get()):
        yield True
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        marker = _held.set((*_held.get(), (path, handle)))
        try:
            yield True
        finally:
            _held.reset(marker)
            # Never LOCK_UN: a surviving child must retain this same lease.


def account_lock_path(platform, account_id):
    # Same profile root -> same resource identity, even for another checkout.
    root = Path(settings.crawler_browser_profile_root).expanduser().resolve()
    # Non-Douyin adapters still share browser_data/CDP: conservatively serialize
    # by platform until their profile implementation is also account-bound.
    key = f"{platform}:{account_id}" if platform == "dy" else "legacy:shared-browser"
    return root / ".resource-locks" / (digest(key) + ".lock")


@contextmanager
def account_lease(platform, account_id, *, account_store=None):
    path = account_lock_path(platform, account_id).resolve()
    reentered = any(key == path and not handle.closed for key, handle in _held.get())
    with file_lease(path, reentrant=True) as acquired:
        if acquired and reentered and platform == 'dy':
            from backend.audit_agent.account_operation_guard import guard_account_operation
            from backend.audit_agent.account_operation_store import AccountOperationPending
            try:
                guard_account_operation(account_id, account_store=account_store)
            except AccountOperationPending:
                yield False
                return
        yield acquired and (reentered or _check_fresh_account(platform, account_id, account_store=account_store))


@contextmanager
def capacity_lease(kind, limit):
    for slot in range(max(1, int(limit))):
        with file_lease(lock_root() / f"{kind}-{slot}.lock") as acquired:
            if acquired:
                yield True
                return
    yield False


@contextmanager
def analysis_capacity(stop_checker=None):
    while True:
        if stop_checker and stop_checker():
            raise ResourceBusy("任务已停止，取消等待分析容量。")
        with capacity_lease("analysis", settings.task_analysis_capacity) as acquired:
            if acquired:
                yield
                return
        time.sleep(0.1)


@contextmanager
def assigned_account(account_id):
    token = _assigned.set(account_id)
    try:
        yield
    finally:
        _assigned.reset(token)


def selected_account():
    return _assigned.get()


def _retry_failed_account_drains(account_id):
    """Poll local owner state once; never run a long callback in API recovery."""
    with _failed_drains_lock:
        identifiers = tuple(identifier for identifier, bundle in _failed_drains.items()
                            if bundle.account_id == account_id)
    for identifier in identifiers:
        with _failed_drains_lock:
            bundle = _failed_drains.get(identifier)
        if bundle is None:
            continue
        try:
            if not bundle.poll_close():
                return False
        except Exception:
            return False
    return True


def acquire_account_handle(platform, account_id, *, recover_stopped=False, account_store=None, auth_recovery=False):
    """Non-contextual handle for login processes consumed by another thread."""
    if recover_stopped and platform == 'dy' and not _retry_failed_account_drains(account_id):
        return None
    path = account_lock_path(platform, account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    try:
        if not _check_fresh_account(platform, account_id, recover_stopped=recover_stopped, account_store=account_store, auth_recovery=auth_recovery):
            handle.close()
            return None
    except BaseException:
        handle.close()
        raise
    return handle


@contextmanager
def report_capacity(job_id):
    if settings.app_auth_mode != "required":
        yield
        return
    from .execution import assert_execution

    def check():
        assert_execution(job_id)
        return False

    with analysis_capacity(check):
        yield


def proxy_lock_path(proxy_id):
    return lock_root() / 'proxy' / (digest(proxy_id) + '.lock')


def _open_lock(path, mode=fcntl.LOCK_EX):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


@contextmanager
def proxy_edit_lease(proxy_id):
    # Reentrancy applies only to a proven exclusive descriptor in this thread.
    # Shared execution descriptors are never recorded in _held.
    with file_lease(proxy_lock_path(proxy_id), reentrant=True) as acquired:
        yield acquired


@contextmanager
def proxy_mutation_guard(operation, proxy_id, account_id=None, *, account_store=None):
    from backend.audit_agent.crawler_route import CollectionRouteError
    with ExitStack() as stack:
        if account_id and not stack.enter_context(account_lease('dy', account_id, account_store=account_store)):
            raise CollectionRouteError('PROXY_BUSY')
        proxy_ids = {proxy_id} if proxy_id else set()
        if account_id:
            from backend.audit_agent.crawler_route import get_proxy_store
            account = (account_store or get_proxy_store().accounts).get(account_id)
            if account and account.get("proxy_id"):
                proxy_ids.add(account["proxy_id"])
        for resource_id in sorted(proxy_ids):
            if not stack.enter_context(proxy_edit_lease(resource_id)):
                raise CollectionRouteError("PROXY_BUSY")
        yield


class ExecutionLeaseBundle:
    """Explicit thread-safe resource ownership; children retain inherited locks.

    Closing the owner forbids new borrowers. Existing borrowers keep owned FDs
    alive. An outer account descriptor is duplicated, never unlocked or closed.
    """
    def __init__(self, execution_id, owner_id, account_id, snapshot=None, *, interactive_login=False):
        import threading
        self.execution_id, self.owner_id, self.account_id = execution_id, owner_id, account_id
        self.snapshot = snapshot
        self.interactive_login = interactive_login
        self._lock = threading.RLock()
        self._handles = []
        self._borrowers = 0
        self._closing = False
        self._closers = []
        self._drain_lock = threading.Lock()
        self._owner_pid = os.getpid()
        self._retry_at = 0.0
        self._retry_delay = _CLEANUP_MIN_DELAY
        self.capacity_wait_reason = ''
        self.route_issue_pending = False

    @property
    def pass_fds(self):
        with self._lock:
            return tuple(h.fileno() for h in self._handles if not h.closed)

    def acquire(self, *, account_handle=None, max_active_accounts=1):
        import os
        with self._lock:
            self.capacity_wait_reason = ''
            if self._handles or self._closing:
                raise ResourceBusy('PROXY_BUSY')
            if account_handle is None:
                path = account_lock_path('dy', self.account_id).resolve()
                account_handle = next((h for key, h in _held.get() if key == path and not h.closed), None)
            handle = os.fdopen(os.dup(account_handle.fileno()), 'a+b') if account_handle is not None else acquire_account_handle('dy', self.account_id, account_store=getattr(self, 'account_store', None))
            if handle is None:
                return False
            self._handles.append(handle)
            if self.snapshot is None:
                return True
            shared = _open_lock(proxy_lock_path(self.snapshot.proxy_id), fcntl.LOCK_SH)
            if shared is not None:
                self._handles.append(shared)
                slot_kind = "login" if self.interactive_login else "active"
                limit = 1 if self.interactive_login else max(1, int(max_active_accounts))
                for slot in range(limit):
                    active = _open_lock(lock_root() / 'proxy' / (digest(self.snapshot.proxy_id) + f'-{slot_kind}-{slot}.lock'))
                    if active is not None:
                        self._handles.append(active)
                        return True
            # No closers are registered before acquisition succeeds.
            for held in reversed(self._handles):
                held.close()
            self._handles.clear()
            if shared is not None:
                self.capacity_wait_reason = 'route_capacity'
            return False

    def acquire_exit_capacity(self, observed_exit):
        """Actual exit capacity uses inherited FDs, never timestamp expiry.

        Call after observation and before business snapshot issuance. Independent
        proxy resources and direct service routes use the same physical-exit key.
        """
        import ipaddress
        try:
            key=str(ipaddress.ip_address(observed_exit))
        except (TypeError,ValueError):
            raise ResourceBusy('PROXY_CONFIG_INVALID') from None
        with self._lock:
            if self._closing or not self._handles:
                raise ResourceBusy('PROXY_BUSY')
            if getattr(self,'_exit_capacity_key',None)==key:
                return True
            if getattr(self,'_exit_capacity_key',None) is not None:
                raise ResourceBusy('PROXY_EXIT_CHANGED')
            slot_kind = 'login' if self.interactive_login else 'active'
            limit = 1 if self.interactive_login else settings.crawler_shared_exit_active_limit
            for slot in range(limit):
                handle=_open_lock(lock_root()/'exit'/(digest(key)+f'-{slot_kind}-{slot}.lock'))
                if handle is not None:
                    self._handles.append(handle)
                    self._exit_capacity_key=key
                    return True
            return False

    def require_issued(self):
        if self.route_issue_pending:
            raise ResourceBusy('PROXY_BUSY')

    @contextmanager
    def borrow(self, *, execution_id=None, owner_id=None, account_id=None):
        self.require_issued()
        with self._lock:
            if self.interactive_login or self._closing or not self._handles or any(value is not None and value != actual for value, actual in ((execution_id, self.execution_id), (owner_id, self.owner_id), (account_id, self.account_id))):
                raise ResourceBusy('PROXY_BUSY')
            self._borrowers += 1
        token = BorrowedRouteContext(self)
        try:
            from backend.audit_agent.account_operation_guard import register_account_operation_borrower
            register_account_operation_borrower(token)
            yield token
        finally:
            token._active = False
            self._return_borrower()

    def _return_borrower(self):
        with self._lock:
            self._borrowers -= 1
            drain = self._closing and not self._borrowers
        if drain:
            self._close_handles()

    def add_closer(self, callback, *, retry=None):
        """Register LIFO cleanup and, optionally, a bounded owner retry poll.

        retry returns True only after completion, False while pending. Raising
        also retains ownership. A retry poll must not wait for an async Future.
        """
        with self._lock:
            if self._closing:
                raise ResourceBusy("PROXY_BUSY")
            self._closers.append((callback, retry))

    def _owns_account_handle(self):
        if self._owner_pid != os.getpid() or not self._handles:
            return False
        try:
            owned = os.fstat(self._handles[0].fileno())
            expected = account_lock_path('dy', self.account_id).stat()
            return (owned.st_dev, owned.st_ino) == (expected.st_dev, expected.st_ino)
        except (OSError, ValueError):
            return False

    def _close_handles(self, *, retry=False):
        # One real drain owns the callback cursor. Neither concurrent close nor
        # a timed-out async callback can cause the maintenance lane to replay it.
        if self._owner_pid != os.getpid():
            raise ResourceBusy('PROXY_BUSY')
        if not self._drain_lock.acquire(blocking=False):
            if retry:
                return False
            raise ResourceBusy('PROXY_BUSY')
        try:
            while True:
                if not self._lock.acquire(blocking=not retry):
                    return False
                try:
                    if self._borrowers:
                        return False
                    if not self._handles:
                        _forget_failed_drain(self)
                        return True
                    if retry and (not self._closing or not self._owns_account_handle()):
                        return False
                    closer = self._closers[-1] if self._closers else None
                    if closer is None:
                        for handle in reversed(self._handles):
                            handle.close()
                        self._handles.clear()
                        _forget_failed_drain(self)
                        return True
                finally:
                    self._lock.release()
                callback, poll = closer
                if retry and poll is None:
                    return False
                # Receipt and helper completion may need the bundle mutex.
                # No callback, SQL transaction, join or Future wait holds it.
                marker = stopped_recovery_only.set(True) if retry else None
                try:
                    completed = poll() is True if retry else callback() is not False
                finally:
                    if marker is not None:
                        stopped_recovery_only.reset(marker)
                if not completed:
                    _retain_failed_drain(self)
                    return False
                with self._lock:
                    self._closers.pop()
                self._retry_delay = _CLEANUP_MIN_DELAY
                if retry:
                    # One callback per turn keeps other failed accounts moving.
                    # Final FD close needs a subsequent turn as well.
                    return False
        except BaseException:
            _retain_failed_drain(self)
            raise
        finally:
            self._drain_lock.release()

    def poll_close(self):
        """Bounded original-owner retry; no new close thread is created."""
        try:
            return self._close_handles(retry=True)
        finally:
            self._retry_at = time.monotonic() + self._retry_delay
            self._retry_delay = min(_CLEANUP_MAX_DELAY, self._retry_delay * 2)

    def close(self):
        # A raw fork may inherit this mutex while a parent maintenance thread
        # owns it. Refuse cross-process close before touching any bundle lock.
        if self._owner_pid != os.getpid():
            raise ResourceBusy('PROXY_BUSY')
        with self._lock:
            self._closing = True
            drain = not self._borrowers
        if drain:
            return self._close_handles()
        return False


class BorrowedRouteContext:
    """Transferable live borrow; nested use can finish after owner closes."""
    def __init__(self, bundle):
        object.__setattr__(self, '_bundle', bundle)
        object.__setattr__(self, '_active', True)

    def __getattr__(self, name):
        return getattr(self._bundle, name)

    def __setattr__(self, name, value):
        if name in {'_bundle', '_active'}:
            object.__setattr__(self, name, value)
        else:
            setattr(self._bundle, name, value)

    @contextmanager
    def borrow(self, *, execution_id=None, owner_id=None, account_id=None):
        bundle = self._bundle
        with bundle._lock:
            if not self._active or any(value is not None and value != actual for value, actual in ((execution_id, bundle.execution_id), (owner_id, bundle.owner_id), (account_id, bundle.account_id))):
                raise ResourceBusy('PROXY_BUSY')
            bundle._borrowers += 1
        token = BorrowedRouteContext(bundle)
        try:
            from backend.audit_agent.account_operation_guard import register_account_operation_borrower
            register_account_operation_borrower(token)
            yield token
        finally:
            token._active = False
            bundle._return_borrower()

    def add_closer(self, callback, *, retry=None):
        with self._bundle._lock:
            if not self._active:
                raise ResourceBusy('PROXY_BUSY')
            self._bundle._closers.append((callback, retry))
