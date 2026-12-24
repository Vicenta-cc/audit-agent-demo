"""Per-task execution identity and inherited stop-proof fences."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .resources import digest, file_lease, inherited_fds

_current = ContextVar("admission_execution", default=None)


def collection_recovery_protocol(payload):
    """Return the server-marked recovery protocol for a valid collection contract.

    This is a pure eligibility check; identity, account and lease fences remain
    the responsibility of each caller. URL validation never resolves shares.
    """
    protocol = payload.get("collection_recovery_protocol")
    if type(protocol) is not int or protocol not in {1, 2} or payload.get("platform") != "dy":
        return None
    if payload.get("crawl_mode") == "search":
        return protocol if (protocol == 2) == bool(payload.get("geographic_plan")) else None
    if payload.get("crawl_mode") == "creator":
        if (protocol != 1 or payload.get("geographic_plan") is not None
                or any(payload.get(key) for key in ("keyword", "post_url", "lexicon_keywords",
                                                    "lexicon_category", "library_ids"))
                or payload.get("keyword_source", "keyword") != "keyword"
                or any(type(payload.get(key)) is not int or payload[key] < minimum
                       for key, minimum in (("max_notes", 1), ("max_total_notes", 1), ("analyze_limit", 0)))):
            return None
        from urllib.parse import urlsplit
        from backend.audit_agent.creator_url import validate_creator_url
        target = payload.get("creator_url") or payload.get("creator_id")
        if not isinstance(target, str):
            return None
        try:
            if validate_creator_url("dy", target) != target:
                return None
            creator_id = urlsplit(target).path.rstrip("/").rsplit("/", 1)[-1]
            if payload.get("creator_id") not in (None, "", target, creator_id):
                return None
            return 1
        except ValueError:
            return None
    if (payload.get("crawl_mode") != "detail" or protocol != 1
            or payload.get("geographic_plan") is not None
            or any(type(payload.get(key)) is not int or payload[key] != 1
                   for key in ("max_notes", "max_total_notes", "analyze_limit"))
            or any(payload.get(key) for key in ("keyword", "creator_url", "creator_id",
                       "lexicon_keywords", "lexicon_category", "library_ids"))
            or payload.get("keyword_source", "keyword") != "keyword"):
        return None
    from backend.audit_agent.creator_url import validate_post_url
    target = payload.get("post_url")
    if not isinstance(target, str):
        return None
    try:
        return 1 if validate_post_url("dy", target) == target else None
    except ValueError:
        return None


def crawler_fds():
    return inherited_fds()


@contextmanager
def execution_lock(db_path, task_id=None):
    root = Path(db_path).resolve()
    path = (
        root.parent / (root.stem + ".task-locks") / (digest(task_id) + ".lock")
        if task_id is not None
        else root.with_suffix(".execution.lock")
    )
    with file_lease(path) as acquired:
        yield acquired


@contextmanager
def execution_context(store, task_id, token):
    marker = _current.set((store, task_id, token))
    try:
        yield
    finally:
        _current.reset(marker)


def current_execution():
    return _current.get()


def assert_execution(job_id, execution=None):
    from .store import AdmissionError

    execution = execution or current_execution()
    if execution is None:
        raise AdmissionError("采集任务必须通过统一准入。", code="EXECUTION_FENCED")
    store, task_id, token = execution
    row = store.for_task(task_id)
    if (
        not row
        or row["job_id"] != job_id
        or row["execution_token"] != token
        or row["state"] != "RESERVED"
        or row["decision"] == "CANCELLED"
    ):
        raise AdmissionError("任务已结束或执行权失效。", code="EXECUTION_FENCED")
    with store.connect() as db:
        store.validate_user(db, row["owner_id"], row.get("resource_account_id") or "")


def assert_collection_task(job_id, execution=None):
    """Check task/user authority separately from a replaceable collection account.

    Only the on-demand collector uses this boundary. Its caller must additionally
    validate the actual account under its lease and at each Route request. Legacy
    assert_execution retains its original primary-account check.
    """
    from contextlib import closing
    from .store import AdmissionError
    execution = execution or current_execution()
    if execution is None:
        raise AdmissionError('采集任务必须通过统一准入。', code='EXECUTION_FENCED')
    store, task_id, token = execution
    with closing(store.connect(timeout=.2)) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT * FROM task_admissions WHERE task_id=?', (task_id,)).fetchone()
        if (row is None or row['job_id'] != job_id or not token or row['execution_token'] != token
                or row['state'] != 'RESERVED' or row['decision'] != 'OPEN'):
            raise AdmissionError('任务已结束或执行权失效。', code='EXECUTION_FENCED')
        store.validate_user(db, row['owner_id'])
        return dict(row)


def launch_crawler(command, **kwargs):
    """Persist uncertainty BEFORE spawn; only synchronous no-child failure retracts it."""
    import subprocess

    from backend.audit_agent.crawler_read_operation import current_read_operation
    from backend.audit_agent.account_operation_guard import current_protected_account_binding
    from .store import AdmissionError
    read_operation = current_read_operation()
    execution = current_execution()
    first = False
    if read_operation:
        import fcntl
        import os
        from .resources import _held, account_lock_path
        binding = current_protected_account_binding()
        if execution is None or binding is None:
            raise AdmissionError("受保护的采集操作缺失。", code="EXECUTION_FENCED")
        store, task_id, token = execution
        from backend.investigation_creation.execution_health import current_health
        health = current_health()
        if (health is None or Path(health.store.db_path).resolve() != store.db_path
                or health.run_id != task_id or health.claim_token != token):
            raise AdmissionError("任务执行租约不匹配。", code="EXECUTION_FENCED")
        health.checkpoint()
        database, intent = binding
        identity = read_operation.identity
        if (identity.account_id != intent["account_id"]
                or identity.operation_token != intent["operation_token"]
                or database != store.account_db):
            raise AdmissionError("采集操作身份不匹配。", code="EXECUTION_FENCED")
        row = assert_collection_task(intent["job_id"], execution)
        if row["owner_id"] != intent["owner_id"]:
            raise AdmissionError("采集操作归属不匹配。", code="EXECUTION_FENCED")
        path = account_lock_path("dy", identity.account_id).resolve()
        handle = next((h for key, h in _held.get() if key == path and not h.closed), None)
        try:
            if handle is None:
                raise ValueError("account FD missing")
            actual, wanted = os.fstat(handle.fileno()), path.stat()
            if (actual.st_dev, actual.st_ino) != (wanted.st_dev, wanted.st_ino):
                raise ValueError("account FD mismatch")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError) as exc:
            raise AdmissionError("采集账号锁失效。", code="EXECUTION_FENCED") from exc
        from .store import CollectionLaunchUncommitted
        try:
            first = store.collection_launch(task_id, token, account_id=identity.account_id,
                                            operation_identity=intent, account_db=database)
        except CollectionLaunchUncommitted as error:
            from backend.audit_agent.crawler_route import get_current_route_context
            route = get_current_route_context()
            if route is not None and error.operation_identity == intent:
                read_operation.register_uncommitted_launch(error, route=route, health=health)
            raise
        health.check()
    elif execution:
        store, task_id, token = execution
        first = store.collection_launch(task_id, token)
    try:
        if read_operation is not None:
            read_operation._popen_entered = True
        return subprocess.Popen(command, **kwargs)
    except OSError:
        if execution:
            store.system_fault(
                task_id, token, "crawler_spawn_failed", launch_rejected=first
            )
        raise
