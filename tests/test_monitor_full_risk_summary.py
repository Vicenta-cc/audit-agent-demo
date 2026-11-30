"""Monitor totals use full authorized job results, never preview pagination."""
import pytest
from fastapi import HTTPException

from backend.audit_agent.ingestion import AuditResultStore, IngestionStore
from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.principal import Principal


@pytest.fixture
def monitor_store(tmp_path, monkeypatch):
    from backend import main

    path = tmp_path / "monitor.sqlite3"
    jobs = JobStore(path)
    results = AuditResultStore(path)
    ingestion = IngestionStore(path)
    for job_id, owner in (("old", "alice"), ("new", "alice"), ("private", "bob")):
        jobs.create(job_id=job_id, owner_user_id=owner, platform="dy", run_crawler=False)
        jobs.update(job_id, status="completed")
    with results._connect() as conn:
        conn.executemany(
            """INSERT INTO audit_results
                (job_id, platform, content_key, decision, risk_level, result_json,
                 created_at, updated_at, analyzed_at)
                VALUES (?, 'dy', ?, 'reject', 'high', '{}', '', '', '')""",
            [("old", str(i)) for i in range(1280)]
            + [("new", str(i)) for i in range(100)]
            + [("private", "secret")],
        )
    monkeypatch.setattr(main, "job_store", jobs)
    monkeypatch.setattr(main, "audit_result_store", results)
    monkeypatch.setattr(main, "ingestion_store", ingestion)
    monkeypatch.setattr(main, "_job_list_scope", lambda principal: (principal.id, ()))
    monkeypatch.setattr(main, "_authz_enabled", lambda: False)
    return main, results


def test_job_list_batches_full_authorized_totals(monitor_store, monkeypatch):
    main, results = monitor_store
    aggregate = results.risk_summaries_for_jobs
    seen = []

    def counted(job_ids):
        job_ids = tuple(job_ids)
        seen.append(job_ids)
        return aggregate(job_ids)

    monkeypatch.setattr(results, "risk_summaries_for_jobs", counted)
    jobs = {job["id"]: job for job in main.list_jobs(Principal("alice"))}
    assert set(jobs) == {"old", "new"}
    assert len(seen) == 1
    assert set(seen[0]) == {"old", "new"}
    assert jobs["old"]["risk_summary"]["risk_count"] == 1280
    assert jobs["old"]["risk_summary"]["high_count"] == 1280
    assert jobs["new"]["risk_summary"]["risk_count"] == 100
    # Latest 100 is entirely another job, but the old job's full total survives.
    latest = results.list_results(limit=100, sort="latest")
    assert all(row["job_id"] != "old" for row in latest["items"])


def test_job_detail_matches_list_and_checks_access_before_summary(monitor_store, monkeypatch):
    main, results = monitor_store
    listing = {job["id"]: job for job in main.list_jobs(Principal("alice"))}
    assert main.get_job("old", Principal("alice"))["risk_summary"] == listing["old"]["risk_summary"]

    def denied(*args, **kwargs):
        raise HTTPException(404, "Job not found")

    monkeypatch.setattr(main, "_require_job", denied)
    monkeypatch.setattr(results, "risk_summaries_for_jobs", lambda _: pytest.fail("aggregated before authorization"))
    with pytest.raises(HTTPException) as error:
        main.get_job("private", Principal("alice"))
    assert error.value.status_code == 404


def test_result_categories_are_exclusive_and_match_effective_json(tmp_path):
    import json
    results = AuditResultStore(tmp_path / "categories.sqlite3")
    samples = [
        ("high", {"risk_level": " 高风险 ", "decision": "pass"}, "high"),
        ("medium", {"risk_level": " MID ", "decision": "reject"}, "medium"),
        ("safe", {"risk_level": "none", "decision": " PASS ", "audit_completion_status": "completed"}, "safe"),
        ("partial", {"risk_level": "none", "decision": "pass", "audit_completion_status": "partial"}, "review"),
        ("manual", {"risk_level": "none", "decision": "pass", "manual_review_required": True}, "review"),
        ("gaps", {"risk_level": "none", "decision": "pass", "audit_gaps": [{"stage": "audio"}]}, "review"),
        ("unknown", {"risk_level": "unknown", "decision": "review"}, "review"),
        ("null", {"decision": None, "risk_level": None}, "review"),
        ("empty", {"decision": "", "risk_level": ""}, "review"),
    ]
    with results._connect() as conn:
        # Deliberate denormalized conflicts: the JSON payload wins in visible rows.
        conn.executemany(
            """INSERT INTO audit_results
                (job_id, platform, content_key, decision, risk_level, result_json,
                 created_at, updated_at, analyzed_at)
                VALUES ('job', 'dy', ?, 'reject', 'high', ?, '', '', '')""",
            [(key, json.dumps(payload)) for key, payload, _ in samples],
        )
    seen = set()
    for category in ("high", "medium", "review", "safe"):
        expected = {key for key, _, bucket in samples if bucket == category}
        page = results.list_results("job", result_category=category, limit=1)
        all_rows = results.list_results("job", result_category=category)
        assert page["total"] == len(expected)
        actual = {row["content_key"] for row in all_rows["items"]}
        assert actual == expected
        assert not (seen & actual)
        seen |= actual
    assert len(seen) == results.list_results("job")["total"] == len(samples)
    summary = results.risk_summaries_for_jobs(("job",))["job"]
    assert summary["high_count"] == 1
    assert summary["medium_count"] == 1
    assert summary["risk_count"] == 1


def test_category_filter_preserves_authorized_scope(monitor_store):
    main, results = monitor_store
    assert results.list_results(result_category="high", owner_user_id="alice", limit=1)["total"] == 1380
    assert results.list_results(result_category="high", owner_user_id="bob", limit=1)["total"] == 1
    with pytest.raises(ValueError, match="Invalid result category"):
        results.list_results(result_category="invalid")


def test_api_rejects_unknown_category_before_query(monitor_store, monkeypatch):
    from fastapi.testclient import TestClient
    main, results = monitor_store
    monkeypatch.setattr(results, "list_results", lambda *a, **kw: pytest.fail("invalid filter reached query"))
    response = TestClient(main.app).get("/api/audit-results?result_category=invalid")
    assert response.status_code == 422
