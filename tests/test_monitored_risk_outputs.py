import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.audit_agent.ingestion import AuditResultStore


NOW = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
AUTHOR = {"sec_uid": "sec-A", "user_unique_id": "public-A", "nickname": "same"}
ACCOUNT = {"platform": "dy", "sec_uid": "sec-A", "public_douyin_id": "public-A", "author": AUTHOR}


@pytest.fixture
def store(tmp_path):
    results = AuditResultStore(tmp_path / "risks.sqlite3")
    with results._connect() as db:
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, owner_user_id TEXT, archived INTEGER)")
        db.executemany("INSERT INTO jobs VALUES(?,?,?)", [
            ("source", "me", 0), ("other", "me", 0), ("shared", "colleague", 0),
            ("private", "colleague", 0), ("archived", "me", 1),
        ])
    return results


def add(store, name, *, age=timedelta(), job="other", author=AUTHOR, platform="dy",
        level="high", decision="reject", timestamp=None):
    when = timestamp or (NOW - age).isoformat()
    with store._connect() as db:
        return db.execute(
            """INSERT INTO audit_results(job_id, platform, content_key, author_json, author_key,
                    risk_level, decision, result_json, analyzed_at, updated_at, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)""",
            (job, platform, name, json.dumps(author), store._author_key(author),
             level, decision, when, when, when),
        ).lastrowid


def read(store, account=ACCOUNT, **page):
    return store.list_monitored_risk_outputs(account, owner_user_id="me", granted_job_ids=("shared",),
                                             as_of=NOW, **page)


def test_example_history_preview_and_pagination(store):
    ids = []
    for age, count in [(10, 2), (60, 3), (200, 4), (400, 5)]:
        batch = [add(store, f"{age}-{i}", age=timedelta(days=age)) for i in range(count)]
        if age < 365:
            ids.extend(reversed(batch))
    preview = read(store, limit=3)
    assert (preview["recent_count"], preview["total"]) == (2, 9)
    assert preview["latest_risk"]["id"] == ids[0]
    assert [x["id"] for x in preview["items"]] == ids[:3]
    assert [x["id"] for x in read(store, offset=3)["items"]] == ids[3:]
    assert read(store, offset=15)["latest_risk"]["id"] == ids[0]
    assert read(store, offset=15)["items"] == []
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM audit_results").fetchone()[0] == 14


def test_inclusive_boundaries_and_timestamp_fallback(store):
    for days in (30, 365):
        add(store, f"edge-{days}", age=timedelta(days=days))
        add(store, f"outside-{days}", age=timedelta(days=days, seconds=1))
    add(store, "future", age=timedelta(seconds=-1))
    add(store, "invalid", timestamp="not-a-date")
    add(store, "fallback", timestamp=NOW.astimezone().replace(tzinfo=None).isoformat())
    with store._connect() as db:
        db.execute("UPDATE audit_results SET analyzed_at='', updated_at='' WHERE content_key='fallback'")
    page = read(store)
    assert page["recent_count"] == 2
    assert [x["content_key"] for x in page["items"]] == ["fallback", "edge-30", "outside-30", "edge-365"]
    assert page["latest_risk"]["created_at"]


def test_identity_scope_risk_and_review_counts(store):
    source = add(store, "source", job="source", author={})
    add(store, "shared", job="shared", author={"short_user_id": "public-a"}, level="中危")
    add(store, "pass", decision="pass")
    add(store, "pending-safe", decision="review", level="unknown")
    for job in ("archived", "private"):
        add(store, job, job=job)
    add(store, "nickname", author={"nickname": "same"})
    add(store, "different-platform", platform="xhs")
    add(store, "cross-job", author={"sec_uid": "sec-A", "user_unique_id": "changed"})
    account = {**ACCOUNT, "source_audit_result_id": source}
    result = read(store, account)
    assert (result["total"], result["recent_count"], result["high_risk_count"],
            result["medium_risk_count"], result["pending_review_count"]) == (3, 3, 2, 1, 1)
    assert {x["content_key"] for x in result["items"]} == {"source", "shared", "cross-job"}
    add(store, "reused-handle", author={**AUTHOR, "sec_uid": "sec-B"})
    assert {x["content_key"] for x in read(store, account)["items"]} == {"source", "cross-job"}
    assert read(store, {**account, "sec_uid": "", "author": {}})["total"] == 1


