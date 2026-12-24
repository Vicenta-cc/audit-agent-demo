"""Process-local lease health, captured explicitly by background consumers.

This is a stop signal, never a replacement for task, account or Route authority.
"""
from contextlib import contextmanager, ExitStack, nullcontext
from contextvars import ContextVar
import sqlite3
import sys
import threading
import time

_current = ContextVar("investigation_execution_health", default=None)


def current_health():
    return _current.get()


@contextmanager
def health_context(health):
    marker = _current.set(health)
    try:
        yield health
    finally:
        _current.reset(marker)


def check_current():
    health = current_health()
    if health is not None:
        health.checkpoint()


class RunFenceBusy(sqlite3.OperationalError):
    """A native BUSY before acquiring the Run writer, not a COMMIT failure.

    Cleanup evidence is filled only by the owning connections. Consumers must
    also establish target connection closure before considering any retry.
    """
    def __init__(self, error, health):
        super().__init__('Run claim writer busy before acquisition')
        self.sqlite_errorcode = error.sqlite_errorcode
        self.execution_health = health
        self.run_connection_closed = False
        self.target_rollback_connection = None


def run_sql_transaction(connect, write, *, lock=None, retry_check=None,
                        reason='local_database', retry_allowed=True):
    """Run one explicitly owned, SQL-only transaction, with proven BUSY retry.

    ``write(connection)`` may only use this connection and local computation.
    It must not commit, roll back, run executescript, publish files, call another
    store/provider, or return a live cursor. Connection factories own cleanup of
    setup failures. Callers keep post-commit reads and external effects outside.

    The optional mutex is owned for one attempt, never during retry waits.
    Callers may withhold retry when their own control contract is incomplete. An
    enclosing Run writer disables retries; its cross-store operation cannot be
    replayed here. A missing health also retains single-attempt behavior.
    """
    health = current_health()
    controller = (getattr(health, 'collection_wait_controller', None)
                  if getattr(health, 'collection_wait_enabled', True) else None)
    if controller is not None and controller.health is not health:
        raise ValueError('transaction wait controller has a different owner')
    # Collection retains its existing cumulative budget and live lease checks.
    # Reporting has no controller: freeze the already confirmed local window.
    deadline = health.deadline if health is not None and controller is None else None
    nested = getattr(_commit_local, 'health', None) is not None
    last_error = None
    with ExitStack() as waits:
        while True:
            if last_error is not None:
                health.check()
                if retry_check is not None and not retry_check():
                    return False
                if controller is not None:
                    controller.pause(.01, reason)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise last_error
                    time.sleep(min(.01, remaining))
                if deadline is not None and time.monotonic() >= deadline:
                    raise last_error
                try:
                    health.checkpoint_once(timeout=0)
                except sqlite3.OperationalError as error:
                    code = getattr(error, 'sqlite_errorcode', None)
                    if (type(code) is int and (code & 255) == sqlite3.SQLITE_BUSY
                            and getattr(error, 'execution_claim_read_closed', False)):
                        continue
                    raise
                if controller is not None:
                    controller.check()
                if deadline is not None and time.monotonic() >= deadline:
                    raise last_error
                if retry_check is not None and not retry_check():
                    return False
            retry_error = None
            with lock if lock is not None else nullcontext():
                connection = connect()
                stage = 'begin'
                failure = None
                owned_busy = False
                try:
                    original_timeout = None
                    if nested or health is not None and retry_allowed:
                        # Do not spend SQLite's timeout holding the store mutex.
                        # Contention is retried only after closing this attempt.
                        # Nested Run writers never enter that retry path.
                        original_timeout = connection.execute('PRAGMA busy_timeout').fetchone()[0]
                        connection.execute('PRAGMA busy_timeout = 0')
                    connection.execute('BEGIN IMMEDIATE')
                    stage = 'body'
                    result = write(connection)
                    if isinstance(result, sqlite3.Cursor):
                        raise TypeError('transaction callback must consume its cursor')
                    stage = 'validate'
                    if last_error is not None:
                        if controller is not None:
                            controller.check()
                        if deadline is not None and time.monotonic() >= deadline:
                            raise last_error
                    stage = 'commit'
                    if original_timeout is not None and not nested:
                        # Keep the connection's original COMMIT policy. A raw
                        # admission connection may wait briefly for readers;
                        # FencedConnection still enforces its own zero timeout
                        # while holding the Run writer. Neither is replayed.
                        connection.execute(f'PRAGMA busy_timeout = {int(original_timeout)}')
                    connection.commit()
                except BaseException as error:
                    code = getattr(error, 'sqlite_errorcode', None)
                    owned_busy = (isinstance(error, sqlite3.OperationalError)
                        and not isinstance(error, RunFenceBusy)
                        and type(code) is int and (code & 255) == sqlite3.SQLITE_BUSY
                        and (stage == 'begin' or stage == 'body' and connection.in_transaction))
                    fenced_busy = (isinstance(error, RunFenceBusy)
                        and error.execution_health is health
                        and error.run_connection_closed
                        and error.target_rollback_connection is connection)
                    connection.rollback()
                    owned_busy = owned_busy and not connection.in_transaction
                    failure = error
                    if (retry_allowed and not nested and health is not None
                            and callable(getattr(health, 'checkpoint_once', None))
                            and not connection.in_transaction and (owned_busy or fenced_busy)):
                        retry_error = error
                finally:
                    # A close failure replaces the candidate error, so no
                    # cleanup proof can escape and no next attempt can begin.
                    connection.close()
                if failure is not None:
                    if owned_busy:
                        # Written only after rollback and close both succeeded.
                        # COMMIT errors never receive this startup evidence.
                        failure.sql_transaction_uncommitted = True
                    if retry_error is None:
                        raise failure
            if retry_error is None:
                return result
            if last_error is None and controller is not None:
                waits.enter_context(controller.scope(reason))
            last_error = retry_error


