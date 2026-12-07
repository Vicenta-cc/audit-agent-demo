import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent import pipeline as module
from backend.audit_agent.crawler_route import CollectionRouteError
from backend.audit_agent.job_store import JobStore


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(module.settings, "outputs_dir", tmp_path / "outputs")
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(job_id="diagnostic-job", platform="dy", run_crawler=True)
    monkeypatch.setattr(module, "job_store", store)
    pipeline = module.AuditPipeline.__new__(module.AuditPipeline)
    pipeline.job_id = "diagnostic-job"
    pipeline.ingestion = SimpleNamespace(reset_analyzing_for_task=Mock())
    return pipeline


def test_route_diagnostic_keeps_suppressed_context_and_distinct_caught_error(pipeline):
    try:
        try:
            raise ValueError("https://private.invalid/?token=secret-cookie")
        except ValueError:
            raise CollectionRouteError("SUPPLEMENT_DEFERRED") from None
    except CollectionRouteError as error:
        original = error
        original.crawler_attempt_id = "a" * 32
    try:
        raise RuntimeError("Authorization: secret-cookie")
    except RuntimeError as error:
        pipeline._record_route_block(original, caught_error=error)

    files = list((module.settings.outputs_dir / pipeline.job_id / "collection_failures").glob("*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text())
    assert [item["error_type"] for item in data["exception_chain"]] == ["CollectionRouteError", "ValueError"]
    assert data["exception_chain"][0]["code"] == "SUPPLEMENT_DEFERRED"
    assert data["exception_chain"][0]["crawler_attempt_id"] == "a" * 32
    assert data["exception_chain"][1]["stack_frames"][-1]["function"] == "test_route_diagnostic_keeps_suppressed_context_and_distinct_caught_error"
    assert data["caught_exception_chain"][0]["error_type"] == "RuntimeError"
    assert "secret-cookie" not in files[0].read_text()
    assert "private.invalid" not in files[0].read_text()
    assert files[0].stat().st_mode & 0o777 == 0o600
    job = module.job_store.get(pipeline.job_id)
    assert (job["status"], job["crawl_status"], job["analysis_status"], job["error"]) == (
        "crawl_paused", "stopped", "pending", "SUPPLEMENT_DEFERRED")
    pipeline.ingestion.reset_analyzing_for_task.assert_called_once_with(pipeline.job_id)


def test_diagnostic_write_failure_does_not_change_route_result(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline, "_save_audit_trace", Mock(side_effect=OSError("disk unavailable")))
    pipeline._record_route_block(CollectionRouteError("PROXY_UNAVAILABLE"))
    job = module.job_store.get(pipeline.job_id)
    assert job["status"] == "interrupted"
    assert job["error"] == "PROXY_UNAVAILABLE"


def test_each_failure_keeps_its_own_diagnostic_without_mutating_control(pipeline):
    before = module.job_store.get(pipeline.job_id)
    error = CollectionRouteError("SUPPLEMENT_DEFERRED")
    first = pipeline._record_collection_error_diagnostic(error, phase="route_block")
    second = pipeline._record_collection_error_diagnostic(error, phase="recovery_deferred")
    assert first != second
    assert len(list((module.settings.outputs_dir / pipeline.job_id / "collection_failures").glob("*.json"))) == 2
    after = module.job_store.get(pipeline.job_id)
    assert {key: value for key, value in after.items() if key != "logs"} == {
        key: value for key, value in before.items() if key != "logs"}


def test_diagnostic_logging_failure_preserves_saved_trace(pipeline, monkeypatch):
    monkeypatch.setattr(module.job_store, "log", Mock(side_effect=RuntimeError("logging unavailable")))
    saved = pipeline._record_collection_error_diagnostic(CollectionRouteError("SUPPLEMENT_DEFERRED"), phase="route_block")
    assert saved and json.loads(Path(saved).read_text())["phase"] == "route_block"
