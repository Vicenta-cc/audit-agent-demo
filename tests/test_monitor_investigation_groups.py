"""Monitor grouping uses owned, committed round membership, never task names."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.investigation.store import InvestigationStore
from backend.investigation_creation.conversation import InvestigationCreationConversationService
from backend.investigation_creation.principal import Principal
from backend.investigation_creation.rounds import draft_ids
from backend.investigation_creation.store import InvestigationCreationStore


@pytest.fixture
def grouping(tmp_path):
    creation = InvestigationCreationStore(tmp_path / "creation.sqlite3")
    sessions = InvestigationStore(tmp_path / "sessions.sqlite3")
    service = object.__new__(InvestigationCreationConversationService)
    service.store = sessions
    service.tool_service = SimpleNamespace(application_service=SimpleNamespace(store=creation))
    return service, creation, sessions


def _draft(store, draft_id, session_id, *, title="同名调查", owner="alice", job_id=None, operation=True):
    with store._connect() as db:
        db.execute("""INSERT INTO investigation_drafts
            (id,owner_principal,status,current_revision,title,objective,configuration_json,
             created_by,updated_by,created_at,updated_at)
            VALUES (?,?,'DRAFT',1,?,'','{}',?,?,'','')""", (draft_id, owner, title, owner, owner))
        db.execute("""INSERT INTO investigation_draft_revisions
            (draft_id,revision,title,objective,configuration_json,created_by,created_at)
            VALUES (?,1,?,'','{}',?,'')""", (draft_id, title, owner))
        if operation:
            db.execute("""INSERT INTO draft_creation_operations
                (id,session_id,principal,scope,state,draft_id)
                VALUES (?,?,?,?,'CREATED',?)""", (f"op:{draft_id}", session_id, owner, draft_id, draft_id))
        if job_id:
            db.execute("""INSERT INTO investigation_runs
                (id,owner_principal,draft_id,draft_revision,idempotency_key,status,
                 confirmed_configuration_json,confirmed_by,confirmed_at,job_id,created_at,updated_at)
                VALUES (?,?,?,1,?,'QUEUED','{}',?,'',?,'','')""",
                (f"run:{draft_id}", owner, draft_id, draft_id, owner, job_id))


def _receipt(store, draft_id, session_id, *, revision=1, status="SUCCEEDED", response=None, tool="create_investigation_draft"):
    with store._connect() as db:
        key = f"receipt:{draft_id}:{revision}:{status}:{tool}"
        response = response if response is not None else json.dumps({"status": "ok", "data": {"draft": {"id": draft_id, "current_revision": revision}}})
        db.execute("""INSERT INTO investigation_creation_tool_receipts
            (receipt_id,session_id,turn_id,tool_call_id,principal,tool_name,arguments_fingerprint,
             is_mutation,status,response_json,created_at)
            VALUES (?,?,?,?,'alice',?,'',1,?,?,'')""", (key, session_id, key, key, tool, status, response))


def test_groups_keep_round_ordinals_and_separate_identical_titles(grouping):
    service, store, sessions = grouping
    first = sessions.create_creation_session(principal="alice")
    second = sessions.create_creation_session(principal="alice")
    _draft(store, "unstarted", first.id)
    _draft(store, "first-job", first.id, title="补充范围", job_id="job-a")
    _draft(store, "second-job", first.id, title="再次调查", job_id="job-b")
    _draft(store, "different-session", second.id, job_id="job-c")
    result = service.job_investigations(["job-a", "job-b", "job-c"], principal=Principal("alice"))
    assert result["job-a"] == {"workspace_session_id": first.id, "workspace_title": "同名调查",
        "round_number": 2, "round_title": "补充范围"}
    assert result["job-b"]["round_number"] == 3
    assert result["job-c"]["round_number"] == 1
    assert result["job-c"]["workspace_session_id"] != first.id
    assert result["job-c"]["workspace_title"] == result["job-a"]["workspace_title"]
    assert set(service.job_investigations(["job-b"], principal=Principal("alice"))) == {"job-b"}


def test_shared_jobs_and_closed_workspaces_do_not_leak_group_metadata(grouping):
    service, store, sessions = grouping
    active = sessions.create_creation_session(principal="alice")
    closed = sessions.create_creation_session(principal="alice")
    foreign = sessions.create_creation_session(principal="bob")
    _draft(store, "active", active.id, job_id="owned")
    _draft(store, "closed", closed.id, job_id="closed")
    _draft(store, "foreign", foreign.id, owner="bob", title="private title", job_id="granted")
    with sessions._connect() as db:
        db.execute("UPDATE investigation_sessions SET status='closed' WHERE id=?", (closed.id,))
    assert set(service.job_investigations(["owned", "closed", "granted"], principal=Principal("alice"))) == {"owned"}
    assert set(service.job_investigations(["owned", "granted"], principal=Principal("bob"))) == {"granted"}
    assert service.job_investigations([], principal=Principal("alice")) == {}


def test_legacy_receipts_share_canonical_membership_and_ignore_invalid_receipts(grouping):
    service, store, sessions = grouping
    session = sessions.create_creation_session(principal="alice")
    for draft in ("legacy", "duplicate", "later-revision", "failed", "invalid-json", "wrong-tool"):
        _draft(store, draft, session.id, job_id=draft, operation=draft == "duplicate")
    _receipt(store, "legacy", session.id)
    _receipt(store, "duplicate", session.id)
    _receipt(store, "later-revision", session.id, revision=2)
    _receipt(store, "failed", session.id, status="FAILED")
    _receipt(store, "invalid-json", session.id, response="not JSON")
    _receipt(store, "wrong-tool", session.id, tool="get_investigation_draft")
    with store._connect() as db:
        assert draft_ids(db, session.id, "alice") == ["legacy", "duplicate"]
    result = service.job_investigations(["legacy", "duplicate", "later-revision", "failed", "invalid-json", "wrong-tool"], principal=Principal("alice"))
    assert set(result) == {"legacy", "duplicate"}
    assert result["duplicate"]["round_number"] == 2


def test_job_api_projects_only_authorized_ids_and_authorizes_detail_first(grouping, monkeypatch):
    from backend import main

    service, store, sessions = grouping
    session = sessions.create_creation_session(principal="alice")
    _draft(store, "allowed", session.id, job_id="allowed")
    _draft(store, "not-visible", session.id, job_id="not-visible")
    monkeypatch.setattr(main, "investigation_creation_conversation_service", service)
    monkeypatch.setattr(main, "_job_list_scope", lambda principal: (principal.id, ("shared",)))
    monkeypatch.setattr(main, "job_store", SimpleNamespace(
        list_summaries=lambda **kwargs: [{"id": "allowed"}, {"id": "shared"}],
        get_summary=lambda job_id: {"id": job_id}))
    monkeypatch.setattr(main, "audit_result_store", SimpleNamespace(
        risk_summaries_for_jobs=lambda ids: {key: {} for key in ids}))
    monkeypatch.setattr(main, "enrich_job", lambda job, **kwargs: dict(job))
    monkeypatch.setattr(main, "_require_job", lambda *args: None)
    listed = {job["id"]: job for job in main.list_jobs(Principal("alice"))}
    assert set(listed) == {"allowed", "shared"}
    assert "investigation" not in listed["shared"]
    assert main.get_job("allowed", Principal("alice"))["investigation"] == listed["allowed"]["investigation"]

    def denied(*args):
        raise HTTPException(404, "Job not found")

    monkeypatch.setattr(main, "_require_job", denied)
    monkeypatch.setattr(service, "job_investigations", lambda *args, **kwargs: pytest.fail("read metadata before authorization"))
    with pytest.raises(HTTPException):
        main.get_job("not-visible", Principal("alice"))
