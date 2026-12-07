"""One application-wide parameter set; jobs retain their own execution snapshot."""
import json
import sqlite3
from pathlib import Path

from .config import settings
from backend.investigation_creation.contracts import InvestigationTaskParameters


class TaskSettingsConflict(ValueError):
    pass


def default_task_parameters() -> InvestigationTaskParameters:
    """Return the same unsaved defaults used by preview and execution."""
    post_limit = int(settings.investigation_max_posts)
    return InvestigationTaskParameters(
        max_notes=1,
        max_total_notes=min(10, post_limit),
        max_comments=min(1000, max(0, int(settings.m3_comments_per_post))),
        max_items_per_minute=5,
        analyze_limit=1,
        analysis_batch_size=5,
    )


# 本地 23339 实验暂调为每词最多 10 条；实验结束恢复 1。博主主页仍使用单任务总上限。
PICKS_PER_SEARCH_TERM = 10


def effective_parameters(requested):
    requested = InvestigationTaskParameters.model_validate(requested)
    post_limit = int(settings.investigation_max_posts)
    max_total_notes = min(requested.max_total_notes, post_limit)
    return requested.model_copy(update={
        "max_notes": PICKS_PER_SEARCH_TERM,
        "max_total_notes": max_total_notes,
        "max_comments": min(requested.max_comments, settings.m3_comments_per_post) if requested.collect_comments else 0,
        "get_sub_comment": requested.get_sub_comment and requested.collect_comments and requested.max_comments > 0 and settings.m3_comments_per_post > 0,
        # 页面已不显示分析批次和采集并发：批次固定为默认值，并发只取服务端上限内的值，仅为兼容快照保留。
        "max_concurrency": min(requested.max_concurrency, max(1, settings.crawler_max_concurrency)),
        "analysis_batch_size": default_task_parameters().analysis_batch_size,
        # Every collected post is audited. The exact per-task limit is frozen
        # later, after the final keyword count is known.
        "analyze_limit": max_total_notes,
        "auto_analyze": True,
    })


def requested_parameters_within_current_limit(requested):
    """Normalize persisted settings when a deployment lowers its live cap."""
    requested = InvestigationTaskParameters.model_validate(requested)
    post_limit = int(settings.investigation_max_posts)
    return requested.model_copy(update={
        "max_notes": PICKS_PER_SEARCH_TERM,
        "max_total_notes": min(requested.max_total_notes, post_limit),
        "analyze_limit": min(requested.analyze_limit, post_limit),
    })


class TaskSettingsStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or settings.data_dir / "audit_index.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS task_settings (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, parameters TEXT NOT NULL)")

    def get(self, connection=None):
        if connection is None:
            with sqlite3.connect(self.db_path) as owned:
                return self.get(owned)
        row = connection.execute("SELECT revision, parameters FROM task_settings WHERE id=1").fetchone()
        parameters = (
            json.loads(row[1])
            if row
            else default_task_parameters().model_dump(mode="json")
        )
        parameters = requested_parameters_within_current_limit(parameters)
        return {"revision": int(row[0]) if row else 0,
                "parameters": parameters.model_dump(mode="json")}

    def save(self, parameters, expected_revision):
        parameters = requested_parameters_within_current_limit(parameters).model_dump(mode="json")
        with sqlite3.connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self.get(connection)
            if current["revision"] != expected_revision:
                raise TaskSettingsConflict("统一设置已被修改，请刷新后重试。")
            revision = current["revision"] + 1
            connection.execute("INSERT INTO task_settings VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,parameters=excluded.parameters",
                               (revision, json.dumps(parameters, ensure_ascii=False)))
        return {"revision": revision, "parameters": parameters}
