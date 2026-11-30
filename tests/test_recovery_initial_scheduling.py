"""Offline evidence for the existing initial-account scheduling contract.

The real worker poll, dispatch, admission checks and account flock run here.
Only account health/transport maintenance and the post-claim business body are
substituted. These tests do not exercise mid-collection recovery or a platform.
"""

from contextlib import contextmanager
from pathlib import Path
import selectors
import socket
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest


_LOCK_HOLDER_SCRIPT = """
import fcntl, pathlib, sys
handles = []
for name in sys.argv[1:]:
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    handles.append(handle)
print('locked', flush=True)
sys.stdin.read()
"""


class _Accounts:
    """Health snapshot substitute; authorization remains in the real DB."""

    def __init__(self, store):
        self.store = store
        self.db_path = store.db_path
        self.selections = []

    def list(self, *, platform):
        assert platform == "dy"
        with self.store._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,access_scope FROM crawler_accounts ORDER BY id")]

    def available_accounts(self, platform):
        return self.list(platform=platform)

    @staticmethod
    def fair_key(account):
        return (account["id"],)

    def record_fair_selection(self, selected_id, eligible_ids):
        self.selections.append((selected_id, tuple(eligible_ids)))


@pytest.fixture
def scheduling(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise AssertionError("External I/O is forbidden in scheduling tests")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket.socket, "connect_ex", offline)
    monkeypatch.setattr(socket, "create_connection", offline)
    original_popen = subprocess.Popen

    def isolated_process(command, *args, **kwargs):
        assert command[:4] == [sys.executable, "-I", "-c", _LOCK_HOLDER_SCRIPT]
        assert command[4:] and all(
            Path(path).resolve().is_relative_to(tmp_path.resolve())
            for path in command[4:]
        )
        return original_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", isolated_process)

    from backend.audit_agent.config import settings

    path = tmp_path / "control.sqlite3"
    for name, value in {
        "app_auth_db": path,
        "app_auth_mode": "required",
        "task_resource_lock_dir": tmp_path / "locks",
        "crawler_browser_profile_root": tmp_path / "profiles",
        "request_scheduler_db": tmp_path / "request-scheduler.sqlite3",
        "crawler_proxy_enabled": False,
        "crawler_safety_enabled": True,
        "crawler_proxy_trial_id": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    from backend.application_auth.store import AuthStore
    from backend.audit_agent.account_rotation import AccountRotationManager
    from backend.audit_agent import crawler_route
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.task_admission.resources import account_lock_path, selected_account

    # Scheduler may request account/exit maintenance before scanning. Those
    # transport operations are deliberately outside this offline test contract.
    for name in ("refresh_authorized", "recover_authorized", "prepare_exhausted_pool"):
        monkeypatch.setattr(AccountRotationManager, name, lambda *a, **k: None)
    monkeypatch.setattr(crawler_route, "resolve_account_route", offline)
    monkeypatch.setattr(crawler_route, "acquire_route_execution", offline)

    auth = AuthStore(path)
    owners = [auth.create_user(
        username=name, password="offline scheduling fixture password",
        activation_mode="created_at",
    )["id"] for name in ("schedule-alice", "schedule-bravo")]
    store = InvestigationCreationStore(path)
    with store._connect() as db:
        db.execute("CREATE TABLE crawler_accounts (id TEXT PRIMARY KEY, access_scope TEXT NOT NULL)")
        db.executemany("INSERT INTO crawler_accounts VALUES (?, 'public')", [(name,) for name in "ABC"])
    accounts = _Accounts(store)
    started = []
    stop = Event()
    execution = SimpleNamespace(crawler_account_store=accounts, get_job_state=lambda job_id: None)
    worker = InvestigationWorker(
        store, execution_adapter=execution,
        report_adapter=SimpleNamespace(find_published=lambda job_id: None),
        session_adapter=SimpleNamespace(), worker_id="offline-scheduler",
    )

    def execute(run):
        row = store.admission.for_task(run.id)
        started.append((run.id, selected_account(), row["id"], run.claim_token))
        assert row["execution_token"] == run.claim_token
        stop.set()
        return store.mark_audit_completed(run.id, run.claim_token)

    monkeypatch.setattr(worker, "_execute_claimed_run", execute)

    def enqueue(owner, key="one"):
        # Seed a confirmed, never-started Run: confirmation/content generation is
        # unrelated to initial dispatch and must not invoke production adapters.
        run_id, draft_id = "run:" + key, "draft:" + key
        now = store._now_text()
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO investigation_drafts
                (id,owner_principal,status,current_revision,title,objective,
                 configuration_json,created_by,updated_by,created_at,updated_at)
                VALUES (?,?,'QUEUED',1,'fixture','fixture','{}',?,?,?,?)""",
                (draft_id, owner, owner, owner, now, now))
            db.execute("""INSERT INTO investigation_draft_revisions
                (draft_id,revision,title,objective,configuration_json,created_by,created_at)
                VALUES (?,1,'fixture','fixture','{}',?,?)""", (draft_id, owner, now))
            db.execute("""INSERT INTO investigation_runs
                (id,owner_principal,draft_id,draft_revision,idempotency_key,status,
                 confirmed_configuration_json,confirmed_by,confirmed_at,created_at,updated_at)
                VALUES (?,?,?,1,?,'QUEUED','{}',?,?,?,?)""",
                (run_id, owner, draft_id, key, owner, now, now, now))
            row = store.admission.reserve(
                db, owner=owner, task_id=run_id, kind="investigation", key=key,
                payload={"request": {"platform": "dy", "run_crawler": True}},
            )
        return run_id, row["id"]

    @contextmanager
    def busy(*account_ids):
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _LOCK_HOLDER_SCRIPT,
             *(str(account_lock_path("dy", ident)) for ident in account_ids)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def release():
            if not process.stdin.closed:
                process.stdin.close()
            assert process.wait(timeout=5) == 0

        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=5), "isolated lock holder did not become ready"
            assert process.stdout.readline().strip() == "locked"
            yield release
        finally:
            if process.poll() is None:
                process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def private(account_id, owner):
        with store._connect() as db:
            db.execute("UPDATE crawler_accounts SET access_scope='private' WHERE id=?", (account_id,))
        auth.register_crawler_account(account_id, owner)

    return SimpleNamespace(
        store=store, auth=auth, owners=owners, accounts=accounts, worker=worker,
        started=started, stop=stop, enqueue=enqueue, busy=busy, private=private,
    )


def _assert_same_queue(scheduling, run_id, admission_id, reason="account_busy"):
    run = scheduling.store.get_run_for_worker(run_id)
    row = scheduling.store.admission.for_task(run_id)
    assert run.status.value == "QUEUED"
    assert run.job_id == run.claim_token == ""
    assert (row["id"], row["state"], row["queue_state"], row["waiting_reason"]) == (
        admission_id, "RESERVED", "QUEUED", reason)
    assert row["job_id"] == row["execution_token"] == ""
    assert row["charge_state"] == "CHARGED"
    assert not scheduling.started


def _assert_no_resume_or_duplicate(scheduling, expected_runs=1):
    with scheduling.store._connect() as db:
        assert db.execute("SELECT count(*) FROM investigation_runs").fetchone()[0] == expected_runs
        assert db.execute("SELECT count(*) FROM task_admissions").fetchone()[0] == expected_runs
        assert db.execute("SELECT count(*) FROM investigation_resume_commands").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM task_admission_commands").fetchone()[0] == 0


def test_initial_scan_skips_two_process_held_accounts_and_starts_third(scheduling):
    run_id, admission_id = scheduling.enqueue(scheduling.owners[0])
    with scheduling.busy("A", "B"):
        result = scheduling.worker.run_once()
    assert result.id == run_id
    assert scheduling.started[0][:3] == (run_id, "C", admission_id)
    assert scheduling.accounts.selections == [("C", ("A", "B", "C"))]
    _assert_no_resume_or_duplicate(scheduling)


def test_worker_poll_automatically_continues_original_run_after_all_busy(scheduling, monkeypatch):
    from backend.investigation_creation import worker as worker_module

    run_id, admission_id = scheduling.enqueue(scheduling.owners[0])
    polls = []
    with scheduling.busy("A", "B", "C") as release:
        def next_poll(seconds):
            polls.append(seconds)
            assert len(polls) == 1, "worker did not make progress after accounts were released"
            _assert_same_queue(scheduling, run_id, admission_id)
            _assert_no_resume_or_duplicate(scheduling)
            release()

        monkeypatch.setattr(worker_module, "time", SimpleNamespace(sleep=next_poll))
        scheduling.worker.run_forever(poll_seconds=.05, stop_event=scheduling.stop)
    assert polls == [.05]
    assert scheduling.started[0][:3] == (run_id, "A", admission_id)
    _assert_no_resume_or_duplicate(scheduling)


@pytest.mark.parametrize("change", ["cancel", "disable_user"])
def test_initial_wait_cancel_or_user_revocation_prevents_start(scheduling, change):
    owner = scheduling.owners[0]
    run_id, admission_id = scheduling.enqueue(owner)
    with scheduling.busy("A", "B", "C"):
        assert scheduling.worker.run_once() is None
        _assert_same_queue(scheduling, run_id, admission_id)
        if change == "cancel":
            scheduling.store.admission.cancel(run_id, owner)
        else:
            scheduling.auth.update_user(owner, actor_user_id="fixture", status="disabled")
    assert scheduling.worker.run_once() is None
    assert not scheduling.started
    row = scheduling.store.admission.for_task(run_id)
    assert row["id"] == admission_id
    assert row["state"] == "RELEASED"
    _assert_no_resume_or_duplicate(scheduling)


def test_initial_wait_rechecks_changed_account_grants_on_next_poll(scheduling):
    owner = scheduling.owners[0]
    for ident in "ABC":
        scheduling.private(ident, owner)
    run_id, admission_id = scheduling.enqueue(owner)
    with scheduling.busy("A", "B", "C"):
        assert scheduling.worker.run_once() is None
        _assert_same_queue(scheduling, run_id, admission_id)
        for ident in "ABC":
            scheduling.auth.unregister_crawler_account(ident)
    assert scheduling.worker.run_once() is None
    _assert_same_queue(scheduling, run_id, admission_id, "no_available_authorized_account")
    scheduling.auth.register_crawler_account("C", owner)
    assert scheduling.worker.run_once().id == run_id
    assert scheduling.started[0][:3] == (run_id, "C", admission_id)
    _assert_no_resume_or_duplicate(scheduling)


def test_other_users_free_private_account_is_not_borrowed(scheduling):
    alice, bravo = scheduling.owners
    scheduling.private("A", alice)
    scheduling.private("B", bravo)
    alice_run, alice_admission = scheduling.enqueue(alice, "alice")
    bravo_run, bravo_admission = scheduling.enqueue(bravo, "bravo")
    with scheduling.busy("A", "C"):
        assert scheduling.worker.run_once().id == bravo_run
        assert scheduling.started[0][:3] == (bravo_run, "B", bravo_admission)
        alice_row = scheduling.store.admission.for_task(alice_run)
        assert (alice_row["id"], alice_row["waiting_reason"]) == (alice_admission, "account_busy")
    assert scheduling.worker.run_once().id == alice_run
    # The existing scheduler prefers a public account once it becomes free.
    assert scheduling.started[1][:3] == (alice_run, "C", alice_admission)
    assert scheduling.accounts.selections == [("B", ("C", "B")), ("C", ("C", "A"))]
    _assert_no_resume_or_duplicate(scheduling, expected_runs=2)


def test_grant_revoked_after_selection_is_rechecked_before_business_start(scheduling, monkeypatch):
    owner = scheduling.owners[0]
    for ident in "ABC":
        scheduling.private(ident, owner)
    run_id, admission_id = scheduling.enqueue(owner)
    original = scheduling.accounts.record_fair_selection

    def revoke_selected(selected_id, eligible_ids):
        original(selected_id, eligible_ids)
        if selected_id == 'A':
            scheduling.auth.unregister_crawler_account(selected_id)

    monkeypatch.setattr(scheduling.accounts, "record_fair_selection", revoke_selected)
    result = scheduling.worker.run_once()
    assert result.id == run_id
    _assert_same_queue(scheduling, run_id, admission_id, 'account_authorization_changed')
    # S3 changes the baseline behavior: retain this Run and let the same poll
    # select authorized B; no admission/resume record or quota is recreated.
    scheduling.worker.run_forever(poll_seconds=.05, stop_event=scheduling.stop)
    assert scheduling.started[0][:3] == (run_id, 'B', admission_id)
    _assert_no_resume_or_duplicate(scheduling)


@pytest.mark.parametrize('barrier', ['job', 'pipeline', 'admission_started', 'possible_launch', 'recovery'])
def test_account_reselection_cannot_requeue_started_or_unknown_work(scheduling, barrier):
    from backend.investigation_creation.errors import LeaseLostError
    run_id, _ = scheduling.enqueue(scheduling.owners[0])
    run = scheduling.store.claim_next('fixture', task_id=run_id)
    with scheduling.store._connect() as db:
        if barrier == 'job':
            db.execute("UPDATE investigation_runs SET job_id='existing-job' WHERE id=?", (run_id,))
        elif barrier == 'pipeline':
            db.execute("UPDATE investigation_runs SET pipeline_started_at='started' WHERE id=?", (run_id,))
        elif barrier == 'admission_started':
            db.execute("UPDATE task_admissions SET execution_token=?,queue_state='RUNNING' WHERE task_id=?",
                       (run.claim_token, run_id))
        elif barrier == 'possible_launch':
            db.execute("UPDATE task_admissions SET collection_phase='MAY_HAVE_STARTED' WHERE task_id=?", (run_id,))
        else:
            db.execute("UPDATE investigation_runs SET recovery_required=1 WHERE id=?", (run_id,))
    assert not scheduling.store.defer_unstarted_account_selection(run_id, run.claim_token)
    assert scheduling.store.get_run_for_worker(run_id).claim_token == run.claim_token
    with pytest.raises(LeaseLostError):
        scheduling.store.defer_unstarted_account_selection(run_id, 'stale')
