"""Uploaded task inputs survive restart without changing ordinary job payloads."""
from copy import deepcopy
import json
import sqlite3

import pytest

from backend.audit_agent.job_store import JobStore


@pytest.fixture
def manifest():
    return {
        "session_id": "upload-session",
        "assets": [
            {"id": "image-one", "filename": "同名.png", "media_type": "image",
             "content_type": "image/png", "size": 128, "sha256": "a" * 64},
            {"id": "image-two", "filename": "同名.png", "media_type": "image",
             "content_type": "image/png", "size": 128, "sha256": "a" * 64},
            {"id": "video-one", "filename": "片段.mov", "media_type": "video",
             "content_type": "video/quicktime", "size": 512, "sha256": "b" * 64},
        ],
    }


def test_upload_manifest_roundtrips_create_read_lists_and_restart(tmp_path, manifest):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    frozen = deepcopy(manifest)
    created = store.create(
        job_id="uploaded", owner_user_id="owner", platform="local", crawl_mode="upload",
        run_crawler=False, upload_manifest=manifest,
    )
    assert created["upload_manifest"] == frozen
    manifest["assets"].reverse()
    manifest["assets"][0]["filename"] = "changed.mov"
    for reader in (store, JobStore(path)):
        jobs = [reader.get("uploaded"), reader.get_summary("uploaded"),
                *reader.list(owner_user_id="owner"), *reader.list_summaries(owner_user_id="owner")]
        assert len(jobs) == 4
        for job in jobs:
            assert job["upload_manifest"] == frozen
            assert job["platform"] == "local"
            assert job["crawl_mode"] == "upload"
            assert job["run_crawler"] is False
        assert reader.list(owner_user_id="other") == []
    with sqlite3.connect(path) as conn:
        encoded = conn.execute("SELECT upload_manifest FROM jobs").fetchone()[0]
    assert json.loads(encoded) == frozen


@pytest.mark.parametrize("replacement", [None, {}, {"session_id": "other", "assets": []}])
def test_upload_manifest_cannot_be_changed_or_removed(tmp_path, manifest, replacement):
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(job_id="uploaded", upload_manifest=manifest)
    with pytest.raises(ValueError, match="upload_manifest is immutable"):
        store.update("uploaded", upload_manifest=replacement, status="completed")
    job = store.get("uploaded")
    assert job["upload_manifest"] == manifest
    assert job["status"] == "queued"
    store.update("uploaded", status="completed")
    assert store.get("uploaded")["upload_manifest"] == manifest


def test_pre_upload_schema_migrates_without_changing_existing_jobs(tmp_path, manifest):
    path = tmp_path / "old-jobs.sqlite3"
    store = JobStore(path)
    created = store.create(job_id="ordinary", platform="dy", crawl_mode="search", keyword="旧任务")
    before = store.get("ordinary")
    assert "upload_manifest" not in created
    assert "upload_manifest" not in before
    # Reconstruct the actual immediately preceding schema while retaining data.
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE jobs DROP COLUMN upload_manifest")
    migrated = JobStore(path)
    assert migrated.get("ordinary") == before
    assert "upload_manifest" not in migrated.get_summary("ordinary")
    assert "upload_manifest" not in migrated.list()[0]
    assert "upload_manifest" not in migrated.list_summaries()[0]
    with sqlite3.connect(path) as conn:
        column = next(row for row in conn.execute("PRAGMA table_info(jobs)") if row[1] == "upload_manifest")
        assert column[2] == "TEXT"
        assert column[3] == 0
        assert conn.execute("SELECT upload_manifest FROM jobs").fetchone()[0] is None
    with pytest.raises(ValueError, match="immutable"):
        migrated.update("ordinary", upload_manifest=manifest)
    migrated.create(job_id="uploaded", platform="local", crawl_mode="upload", upload_manifest=manifest)
    reopened = JobStore(path)
    assert reopened.get("ordinary") == before
    assert reopened.get("uploaded")["upload_manifest"] == manifest
