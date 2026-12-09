from copy import deepcopy
from types import SimpleNamespace

from test_investigation_creation_conversation import creation_stack
from test_upload_reporting import upload_reporting
from backend.reporting.store import ReportStore

import pytest

from backend.reporting.account_overview import (
    is_uploaded_snapshot, public_account_overview_projection, uploaded_account_projection,
)
from backend.reporting.errors import ReportValidationError
from backend.reporting.unified_graph import UnifiedAuditReportGraph


def frozen_upload(count=1):
    assets = [dict(id=f"attachment:{i:032x}", filename="same.png", media_type="image",
                   content_type="image/png", size=10, sha256="a" * 64) for i in range(count)]
    return SimpleNamespace(
        snapshot_hash="frozen-test-snapshot",
        statistics={"source_task_identity": {"media_source": "upload", "upload_manifest": {
            "session_id": "session", "assets": assets}}},
        posts=tuple(SimpleNamespace(ref=f"post:{i}", payload={"platform": "local",
            "upload_order": i, "upload_attachment": deepcopy(asset), "comments": [],
            "raw_content_payload": {"author": {"nickname": ""}}}) for i, asset in enumerate(assets)),
        findings=tuple(SimpleNamespace(ref=f"finding:{i}", post_ref=f"post:{i}",
            payload={"decision": "pass", "risk_level": "none"}) for i in range(count)),
    )


def test_upload_not_applicable_projection_has_no_invented_account():
    snapshot = frozen_upload(31)
    assert is_uploaded_snapshot(snapshot)
    coverage = UnifiedAuditReportGraph._validate_snapshot(snapshot)
    assert coverage["applicability"] == "not_applicable"
    projection = uploaded_account_projection(snapshot)
    assert projection["entries"] == []
    public = public_account_overview_projection(projection)
    assert public["account_coverage_statistics"]["accounts_applicability"] == "not_applicable"
    assert public["full_account_index"]["available"] is False
    assert "不适用" in public["scope_boundary"]


@pytest.mark.parametrize("mutation", ["manifest", "order", "descriptor", "platform", "author", "comments"])
def test_not_applicable_requires_matching_frozen_upload_identity(mutation):
    snapshot = frozen_upload()
    if mutation == "manifest":
        snapshot.statistics["source_task_identity"]["upload_manifest"] = {}
    elif mutation == "order":
        snapshot.posts[0].payload["upload_order"] = 1
    elif mutation == "descriptor":
        snapshot.posts[0].payload["upload_attachment"]["filename"] = "replaced.png"
    elif mutation == "platform":
        snapshot.posts[0].payload["platform"] = "dy"
    elif mutation == "author":
        snapshot.posts[0].payload["raw_content_payload"]["author"] = {"sec_uid": "real-author"}
    else:
        snapshot.posts[0].payload["comments"] = [{"content": "comment"}]
    with pytest.raises(ReportValidationError):
        uploaded_account_projection(snapshot)


def test_raw_local_platform_cannot_bypass_platform_count_or_identity():
    snapshot = frozen_upload(31)
    snapshot.statistics.clear()
    assert not is_uploaded_snapshot(snapshot)
    with pytest.raises(ReportValidationError):
        UnifiedAuditReportGraph._validate_snapshot(snapshot)
    with pytest.raises(ReportValidationError):
        uploaded_account_projection(snapshot)


@pytest.mark.parametrize("count,failed", [(3, 1), (31, 0)])
def test_upload_publication_and_reopen_keep_all_files_and_account_not_applicable(upload_reporting, count, failed):
    state = upload_reporting(count=count, failed=failed)
    result = state.publish()
    reopened = ReportStore(state.reports.db_path)
    assert reopened.get_version(result.report_version_id)["status"] == "published"
    snapshot = reopened.load_immutable_snapshot(result.report_version_id)
    assert len(snapshot.posts) == count - failed
    assert len(snapshot.statistics["source_coverage"]["uploaded_materials"]) == count
    projection = reopened.get_report_account_projection(result.report_version_id)
    assert projection["all_entries"] == []
    assert projection["account_coverage_statistics"]["accounts_applicability"] == "not_applicable"
    assert projection["full_account_index"]["available"] is False
    document = reopened.get_frontend_report(result.report_version_id)
    assert len(document["posts"]) == count - failed
    assert "source_task_identity" not in document["statistics"]
    assert document["comment_audit_coverage"]["applicability"] == "not_applicable"
    presentation = reopened.get_presentation_projection(result.report_version_id)
    assert presentation["statistics"]["accounts_applicability"] == "not_applicable"
    assert presentation["statistics"]["comment_audit_coverage"]["applicability"] == "not_applicable"
    assert presentation["statistics"]["comment_audit_coverage"]["available"] is False
    assert presentation["statistics"]["stored_comments"] is None
    assert presentation["accounts"]["status"] == "not_applicable"
    assert presentation["accounts"]["index"]["available"] is False
    assert presentation["accounts"]["risk_commenters"]["status"] == "not_applicable"
    assert presentation["accounts"]["cross_investigation_commenters"]["total_count"] is None
    sections = {s["section_number"]: s for s in document["ordered_sections"]}
    assert "上传文件" in sections["1"]["paragraphs"][0]["text"]
    assert "不适用" in sections["5"]["paragraphs"][0]["text"]
    assert "账号的其他内容" not in str(sections["7"])


def test_platform_missing_author_still_rejects_account_projection(tmp_path):
    import json
    import runpy
    import sqlite3
    from pathlib import Path
    seed = runpy.run_path(str(Path(__file__).with_name("test_pass_report.py")))
    source, store = seed["seed_audit"](tmp_path)
    with sqlite3.connect(store.db_path) as db:
        row = db.execute("SELECT id,result_json FROM audit_results").fetchone()
        payload = json.loads(row[1])
        payload["author"] = {}
        db.execute("UPDATE audit_results SET result_json=? WHERE id=?", (json.dumps(payload), row[0]))
    with pytest.raises((ValueError, ReportValidationError)):
        seed["R31ReportRuntime"](store).generate("new-search-task", source=source, model_client=None,
            checkpoint_path=tmp_path / "checkpoints.sqlite3")


def test_reopen_detects_replaced_upload_coverage(upload_reporting, monkeypatch):
    from backend.reporting.errors import ReportGenerationError
    state = upload_reporting()
    result = state.publish()
    store = ReportStore(state.reports.db_path)
    manifest = deepcopy(store.get_source_snapshot(result.report_version_id))
    manifest["statistics"]["source_coverage"]["uploaded_materials"][0]["filename"] = "replaced.png"
    monkeypatch.setattr(store, "get_source_snapshot", lambda _, *, connection=None: manifest)
    with pytest.raises(ReportGenerationError, match="Snapshot hash"):
        store.load_immutable_snapshot(result.report_version_id)
