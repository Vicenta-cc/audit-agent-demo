import pytest
from fastapi.testclient import TestClient

from backend.audit_agent.ingestion import AuditResultStore
from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.principal import Principal


@pytest.fixture
def publisher_api(tmp_path, monkeypatch):
    from backend import main

    path = tmp_path / "publisher.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    monkeypatch.setattr(main, "job_store", jobs)
    monkeypatch.setattr(main, "audit_result_store", results)
    monkeypatch.setattr(main, "_authz_enabled", lambda: True)
    monkeypatch.setitem(main.app.dependency_overrides, main.principal_provider, lambda: Principal("me"))

    def seed(job_id, owner="me"):
        jobs.create(job_id=job_id, owner_user_id=owner, platform="dy", display_name=f"调查 {job_id}")
        return results.upsert_result(job_id=job_id, platform="dy", content_key=job_id, result={
            "author": {"sec_uid": "publisher", "nickname": "帖子发布者"},
            "comments": [], "decision": "pass", "risk_level": "none",
        })

    return TestClient(main.app), jobs, seed, main, monkeypatch


def add_publisher(client, result, **extra):
    return client.post("/api/monitored-users/from-audit-result", json={"audit_result_id": result["id"], **extra})


def test_add_publisher_without_comments_creates_owned_account_and_source_topic(publisher_api):
    client, jobs, seed, main, monkeypatch = publisher_api
    source = seed("first")

    response = add_publisher(client, source)
    assert response.status_code == 200
    account = response.json()["item"]
    assert account["display_name"] == "帖子发布者"
    assert account["source_audit_result_id"] == source["id"]
    assert account["source_job_id"] == "first"
    assert account["suspected_related_accounts"] == []
    assert [item["id"] for item in client.get("/api/monitored-users").json()["items"]] == [account["id"]]
    folders = client.get("/api/monitored-user-folders").json()["items"]
    assert [(folder["title"], folder["members"]) for folder in folders] == [("调查 first", [account["id"]])]
    assert response.json()["folder"] == {"id": folders[0]["id"], "title": "调查 first"}
    assert "folder" not in account

    monkeypatch.setitem(main.app.dependency_overrides, main.principal_provider, lambda: Principal("other"))
    assert client.get("/api/monitored-users").json()["items"] == []
    assert client.get("/api/monitored-user-folders").json()["items"] == []


def test_repeated_add_and_another_post_reuse_publisher_without_comment_relations(publisher_api):
    client, jobs, seed, _, _ = publisher_api
    first, second = seed("first"), seed("second")

    responses = [add_publisher(client, source) for source in (first, first, second)]
    assert all(response.status_code == 200 for response in responses)
    ids = {response.json()["item"]["id"] for response in responses}
    assert len(ids) == 1
    assert len(client.get("/api/monitored-users").json()["items"]) == 1
    folders = client.get("/api/monitored-user-folders").json()["items"]
    assert {folder["title"] for folder in folders} == {"调查 first", "调查 second"}
    assert all(set(folder["members"]) == ids for folder in folders)
    with jobs._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitored_topic_sources").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM suspected_related_accounts").fetchone()[0] == 0


def test_foreign_source_cannot_create_publisher_or_topic(publisher_api):
    client, jobs, seed, _, _ = publisher_api
    foreign = seed("foreign", owner="other")

    assert add_publisher(client, foreign).status_code == 404
    assert client.get("/api/monitored-users").json()["items"] == []
    assert client.get("/api/monitored-user-folders").json()["items"] == []
    with jobs._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitored_users").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM monitored_topic_sources").fetchone()[0] == 0


def test_publisher_topic_choice_uses_same_defaults_and_existing_folder(publisher_api):
    client, jobs, seed, _, _ = publisher_api
    first, second = seed("first"), seed("second")

    custom_response = add_publisher(client, first, topic_title="  短主题  ")
    assert custom_response.status_code == 200
    custom = custom_response.json()
    assert custom["folder"]["title"] == "短主题"
    assert set(custom["folder"]) == {"id", "title"}
    defaults = client.get("/api/monitored-user-folders", params={"source_job_id": "first"}).json()
    assert defaults["task_title"] == "调查 first"
    assert defaults["default_title"] == "短主题"
    assert add_publisher(client, first).json()["folder"] == custom["folder"]

    # Selecting an existing folder sends its title, as in comment linking.
    selected_response = add_publisher(client, second, topic_title=defaults["items"][0]["title"])
    assert selected_response.status_code == 200
    selected = selected_response.json()
    assert selected["folder"] == custom["folder"]
    assert selected["item"]["id"] == custom["item"]["id"]

    blank = add_publisher(client, first, topic_title="   ").json()
    assert blank["folder"]["title"] == "调查 first"
    assert blank["folder"]["id"] != custom["folder"]["id"]
    assert add_publisher(client, first, topic_title="").json()["folder"] == blank["folder"]
    folders = client.get("/api/monitored-user-folders").json()["items"]
    assert {folder["title"] for folder in folders} == {"短主题", "调查 first"}
    assert all(folder["members"] == [custom["item"]["id"]] for folder in folders)
    with jobs._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitored_topic_sources").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM suspected_related_accounts").fetchone()[0] == 0
