"""Process-local lease health, captured explicitly by background consumers.

This is a stop signal, never a replacement for task, account or Route authority.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import sqlite3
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
    try:
        end = min(time.monotonic() + .2, health.deadline)
        last_busy = None
        while True:
            health.check()
            if last_busy is not None and time.monotonic() >= end:
                raise last_busy
            try:
                connection.execute('BEGIN IMMEDIATE')
                break
            except sqlite3.OperationalError as error:
                code = getattr(error, 'sqlite_errorcode', None)
                if (type(code) is not int or (code & 0xff) != sqlite3.SQLITE_BUSY
                        or connection.in_transaction or time.monotonic() >= end):
                    raise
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
        finally:
            connection.close()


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
        try:
            with commit_guard(self.execution_health):
                # A rollback-journal reader can block COMMIT. Never spend the
                # target connection's busy timeout while holding the Run lock.
                timeout = self.execute('PRAGMA busy_timeout').fetchone()[0]
                self.execute('PRAGMA busy_timeout = 0')
                try:
                    yield
                finally:
                    self.execute(f'PRAGMA busy_timeout = {int(timeout)}')
        except BaseException:
            self.rollback()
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
        temporary.unlink(missing_ok=True)
