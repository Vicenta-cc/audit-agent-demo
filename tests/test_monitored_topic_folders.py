import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.audit_agent.ingestion import AuditResultStore
from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.principal import Principal


LONG = "核查景区暑期双人票和亲子套票在直播宣传、团购详情与预约页面中的入园时段及退订条件是否一致"


def seed(jobs, results, job, owner="me", title=LONG):
    jobs.create(job_id=job, owner_user_id=owner, platform="dy", display_name=title)
    return results.upsert_result(job_id=job, platform="dy", content_key=job,
        result={"author": {"sec_uid": "publisher", "nickname": "发布者"},
                "comments": [{"comment_id": "comment", "sec_uid": "reader", "nickname": "评论者"}]})


def test_official_folder_api_and_relation_are_durable_and_scoped(tmp_path, monkeypatch):
    from backend import main

    path = tmp_path / "api.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    a, b = seed(jobs, results, "a"), seed(jobs, results, "b", title="第二次调查")
    foreign = seed(jobs, results, "foreign", owner="other", title="其他用户的任务")
    monkeypatch.setattr(main, "job_store", jobs)
    monkeypatch.setattr(main, "audit_result_store", results)
    monkeypatch.setattr(main, "_authz_enabled", lambda: True)
    monkeypatch.setitem(main.app.dependency_overrides, main.principal_provider, lambda: Principal("me"))
    client = TestClient(main.app)
    endpoint = "/api/monitored-user-folders"

    def post(parent, **extra):
        return client.post("/api/monitored-users/comment-relation", json={
            "relation_context": {"source": "comment_user_analysis", "parent_audit_result_id": parent["id"],
                                 "source_comment_id": "comment", "source_job_id": "forged"}, **extra})

    assert client.get(endpoint, params={"source_job_id": "a"}).json()["default_title"] == LONG
    short = post(a, topic_title=" 票券 ").json()
    assert short["folder"]["title"] == "票券"
    assert short["relation"]["monitored_user_id"] == short["monitored_user_id"]
    assert post(a).json() == short
    assert client.get(endpoint, params={"source_job_id": "a"}).json()["default_title"] == "票券"
    full = post(a, topic_title="").json()
    assert full["folder"]["title"] == LONG
    assert post(b).json()["monitored_user_id"] == short["monitored_user_id"]
    assert post(foreign).status_code == 404
    assert client.get(endpoint, params={"source_job_id": "foreign"}).status_code == 404
    assert client.get(endpoint, params={"source_job_id": "a"}).json()["default_title"] == LONG

    with jobs._connect() as conn:
        rows = conn.execute("SELECT source_job_title, source_result_id, source_comment_id FROM monitored_topic_sources").fetchall()
        assert {tuple(row) for row in rows} == {(LONG, a["id"], "comment"), ("第二次调查", b["id"], "comment")}
        assert len(rows) == 3
        assert conn.execute("SELECT COUNT(*) FROM suspected_related_accounts").fetchone()[0] == 1
        plan = {"validation_origin": "confirmed_run", "inputs": {"configuration": {
            "relevance_scope_state": {"status": "resolved", "target": {"name": "杭州"}}}}}
        conn.execute("UPDATE jobs SET geographic_plan=? WHERE id='a'", (json.dumps(plan),))

    monkeypatch.setattr(main, "job_store", JobStore(path))
    items = client.get(endpoint).json()["items"]
    assert {f["title"]: f["region"] for f in items} == {"票券": "杭州", LONG: "杭州", "第二次调查": ""}
    assert all(f["members"] == [short["monitored_user_id"]] for f in items)
    monkeypatch.setitem(main.app.dependency_overrides, main.principal_provider, lambda: Principal("other"))
    assert client.get(endpoint).json()["items"] == []
    assert post(foreign, topic_title="票券").json()["folder"]["id"] != short["folder"]["id"]