@contextmanager
def commit_guard(health=None):
    """Fence a final local commit with a bounded claim-lock acquisition.

    Target writers are acquired first. Each claim-lock attempt is nonblocking;
    only proven pre-BEGIN BUSY can retry within the existing .2-second technical
    read budget and confirmed deadline. No business method or COMMIT is replayed.
    """
    from .errors import LeaseLostError
    health = health if health is not None else current_health()
    if health is None:
        yield
        return
    health.check()
    held = getattr(_commit_local, 'health', None)
    if held is health:
        yield
        return
    if held is not None:
        raise LeaseLostError('Cannot nest commits from different execution claims')
    connection = sqlite3.connect(health.store.db_path, timeout=0)
    unacquired_busy = None
    try:
        end = min(time.monotonic() + .2, health.deadline)
        last_busy = None
        while True:
            health.check()
            if last_busy is not None and time.monotonic() >= end:
                unacquired_busy = RunFenceBusy(last_busy, health)
                raise unacquired_busy from last_busy
            try:
                connection.execute('BEGIN IMMEDIATE')
                break
            except sqlite3.OperationalError as error:
                code = getattr(error, 'sqlite_errorcode', None)
                if (type(code) is not int or (code & 0xff) != sqlite3.SQLITE_BUSY
                        or connection.in_transaction):
                    raise
                if time.monotonic() >= end:
                    unacquired_busy = RunFenceBusy(error, health)
                    raise unacquired_busy from error
                last_busy = error
                # No Run lock was acquired. Retain the original target write
                # transaction, and retry only acquiring this independent lock.
                time.sleep(min(.01, max(0, end - time.monotonic())))
        owned = connection.execute(
            "SELECT 1 FROM investigation_runs WHERE id=? AND claim_token=? "
            "AND status IN ('RUNNING','REPORT_GENERATING')",
            (health.run_id, health.claim_token)).fetchone()
        if not health.claim_token or owned is None:
            raise LeaseLostError('Execution claim was replaced before commit')
        health.check()
        _commit_local.health = health
        try:
            yield
        finally:
            _commit_local.health = None
    finally:
        try:
            connection.rollback()
            rolled_back = not connection.in_transaction
        finally:
            connection.close()
        if unacquired_busy is not None and rolled_back:
            unacquired_busy.run_connection_closed = True


_commit_local = threading.local()


@contextmanager
def owned_run_writer(store, run_id, claim_token, status):
    """Acquire the actual Run writer before nesting short local projections.

    This helper opens BEGIN IMMEDIATE itself; callers cannot label an arbitrary
    read transaction as a writer. The exact owned Run and database are verified
    before a target commit can reuse this already-held claim lock.
    """
    from contextlib import closing
    from pathlib import Path
    from .errors import LeaseLostError, InvalidStateTransitionError
    health = current_health()
    if getattr(_commit_local, 'health', None) is not None:
        raise LeaseLostError('Run writer cannot nest inside another claim guard')
    if health is not None:
        health.check()
        if (Path(store.db_path).resolve() != Path(health.store.db_path).resolve()
                or health.run_id != run_id or health.claim_token != claim_token):
            raise LeaseLostError('Run writer health identity differs')
    with closing(store._connect()) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            actual = next((row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main'), '')
            if not actual or Path(actual).resolve() != Path(store.db_path).resolve():
                raise LeaseLostError('Run writer opened a different database')
            try:
                store._owned_run(db, run_id, claim_token, status)
            except InvalidStateTransitionError as error:
                raise LeaseLostError("Run writer no longer owns the Run") from error
            if health is not None:
                health.check()
                _commit_local.health = health
            try:
                yield db
                if health is not None:
                    health.check()
            finally:
                _commit_local.health = None


class FencedConnection(sqlite3.Connection):
    """Keep claim replacement outside the actual SQLite commit interval."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.execution_health = current_health()

    @contextmanager
    def _commit_fence(self):
        if not self.in_transaction or self.execution_health is None:
            yield
            return
        commit_entered = False
        try:
            with commit_guard(self.execution_health):
                # A rollback-journal reader can block COMMIT. Never spend the
                # target connection's busy timeout while holding the Run lock.
                timeout = self.execute('PRAGMA busy_timeout').fetchone()[0]
                self.execute('PRAGMA busy_timeout = 0')
                try:
                    commit_entered = True
                    yield
                finally:
                    self.execute(f'PRAGMA busy_timeout = {int(timeout)}')
        except BaseException as error:
            self.rollback()
            if (not commit_entered and isinstance(error, RunFenceBusy)
                    and error.execution_health is self.execution_health
                    and error.run_connection_closed and not self.in_transaction):
                error.target_rollback_connection = self
            raise

    def commit(self):
        with self._commit_fence():
            return super().commit()

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            return super().__exit__(exc_type, exc_value, traceback)
        with self._commit_fence():
            return super().__exit__(exc_type, exc_value, traceback)


def publish_json(path, payload, *, health=None):
    """Prepare privately, then publish one local file under the current claim.

    This is not a file/SQLite distributed transaction. A crash after a valid
    rename can leave an orphan; callers must not replay a whole side-effecting
    method merely because the later database commit fails.
    """
    import json
    from pathlib import Path
    import tempfile
    path = Path(path)
    output = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                         dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(json.dumps(payload, ensure_ascii=False, indent=2))
        with commit_guard(health):
            temporary.replace(path)
    finally:
        primary_error = sys.exc_info()[1]
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            if primary_error is None:
                raise