def test_no_1000_row_truncation_or_missing_recent_label(store):
    expected = add(store, "older", age=timedelta(days=60))
    with store._connect() as db:
        db.executemany("""INSERT INTO audit_results(job_id, platform, content_key, author_json,
                          risk_level, decision, result_json, analyzed_at, updated_at, created_at)
                          VALUES('other','dy',?, '{"sec_uid":"unrelated"}', 'high','reject','{}', ?, ?, ?)""",
                       [(str(i), *(NOW.isoformat(),) * 3) for i in range(1001)])
    result = read(store)
    assert result["recent_count"] == 0 and result["latest_risk"] is None
    assert [x["id"] for x in result["items"]] == [expected]


def test_legacy_source_visibility_and_unusable_ids(store):
    source = add(store, "private-source", job="private", author={})
    add(store, "missing-id", author={"sec_uid": "undefined", "user_unique_id": "0"})
    missing = {"platform": "dy", "sec_uid": "undefined", "public_douyin_id": "0",
               "source_audit_result_id": source, "author": {"nickname": "same"}}
    assert read(store, missing)["total"] == 0
    invalid_json_source = add(store, "only-source", author={})
    with store._connect() as db:
        db.execute("UPDATE audit_results SET author_json = 'malformed' WHERE id = ?", (invalid_json_source,))
    assert [item["id"] for item in read(store, {**missing, "source_audit_result_id": invalid_json_source})["items"]] == [invalid_json_source]


def test_non_douyin_result_requires_same_platform_and_stable_id(store):
    author = {"user_id": "123", "nickname": "same"}
    result = add(store, "xhs", author=author, platform="xhs")
    add(store, "other-xhs", author={"user_id": "321", "nickname": "same"}, platform="xhs")
    add(store, "other-platform-id", author=author, platform="ks")
    assert [item["id"] for item in read(store, {"platform": "xhs", "author": author})["items"]] == [result]


def test_placeholder_sec_uid_does_not_conflict_with_a_known_public_handle(store):
    known = add(store, "known-author")
    legacy = add(store, "legacy-author", author={"sec_uid": "NULL", "short_user_id": "public-a"})
    assert {item["id"] for item in read(store)["items"]} == {known, legacy}


def test_numeric_account_and_upgraded_profile_read_the_same_visible_history(store):
    numeric = {"user_id": "54087"}
    upgraded = {**numeric, "profile_url": "https://www.douyin.com/user/author-A?from=search"}
    a = add(store, "a", job="source", author=numeric)
    b = add(store, "b", author={"user_id": 54087})
    c = add(store, "c", job="shared", author=upgraded)
    earlier = add(store, "earlier", age=timedelta(days=75), author={"sec_uid": "author-A"})
    add(store, "private-conflict", job="private", author={**numeric, "sec_uid": "another"})
    add(store, "archived", job="archived", author=upgraded)
    add(store, "outside", age=timedelta(days=366), author=numeric)
    for account in [
        {"platform": "dy", "author": numeric, "source_audit_result_id": b},
        {"platform": "dy", "author": upgraded, "source_audit_result_id": c},
        {"platform": "dy", "sec_uid": "author-A"},
    ]:
        data = read(store, account)
        assert {item["id"] for item in data["items"]} == {a, b, c, earlier}
        assert (data["recent_count"], data["total"]) == (3, 4)


def test_conflicting_profile_disables_numeric_and_public_bridges(store):
    numeric = {"user_id": "54087"}
    shared_handle = {"user_unique_id": "reused"}
    first = add(store, "profile-a", author={**numeric, "sec_uid": "author-A", **shared_handle})
    add(store, "profile-b", author={**numeric, "profile_url": "https://www.douyin.com/user/author-B"})
    sparse = add(store, "numeric-only", author=numeric)
    add(store, "weak-only", author=shared_handle)
    assert [item["id"] for item in read(store, {"platform": "dy", "author": numeric,
        "public_douyin_id": "reused", "source_audit_result_id": sparse})["items"]] == [sparse]
    assert [item["id"] for item in read(store, {"platform": "dy", "author": numeric,
        "sec_uid": "author-A", "public_douyin_id": "reused"})["items"]] == [first]