def test_migration_recovers_known_legacy_sources_once(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    first, second = seed(jobs, results, "first", title="最初任务"), seed(jobs, results, "second", title="后续任务")
    third = seed(jobs, results, "third", owner="other", title="不可见的标题")
    one = jobs.upsert_monitored_user_from_audit_result(second, owner_user_id="me")["id"]
    context = {"source": "comment_user_analysis", "source_comment_id": "comment"}
    jobs.upsert_comment_user_relation(parent_audit_result=first, relation_context=context, analysis_job_id="", owner_user_id="me")
    jobs.upsert_monitored_user_from_audit_result(second, owner_user_id="me")
    missing = jobs.upsert_monitored_user_from_audit_result(
        {**third, "author": {"sec_uid": "different"}}, owner_user_id="me")["id"]
    with jobs._connect() as conn:
        conn.execute("DROP TABLE monitored_topic_sources")
    jobs = JobStore(path)
    listing = jobs.list_monitored_user_folders(owner="me", principal_id="me", job_owner="me", granted_jobs=())
    assert {f["title"]: f["members"] for f in listing["items"]} == {
        "最初任务": [one], "后续任务": [one], "来源待确认": [missing]}
    with jobs._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM monitored_topic_sources").fetchone()[0] == 2
    JobStore(path)
    with jobs._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM monitored_topic_sources").fetchone()[0] == 2


@pytest.mark.parametrize(("fields", "expected"), [
    ({"input_type": "local_video", "input_filename": "现场核查.mp4", "keyword": "备用词"}, "现场核查.mp4"),
    ({"crawl_mode": "creator", "creator_url": "https://www.douyin.com/user/creator"}, "https://www.douyin.com/user/creator"),
    ({"crawl_mode": "creator", "creator_id": "creator"}, "creator"),
    ({"keyword": "街区停车"}, "街区停车"),
    ({"lexicon_category": "停车收费"}, "停车收费"),
    ({}, "未命名任务"),
])
def test_folder_task_title_matches_job_before_and_after_source_migration(tmp_path, fields, expected):
    from backend import main
    path = tmp_path / "task-name.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    job_id = "internal-job-99"
    parent = seed(jobs, results, job_id, title="")
    if fields:
        jobs.update(job_id, **fields)
    assert main.enrich_job(jobs.get(job_id))["display_name"] == expected

    def folders(store):
        return store.list_monitored_user_folders(owner="me", principal_id="me", job_owner="me",
            granted_jobs=(), source_job_id=job_id)

    assert folders(jobs)["task_title"] == expected
    account = jobs.upsert_monitored_user_from_audit_result(parent, owner_user_id="me")
    assert folders(jobs)["items"][0]["title"] == expected
    with jobs._connect() as db:
        db.execute("DROP TABLE monitored_topic_sources")
    reopened = JobStore(path)
    [folder] = folders(reopened)["items"]
    assert folder["members"] == [account["id"]] and folder["title"] == expected
    with reopened._connect() as db:
        assert db.execute("SELECT source_job_title FROM monitored_topic_sources").fetchone()[0] == expected


def test_concurrent_retries_and_failed_assignment_roll_back(tmp_path):
    path = tmp_path / "retry.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    parent = seed(jobs, results, "task")
    context = {"source": "comment_user_analysis", "source_comment_id": "comment"}
    def link(store):
        return store.upsert_comment_user_relation(parent_audit_result=parent, relation_context=context,
            analysis_job_id="", owner_user_id="me", topic_title="团购")
    with jobs._connect() as conn:
        conn.execute("""CREATE TRIGGER fail_assignment BEFORE INSERT ON monitored_topic_sources
                    BEGIN SELECT RAISE(ABORT, 'assignment failed'); END;""")
    with pytest.raises(sqlite3.IntegrityError, match="assignment failed"):
        link(jobs)
    assert jobs.list_monitored_users(owner_user_id="me") == []
    with jobs._connect() as conn:
        conn.execute("DROP TRIGGER fail_assignment")
    writers = [jobs, JobStore(path)]
    with ThreadPoolExecutor(2) as pool:
        left, right = list(pool.map(link, writers))
    assert left == right
    with jobs._connect() as conn:
        for table in ["monitored_users", "suspected_related_accounts", "monitored_topic_sources"]:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1


def test_shared_source_membership_respects_revoked_visibility(tmp_path):
    path = tmp_path / "shared.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    result = seed(jobs, results, "shared", owner="other")
    item = jobs.upsert_monitored_user_from_audit_result(result, owner_user_id="me")

    def list_groups(grants):
        return jobs.list_monitored_user_folders(owner="me", principal_id="me", job_owner="me", granted_jobs=grants)["items"]

    assert list_groups(("shared",))[0]["title"] == LONG
    assert list_groups(()) == [{"id": "unknown", "title": "来源待确认", "region": "", "members": [item["id"]]}]


@pytest.mark.parametrize('homepage', [
    {'sec_uid': 'author-page'},
    {'profile_url': 'https://www.douyin.com/user/author-page?from=source'},
])
def test_numeric_author_gains_profile_without_splitting_folders_or_relations(tmp_path, homepage):
    path = tmp_path / 'enrichment.sqlite3'
    jobs, results = JobStore(path), AuditResultStore(path)
    ids = []
    for title, identity in [('A', {'user_id': 54087}), ('B', {'user_id': '54087'}),
                            ('C', {'user_id': '54087', **homepage}),
                            ('D', {'user_id': 54087}), ('E', {'sec_uid': 'author-page'})]:
        result = seed(jobs, results, title, title=title)
        result['author'] = {'nickname': '同名作者', **identity}
        linked = jobs.upsert_comment_user_relation(parent_audit_result=result, analysis_job_id='',
            relation_context={'source': 'comment_user_analysis', 'source_comment_id': 'comment'},
            owner_user_id='me')
        ids.append(linked['monitored_user_id'])
    assert len(set(ids)) == 1
    [account] = jobs.list_monitored_users(owner_user_id='me')
    assert str(account['author']['user_id']) == '54087'
    assert account['profile_url'] == 'https://www.douyin.com/user/author-page'
    assert len(account['suspected_related_accounts']) == 1
    folders = jobs.list_monitored_user_folders(owner='me', principal_id='me', job_owner='me', granted_jobs=())
    assert {f['title']: f['members'] for f in folders['items']} == {t: [ids[0]] for t in 'ABCDE'}


def test_conflicting_profiles_disable_numeric_link_and_scope_by_owner(tmp_path):
    jobs = JobStore(tmp_path / 'conflicts.sqlite3')
    def add(result_id, author, owner='me'):
        return jobs.upsert_monitored_user_from_audit_result(
            dict(id=result_id, platform='dy', author=author), owner_user_id=owner)['id']
    a = add(1, {'user_id': 54087, 'sec_uid': 'profile-a'})
    b = add(2, {'user_id': '54087', 'sec_uid': 'profile-b'})
    sparse = add(3, {'user_id': '54087'})
    assert len({a, b, sparse}) == 3
    assert add(3, {'user_id': '54087'}) == sparse
    assert add(4, {'user_id': '54087', 'sec_uid': 'profile-b'}) == b
    assert add(5, {'user_id': '54087'}, 'other') not in {a, b, sparse}


def test_numeric_public_handle_is_not_an_internal_user_id(tmp_path):
    jobs = JobStore(tmp_path / 'handles.sqlite3')
    def add(result_id, identity):
        return jobs.upsert_monitored_user_from_audit_result(
            dict(id=result_id, platform='dy', author=identity), owner_user_id='me')['id']
    handle = add(1, {'short_user_id': '54087'})
    uid = add(2, {'user_id': 54087})
    assert uid != handle
    assert add(3, {'short_user_id': '54087'}) == handle
    assert add(4, {'user_id': '54087', 'sec_uid': 'profile-a'}) == uid


@pytest.mark.parametrize('legacy_kind', ['short_user_id', 'user_id'])
def test_legacy_number_keys_remain_distinct_from_other_number_types(tmp_path, legacy_kind):
    jobs = JobStore(tmp_path / 'historical-keys.sqlite3')
    def add(result_id, identity):
        return jobs.upsert_monitored_user_from_audit_result(
            dict(id=result_id, platform='dy', author=identity), owner_user_id='me')['id']
    legacy = add(1, {legacy_kind: '54087'})
    with jobs._connect() as conn:
        conn.execute("UPDATE monitored_users SET stable_key='id:54087' WHERE id=?", (legacy,))
    other_kind = 'short_user_id' if legacy_kind == 'user_id' else 'user_id'
    other = add(2, {other_kind: '54087'})
    assert other != legacy
    assert add(3, {legacy_kind: '54087'}) == legacy
    assert add(4, {other_kind: '54087'}) == other


def test_replaying_source_keeps_legacy_folder_member_when_profile_key_belongs_to_alias(tmp_path):
    path = tmp_path / 'old-members.sqlite3'
    jobs, results = JobStore(path), AuditResultStore(path)
    a, b, c = [seed(jobs, results, title, title=title) for title in 'ABC']
    a['author'] = b['author'] = {'user_id': '54087'}
    c['author'] = {'user_id': '12345', 'sec_uid': 'profile-c'}
    def save(result):
        return jobs.upsert_monitored_user_from_audit_result(result, owner_user_id='me')['id']
    original = save(a)
    assert save(b) == original
    alias = save(c)
    with jobs._connect() as db:
        db.execute("UPDATE monitored_users SET author_json=? WHERE id=?",
                   (json.dumps({'user_id': '54087', 'sec_uid': 'profile-c'}), alias))
    assert original != alias
    assert save(a) == original
    a['author'] = {'user_id': '54087', 'sec_uid': 'profile-c'}
    assert save(a) == original
    linked = jobs.upsert_comment_user_relation(analysis_job_id='', owner_user_id='me',
        parent_audit_result=a, relation_context={'source': 'comment_user_analysis', 'source_comment_id': 'comment'})
    assert linked['monitored_user_id'] == original
    groups = jobs.list_monitored_user_folders(owner='me', principal_id='me', job_owner='me', granted_jobs=())
    assert {f['title']:f['members'] for f in groups['items']} == {'A':[original], 'B':[original], 'C':[alias]}
