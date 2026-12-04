"""Upload raw evidence belongs to a task even when asset identity is shared."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from backend.audit_agent.ingestion import IngestionStore, SelectedContentPayloadUnavailableError


def item(asset="a", order=0):
    return {"note_id": asset, "title": "same.png", "upload_order": order,
            "upload_attachment": {"id": asset, "filename": "same.png", "media_type": "image",
                                  "content_type": "image/png", "size": 10, "sha256": "a" * 64}}


def ingest(store, root, task, items, batch="one"):
    folder = root / task
    folder.mkdir(exist_ok=True)
    path = folder / f"{batch}.json"
    path.write_text(json.dumps({"task_id": task, "platform": "local", "keyword": task,
                               "items": items, "comments": []}))
    return store.ingest_batch(path, folder / "raw")


def test_shared_asset_keeps_each_tasks_frozen_raw_context_and_result(tmp_path):
    store = IngestionStore(tmp_path / "index.sqlite3")
    [first] = ingest(store, tmp_path, "first", [item()])
    first_path = Path(first["raw_item_path"])
    original = first_path.read_bytes()
    with store._connect() as conn:
        conn.execute("UPDATE task_contents SET analyze_status='completed', result_path='first-result', audit_result_id=7")
        first_membership = dict(conn.execute("SELECT * FROM task_contents").fetchone())
    second = ingest(store, tmp_path, "second", [item("b"), item("a", 1)])
    assert len(second) == 2
    assert second[1]["content_id"] == first["content_id"]
    assert Path(second[1]["raw_item_path"]).parent == tmp_path / "second" / "raw"
    assert first_path.read_bytes() == original
    assert ingest(store, tmp_path, "second", [item("b"), item("a", 1)]) == []
    replay = ingest(store, tmp_path, "second", [item("b"), item("a", 1)], "two")
    assert [ref["content_id"] for ref in replay] == [ref["content_id"] for ref in second]
    reopened = IngestionStore(tmp_path / "index.sqlite3")
    for task, expected in (("first", [item()]), ("second", [item("b"), item("a", 1)])):
        members, refs = reopened.validated_selection_for_task(task, complete_only=True)
        assert len(refs) == len(expected)
        for member, ref, wanted in zip(members, refs, expected):
            raw = json.loads(Path(ref["raw_item_path"]).read_text())
            assert raw["task_id"] == task
            assert raw["item"] == wanted
            assert ref["use_context"]["task_id"] == task
            assert ref["use_context"]["keyword"] == task
            assert ref["item"]["upload_order"] == wanted["upload_order"]
            assert ref["item"]["upload_attachment"] == wanted["upload_attachment"]
    with store._connect() as conn:
        assert dict(conn.execute("SELECT * FROM task_contents WHERE task_id='first'").fetchone()) == first_membership
        assert conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 2
        assert all(not row[0] for row in conn.execute("SELECT raw_item_path FROM contents"))
    assert first_path.read_bytes() == original


@pytest.mark.parametrize("status", ["queued", "failed", "analyzing", "completed"])
@pytest.mark.parametrize("change", ["order", "metadata"])
def test_same_task_rejects_changed_frozen_evidence(tmp_path, status, change):
    store = IngestionStore(tmp_path / "index.sqlite3")
    [original] = ingest(store, tmp_path, "task", [item()])
    path = Path(original["raw_item_path"])
    original_bytes = path.read_bytes()
    with store._connect() as conn:
        conn.execute("UPDATE task_contents SET analyze_status=?", (status,))
    changed = deepcopy(item())
    if change == "order":
        changed["upload_order"] = 1
    else:
        changed["upload_attachment"]["filename"] = "replacement.png"
    with pytest.raises(ValueError, match="immutable"):
        ingest(store, tmp_path, "task", [changed], "two")
    assert path.read_bytes() == original_bytes
    assert store.selection_membership_for_task("task")[0]["analyze_status"] == status


def test_failed_upload_replays_frozen_raw_and_completed_upload_is_unchanged(tmp_path):
    store = IngestionStore(tmp_path / "index.sqlite3")
    [original] = ingest(store, tmp_path, "task", [item()])
    path = Path(original["raw_item_path"])
    original_bytes = path.read_bytes()
    with store._connect() as conn:
        conn.execute("UPDATE task_contents SET analyze_status='failed'")
    [retry] = ingest(store, tmp_path, "task", [item()], "retry")
    assert retry["item"] == original["item"]
    with store._connect() as conn:
        conn.execute("UPDATE task_contents SET analyze_status='completed', result_path='result'")
        before = dict(conn.execute("SELECT * FROM task_contents").fetchone())
    assert ingest(store, tmp_path, "task", [item()], "completed") == []
    with store._connect() as conn:
        assert dict(conn.execute("SELECT * FROM task_contents").fetchone()) == before
    assert path.read_bytes() == original_bytes


def test_validated_selection_rejects_other_tasks_raw(tmp_path):
    store = IngestionStore(tmp_path / "index.sqlite3")
    [first] = ingest(store, tmp_path, "first", [item()])
    ingest(store, tmp_path, "second", [item()])
    with store._connect() as conn:
        conn.execute("UPDATE task_contents SET raw_item_path=? WHERE task_id='second'", (first["raw_item_path"],))
    with pytest.raises(SelectedContentPayloadUnavailableError, match="another task"):
        store.validated_selection_for_task("second")