@pytest.mark.parametrize("bad", ["000", "NULL", 0, True, 1.1, "1x", "５４０８７"])
def test_invalid_numbers_do_not_link_sources(store, bad):
    author = {"user_id": bad, "nickname": "same"}
    exact = add(store, "exact", author=author)
    add(store, "other", author=author)
    result = read(store, {"platform": "dy", "author": author, "source_audit_result_id": exact})
    assert [item["id"] for item in result["items"]] == [exact]


def test_public_handle_does_not_override_conflicting_numeric_evidence(store):
    account = {"platform": "dy", "author": {"user_id": "111"}, "public_douyin_id": "handle"}
    own = add(store, "own", author={"user_id": "111"})
    add(store, "other-account", author={"user_id": "222", "sec_uid": "other-profile"})
    add(store, "other-handle", author={"short_user_id": "handle", "sec_uid": "other-profile"})
    assert [item["id"] for item in read(store, account)["items"]] == [own]


def test_malformed_stored_identity_fields_are_not_evidence(store):
    for i, bad in enumerate([True, False, ["123"], {"user_id": "123"}]):
        add(store, str(i), author={"user_id": bad, "sec_uid": bad, "short_user_id": bad})
    add(store, "non-object", author={})
    with store._connect() as db:
        db.execute("UPDATE audit_results SET author_json='true' WHERE content_key='non-object'")
    assert read(store, {"platform": "dy", "author": {"user_id": "1"}, "public_douyin_id": "1"})["total"] == 0
    expected = add(store, "official-url", author={"sec_uid": {"invalid": True},
        "profile_url": "https://www.douyin.com/user/valid"})
    assert [item["id"] for item in read(store, {"platform": "dy", "sec_uid": "valid"})["items"]] == [expected]


def test_confirmed_topic_sources_survive_a_later_numeric_conflict(tmp_path):
    from backend.audit_agent.job_store import JobStore

    path = tmp_path / "sources.sqlite3"
    jobs, results = JobStore(path), AuditResultStore(path)
    numeric = {"user_id": "54087"}
    strong = {"sec_uid": "author-A"}
    account_ids = []
    for title, author in (("A", numeric), ("B", {**numeric, **strong}), ("C", strong)):
        jobs.create(job_id=title, display_name=title, owner_user_id="me", platform="dy")
        source_id = add(results, title, job=title, author=author)
        account = jobs.upsert_monitored_user_from_audit_result(
            {"id": source_id, "job_id": title, "platform": "dy", "author": author}, owner_user_id="me")
        account_ids.append(account["id"])
    assert len(set(account_ids)) == 1

    jobs.create(job_id="later", owner_user_id="me", platform="dy")
    add(results, "other-profile", job="later", author={**numeric, "sec_uid": "author-B"})
    add(results, "unattributed", job="later", author=numeric)
    jobs.create(job_id="private", owner_user_id="colleague", platform="dy")
    add(results, "invisible", job="private", author=strong)
    expected = {"A", "B", "C"}
    data = read(results, account)
    assert (data["recent_count"], data["total"]) == (3, 3)
    assert {row["content_key"] for row in data["items"]} == expected
    jobs.archive("A")
    assert {row["content_key"] for row in read(results, account)["items"]} == {"B", "C"}


def test_empty_profile_urls_skip_legacy_url_parsing(store, monkeypatch):
    from backend.audit_agent import monitored_risk
    with store._connect() as db:
        db.executemany(
            """INSERT INTO audit_results(job_id, platform, content_key, author_json, result_json, analyzed_at, created_at, updated_at)
               VALUES ('other','dy',?,?,'{}',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            [(str(i), '{"profile_url":"","url":"https://example.com/post"}') for i in range(1000)])
    valid = add(store, "official", author={"profile_url": "  https://WWW.DOUYIN.COM/user/author-A "})
    parsed = []
    parse = monitored_risk._stored_profile_id

    def record(raw):
        parsed.append(raw)
        return parse(raw)

    monkeypatch.setattr(monitored_risk, "_stored_profile_id", record)
    assert [row["id"] for row in read(store, {"platform": "dy", "sec_uid": "author-A"})["items"]] == [valid]
    assert parsed and all("WWW.DOUYIN.COM" in value for value in parsed)
