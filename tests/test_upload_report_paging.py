"""Uploaded report directories use their frozen size, including the 31st item."""
import json

from backend.reporting.sqlite_snapshot import sqlite_snapshot
from test_investigation_creation_conversation import creation_stack
from test_upload_reporting import upload_reporting
from test_upload_report_content import tool_service


def test_existing_report_tools_reach_31st_upload(upload_reporting):
    s = upload_reporting(count=31, failed=0)
    receipt = s.publish()
    with sqlite_snapshot(s.reports.db_path) as (database, database_hash):
        service = tool_service(s, receipt, database, database_hash)
        service.bind_session("paging")
        def call(name, args):
            return json.loads(service.dispatch(name, args, session_id="paging", turn_id=name))
        overview = call("read_report", {})
        assert overview["ok"], overview
        assert overview["data"]["post_directory"]["page_count"] == 4
        assert overview["data"]["account_entry_statistics"]["applicability"] == "not_applicable"
        page = call("list_report_posts", {"page": 4})
        assert page["ok"], page
        card, = page["data"]["post_previews"]
        detail = call("read_posts", {"post_refs": [card["ref"]]})
        assert detail["ok"], detail
        assert s.manifest["assets"][30]["id"] in json.dumps(detail)
        assert not call("list_report_posts", {"page": 5})["ok"]
        for action, extra in (("start", {}), ("continue", {}), ("start", {"limit": 100})):
            comments = call("list_post_comments", {"post_ref": card["ref"], "batch_action": action, **extra})
            assert comments["ok"], comments
            assert comments["content_state"] == "not_applicable"
            assert comments["data"]["total_count"] is None
