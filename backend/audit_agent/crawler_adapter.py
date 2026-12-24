from __future__ import annotations

import base64
import hashlib
from contextlib import ExitStack
from functools import wraps
from datetime import datetime, timezone
from uuid import uuid4
import json
import os
import shutil
import signal
import subprocess
import sys
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, sleep
from typing import Callable

from .config import settings
from .crawler_browser import account_browser_env, account_profile_owns_auth, scheduler_env, crawler_network_env
from .crawler_child_outputs import ChildOutputSpool

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
SUPPORTED_PLATFORMS = ("xhs", "dy", "ks")
PLATFORM_DATA_DIRS = {
    "xhs": "xhs",
    "dy": "douyin",
    "ks": "kuaishou",
}
ACCOUNT_AUTH_STATE_ENV = "MEDIACRAWLER_ACCOUNT_AUTH_STATE_B64"
ACCOUNT_AUTH_INVALID_MARKER = "ACCOUNT_AUTH_INVALID"
# Bounded terminal publication after a risk notification, not a new request,
# resource-wait budget, or lease extension. Cancellation/fencing still wins.
_VERIFICATION_DRAIN_GRACE_SECONDS = 15.0


class _CrawlerAttemptDiagnostics:
    """Best-effort private records; never participate in execution decisions."""
    def __init__(self, root):
        self.root = Path(root)
        self.directory = None
        self.phase = "setup"
        self.process = self.read_operation = self.route = None
        self.record = {"version": 1, "started_at": datetime.now(timezone.utc).isoformat(), "exceptions": []}

    def log_paths(self):
        paths = tuple(self.root / name for name in
                      ("mediacrawler_stdout.log", "mediacrawler_stderr.log"))
        try:
            directory = self.root / "crawler_attempts" / uuid4().hex
            directory.mkdir(parents=True, mode=0o700)
            self.directory = directory
            self.record["attempt_id"] = directory.name
            # Crash recovery evidence: preserve the preceding root logs before
            # the unchanged business writer opens them with truncation.
            self._archive_logs(prefix="previous_")
        except Exception:
            self.directory = None
        return paths

    def _archive_logs(self, *, prefix=""):
        for name in ("mediacrawler_stdout.log", "mediacrawler_stderr.log"):
            try:
                source = self.root / name
                if source.is_file():
                    shutil.copyfile(source, self.directory / (prefix + name))
            except Exception as error:
                self.record.setdefault("archive_errors", []).append({
                    "file": prefix + name, "type": type(error).__name__})

    def error(self, error, role):
        try:
            frames = []
            tb = error.__traceback__
            while tb is not None:
                frames.append({"file": tb.tb_frame.f_code.co_filename,
                               "line": tb.tb_lineno, "function": tb.tb_frame.f_code.co_name})
                tb = tb.tb_next
            entry = {"role": role, "phase": self.phase,
                     "type": type(error).__name__, "frames": frames}
            if type(getattr(error, 'errno', None)) is int:
                entry['errno'] = error.errno
            cause = error.__cause__
            if cause is not None:
                entry['cause'] = {'type': type(cause).__name__}
                if type(getattr(cause, 'errno', None)) is int:
                    entry['cause']['errno'] = cause.errno
            self.record["exceptions"].append(entry)
        except Exception:
            pass

    def finish(self):
        if self.directory is None:
            return
        try:
            # The wrapped call has exited its log-file context. Copies never
            # replace or alias paths consumed by CreatorPageReceipts/adapters.
            self._archive_logs()
            record = dict(self.record, phase=self.phase,
                          returncode=getattr(self.process, "returncode", None))
            candidate = getattr(self.read_operation, "_candidate", None)
            record["read_receipt"] = ({key: candidate.get(key) for key in
                ("status", "kind", "scope", "code", "cleanup_complete", "effect")}
                if isinstance(candidate, dict) else None)
            if record["read_receipt"] is not None:
                code = record["read_receipt"].get("code")
                if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                    record["read_receipt"]["code"] = "UNCLASSIFIED"
            record["read_drained"] = bool(getattr(self.read_operation, "_drained", False))
            record["route"] = {"child_active": bool(getattr(self.route, "child_active", False)),
                "account_risk_recorded": bool(getattr(self.route, "account_risk_recorded", False)),
                "has_route_error": bool(getattr(self.route, "route_error", None))}
            markers = ("REQUEST_SCHEDULER_WAIT_EXCEEDED", "PLATFORM_RATE_LIMITED",
                       "ACCOUNT_VERIFY", "ACCOUNT_AUTH_INVALID", "COLLECTION_INCOMPLETE",
                       "SUPPLEMENT_DEFERRED", "SCHEDULER_DATABASE_BUSY", "Traceback (most recent call last)")
            found = set()
            stderr = self.root / "mediacrawler_stderr.log"
            if stderr.is_file():
                with stderr.open(errors="replace") as source:
                    for line in source:
                        found.update(marker for marker in markers if marker in line)
            record["stderr_markers"] = sorted(found)
            temporary = self.directory / "diagnostic.tmp"
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                           "w", encoding="utf-8") as output:
                json.dump(record, output, ensure_ascii=False, indent=2)
            temporary.replace(self.directory / "diagnostic.json")
        except Exception:
            pass


def _record_crawler_attempt(function):
    @wraps(function)
    def wrapped(self, command, save_root, platform, *args, **kwargs):
        diagnostic = _CrawlerAttemptDiagnostics(save_root)
        try:
            return function(self, command, save_root, platform, *args,
                            _attempt_diagnostics=diagnostic, **kwargs)
        except BaseException as error:
            if diagnostic.directory is not None:
                try:
                    error.crawler_attempt_id = diagnostic.directory.name
                except Exception:
                    pass
            diagnostic.error(error, "propagated")
            seen = {id(error)}
            context = error.__cause__ or error.__context__
            while context is not None and id(context) not in seen and len(seen) < 16:
                seen.add(id(context))
                diagnostic.error(context, "exception_context")
                context = context.__cause__ or context.__context__
            raise
        finally:
            diagnostic.finish()
    return wrapped


class CrawlerAuthenticationError(RuntimeError):
    pass


class CrawlerVerificationError(RuntimeError):
    pass


class CrawlerCollectionIncompleteError(RuntimeError):
    """A required content stage failed; retain outputs without rotating accounts."""


class CrawlerBrowserInitializationError(CrawlerCollectionIncompleteError):
    """Browser startup failed; keep the current keyword pending and account intact."""

    def __init__(self):
        super().__init__("crawler_browser_initialization_failed: 浏览器初始化失败，本次采集未完成；可稍后继续采集，已完成结果保留")


class CrawlerMediaDownloadError(CrawlerCollectionIncompleteError):
    """A recorded media failure, isolated before a complete detail is published."""


def collection_incomplete_error(save_root: Path, platform: str) -> CrawlerCollectionIncompleteError:
    status_dir = save_root / PLATFORM_DATA_DIRS[platform] / "collection_status"
    # Private output handoff prefixes records with the run ID to prevent collisions.
    for path in sorted(status_dir.glob("*media-*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("stage") == "media" and record.get("status") == "failed" and record.get("reason") in {
            "media_download_failed", "incomplete_images", "missing_video_url",
        }:
            return CrawlerMediaDownloadError("crawler_media_download_failed: 媒体下载未完成，失败记录已保留")
    return CrawlerCollectionIncompleteError(
        "采集未完成：详情、媒体或分页处理失败；已成功内容保留，请查看采集目录 douyin/collection_status 中的失败记录"
    )


def is_media_download_timeout(log_text: str) -> bool:
    """Recognize the known MediaCrawler timeout escape only at the media boundary."""
    return (
        "_download_media_with_retry" in log_text
        and "get_aweme_media" in log_text
        and "operation='media'" in log_text
        and "persistent_request_gate.py" in log_text
        and re.search(r"(?:^|\n)TimeoutError\s*$", log_text) is not None
    )


@dataclass
class CrawlOutput:
    platform: str
    contents: list[dict]
    comments: list[dict]
    output_dir: Path
    creators: list[dict] = field(default_factory=list)
    command: list[str] = field(default_factory=list)
    continuation: dict | None = None
    creator_page: dict | None = None


ProgressCallback = Callable[[int, int], None]
ContentCallback = Callable[[list[dict], list[dict]], bool | None]
StopChecker = Callable[[], bool]
StartedCallback = Callable[[], None]
CheckpointCallback = Callable[[str, int], None]

CHECKPOINT_PATTERNS = {
    "dy": r"search douyin keyword: (.*?), page: (\d+)",
}


def latest_search_checkpoint(log_text: str, platform: str) -> tuple[str, int] | None:
    pattern = CHECKPOINT_PATTERNS.get(platform)
    if not pattern:
        return None
    matches = re.findall(pattern, log_text)
    if not matches:
        return None
    keyword, page = matches[-1]
    return keyword.strip(), int(page)


class CrawlerRateLimitError(RuntimeError):
    """Shared platform cooldown; do not mark an account expired or rotate it."""


class CreatorPageReceipts:
    """Advance contiguous listing pages only after every delivered ID is in the task DB."""

    def __init__(self, save_root: Path, cursor: str, committed_ids: set[str],
                 commit_page: Callable[[str, bool], None]):
        self.path = save_root / "mediacrawler_stdout.log"
        self.cursor = cursor
        self.committed_ids = committed_ids
        self.commit_page = commit_page
        self.offset = 0
        self.exhausted = False

    def advance(self) -> None:
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    return
                if line.startswith(b"CREATOR_PAGE_DELIVERED "):
                    page = json.loads(line.split(b" ", 1)[1])
                    if page["cursor"] != self.cursor:
                        raise CrawlerCollectionIncompleteError("主页分页断点顺序不一致")
                    if not self.committed_ids.issuperset(page["ids"]):
                        return  # The spool may deliver the last content row on its next poll.
                    self.commit_page(page["next"], page["exhausted"])
                    self.cursor = page["next"]
                    self.exhausted = page["exhausted"]
                self.offset = stream.tell()


class MediaCrawlerAdapter:
    def __init__(self, media_crawler_dir: Path | None = None, account_store=None):
        self.media_crawler_dir = media_crawler_dir or settings.media_crawler_dir
        self.account_store = account_store

    def _account_pacing(self, account_id: str, max_items_per_minute: int) -> tuple[int, list[str]]:
        """Per-account crawler limits; slow mode divides the rates and stretches the interval."""
        if not account_id:
            return max_items_per_minute, []
        from .crawler_account_store import account_in_slow_mode, crawler_account_store
        account = (self.account_store or crawler_account_store).get(account_id)
        factor = settings.crawler_slow_factor if account and account_in_slow_mode(account) else 1
        requests_per_minute = max(1, settings.crawler_account_requests_per_minute // factor)
        min_interval = settings.crawler_account_min_interval * factor
        return max(1, int(max_items_per_minute) // factor), [
            "--account_requests_per_minute", str(requests_per_minute),
            "--account_min_interval", str(min_interval),
        ]

    def run_search(
        self,
        platform: str,
        keyword: str,
        start_page: int,
        max_notes: int,
        max_comments: int,
        max_concurrency: int,
        max_items_per_minute: int,
        get_sub_comment: bool,
        save_root: Path,
        search_sort: str = "general",
        progress_callback: ProgressCallback | None = None,
        content_callback: ContentCallback | None = None,
        stream_items: bool = False,
        stop_checker: StopChecker | None = None,
        auth_state: dict | None = None,
        started_callback: StartedCallback | None = None,
        checkpoint_callback: CheckpointCallback | None = None,
        skip_content_ids_file: Path | None = None,
        reusable_content_db: Path | None = None,
        current_task_id: str = "",
        resume_keyword: str = "",
        resume_page: int | None = None,
        account_id: str = "",
        collect_comments: bool = True,
        collect_media: bool = True,
        max_total_notes: int | None = None,
        query_correct_type: int | None = None,
        fetch_author_profile: bool = False,
        skip_profile_verify_regex: str = "",
        route_context=None,
        geographic_continuation: dict | None = None,
    ) -> CrawlOutput:
        self._validate_platform(platform)
        max_items_per_minute, account_pacing = self._account_pacing(account_id, max_items_per_minute)
        effective_max_comments = max_comments if collect_comments else 0
        terms = list(
            dict.fromkeys(term.strip() for term in keyword.split(",") if term.strip())
        )
        if not terms:
            raise ValueError("at least one search keyword is required")
        if geographic_continuation is not None and (platform != 'dy' or len(terms) != 1):
            raise ValueError('geographic continuation requires one Douyin keyword')
        total_limit = min(
            max_notes * len(terms),
            max_total_notes if max_total_notes is not None else max_notes * len(terms),
        )
        existing = self._load_platform_output(save_root, platform)
        known_ids = {
            identity
            for item in existing.contents
            if (identity := self._content_identity(item, platform))
        }
        streamed_ids = set(known_ids)
        completed_media_items: dict[str, dict] = {}
        collected_by_term: dict[str, int] = {}
        for item in existing.contents:
            identity = self._content_identity(item, platform)
            source_term = str(item.get("source_keyword") or "").strip()
            if identity and source_term:
                collected_by_term[source_term] = collected_by_term.get(source_term, 0) + 1

        if resume_keyword in terms:
            terms = terms[terms.index(resume_keyword) :]

        last_command: list[str] = []
        output = existing
        crawler_started = False
        for term in terms:
            remaining_total = total_limit - len(known_ids)
            existing_for_term = collected_by_term.get(term, 0)
            remaining_for_term = max_notes - existing_for_term
            new_capacity = min(remaining_total, remaining_for_term)
            if new_capacity <= 0 and geographic_continuation is None:
                continue
            if stop_checker and stop_checker():
                break

            # Douyin initializes its per-keyword result list with completed
            # rows from the reusable task database, so its CLI value is an
            # absolute target. Other enabled platforms do not restore that
            # count and must receive only the remaining new-item capacity.
            term_target = existing_for_term + new_capacity
            crawler_restores_term_count = bool(
                platform == "dy" and reusable_content_db and current_task_id
            )
            command_limit = (
                term_target if crawler_restores_term_count else new_capacity
            )
            if geographic_continuation is not None:
                # The persisted batch owns its original limit. Re-publishing a
                # completed batch must not turn partial output into a new limit.
                command_limit = max_notes

            command = [
                *self._base_command(platform),
                "--platform",
                platform,
                "--lt",
                "cookie" if auth_state else "qrcode",
                "--type",
                "search",
                "--keywords",
                term,
                "--start",
                str(start_page),
                "--crawler_max_notes_count",
                str(command_limit),
                "--max_comments_count_singlenotes",
                str(effective_max_comments),
                "--max_concurrency_num",
                str(max_concurrency),
                "--crawler_max_items_per_minute",
                str(max_items_per_minute),
                "--crawler_sleep_sec",
                str(settings.crawler_sleep_seconds),
                "--get_comment",
                "true" if collect_comments else "false",
                "--get_sub_comment",
                "true" if collect_comments and get_sub_comment else "false",
                "--get_media",
                "true" if collect_media else "false",
                "--stream_items",
                "true" if stream_items else "false",
                "--save_data_option",
                "jsonl",
                "--save_data_path",
                str(save_root),
            ]
            if platform == "dy":
                command.extend(["--dy_search_sort", search_sort])
            if fetch_author_profile:
                # 搜索结果里的 author 粉丝数恒为 0 且没有签名，只有初筛候选需要这一轮补充请求
                command.extend(["--dy_fetch_author_profile", "true"])
                if skip_profile_verify_regex:
                    # 官方/机构号在初筛里直接丢弃，不必为它们多发一次资料请求
                    command.extend(["--dy_skip_profile_verify_regex", skip_profile_verify_regex])
            command.extend(account_pacing)
            if geographic_continuation is not None:
                command.extend(['--dy_geographic_continuation', json.dumps(geographic_continuation)])
            if skip_content_ids_file:
                command.extend(["--skip_aweme_ids_file", str(skip_content_ids_file)])
            if reusable_content_db:
                command.extend(["--reusable_content_db", str(reusable_content_db)])
            if current_task_id:
                command.extend(["--current_task_id", current_task_id])
            if query_correct_type is not None:
                command.extend(["--dy_query_correct_type", str(int(query_correct_type))])
            if term == resume_keyword and resume_page is not None:
                command.extend(
                    ["--resume_keyword", resume_keyword, "--resume_page", str(resume_page)]
                )

            def relay_content(contents: list[dict], comments: list[dict]) -> bool | None:
                if content_callback is None:
                    return
                new_contents = []
                for item in contents:
                    identity = self._content_identity(item, platform)
                    if not identity or identity in streamed_ids:
                        continue
                    new_contents.append(item)
                if new_contents:
                    accepted = content_callback(new_contents, comments)
                    if accepted is not False:
                        streamed_ids.update(self._content_identity(item, platform) for item in new_contents)
                    return accepted

            def relay_progress(_current: int, _target: int) -> None:
                if progress_callback is None:
                    return
                current_total = self._latest_content_count(save_root, platform)
                progress_callback(min(current_total, total_limit), total_limit)

            output = self._run_command(
                command=command,
                save_root=save_root,
                platform=platform,
                max_notes=command_limit,
                progress_callback=relay_progress if progress_callback else None,
                content_callback=relay_content if content_callback else None,
                stop_checker=stop_checker,
                auth_state=auth_state,
                started_callback=(
                    started_callback if not crawler_started else None
                ),
                checkpoint_callback=checkpoint_callback,
                account_id=account_id, route_context=route_context,
            )
            crawler_started = True
            last_command = command
            completed_media_items.update({self._content_identity(item, platform): item
                for item in output.contents if hasattr(item, "media_handoff")})
            output = self._load_platform_output(save_root, platform)
            # Reloading accumulated search rows must not discard the current
            # command's parent-held readiness evidence for final delivery.
            output.contents = [completed_media_items[self._content_identity(item, platform)]
                if completed_media_items.get(self._content_identity(item, platform)) == item else item
                for item in output.contents]
            known_ids = {
                identity
                for item in output.contents
                if (identity := self._content_identity(item, platform))
            }
            collected_by_term[term] = sum(
                1
                for item in output.contents
                if str(item.get("source_keyword") or "").strip() == term
                and self._content_identity(item, platform)
            )
            if progress_callback:
                progress_callback(min(len(known_ids), total_limit), total_limit)
            if len(known_ids) >= total_limit:
                break

        output.command = last_command
        if geographic_continuation is not None:
            from .geographic_capture_state import read_continuation_receipt
            output.continuation = read_continuation_receipt(save_root, geographic_continuation)
            if output.continuation['count'] != len(output.contents):
                raise CrawlerCollectionIncompleteError('geographic capture receipt count mismatch')
        return output

    def run_creator(
        self,
        platform: str,
        creator_id: str,
        max_notes: int,
        max_comments: int,
        max_concurrency: int,
        max_items_per_minute: int,
        get_sub_comment: bool,
        save_root: Path,
        progress_callback: ProgressCallback | None = None,
        content_callback: ContentCallback | None = None,
        stream_items: bool = False,
        stop_checker: StopChecker | None = None,
        auth_state: dict | None = None,
        started_callback: StartedCallback | None = None,
        checkpoint_callback: CheckpointCallback | None = None,
        account_id: str = "",
        collect_comments: bool = True,
        collect_media: bool = True,
        route_context=None,
        committed_ids: set[str] | None = None,
        resume_cursor: str = "",
        commit_page: Callable[[str, bool], None] | None = None,
    ) -> CrawlOutput:
        self._validate_platform(platform)
        from .crawler_read_operation import current_read_operation
        operation = current_read_operation()
        page_read = operation is not None and operation.identity.phase == "creator"
        if operation is not None and not page_read:
            raise ValueError("creator requires its own READ identity")
        if page_read and (platform != "dy" or stream_items or content_callback is not None
                          or committed_ids is not None or commit_page is not None
                          or collect_comments or collect_media):
            raise ValueError("creator page READ cannot deliver or collect details")
        max_items_per_minute, account_pacing = self._account_pacing(account_id, max_items_per_minute)
        effective_max_comments = max_comments if collect_comments else 0
        command = [
            *self._base_command(platform),
            "--platform",
            platform,
            "--lt",
            "cookie" if auth_state else "qrcode",
            "--type",
            "creator",
            "--creator_id",
            creator_id,
            "--crawler_max_notes_count",
            str(max_notes),
            "--max_comments_count_singlenotes",
            str(effective_max_comments),
            "--max_concurrency_num",
            str(max_concurrency),
            "--crawler_max_items_per_minute",
            str(max_items_per_minute),
            "--crawler_sleep_sec",
            str(settings.crawler_sleep_seconds),
            "--get_comment",
            "true" if collect_comments else "false",
            "--get_sub_comment",
            "true" if collect_comments and get_sub_comment else "false",
            "--get_media",
            "true" if collect_media else "false",
            "--stream_items",
            "true" if stream_items else "false",
            "--save_data_option",
            "jsonl",
            "--save_data_path",
            str(save_root),
            *account_pacing,
        ]
        with ExitStack() as inputs:
            receipts = None
            if page_read:
                command.extend(["--dy_creator_resume_cursor", resume_cursor])
            if committed_ids is not None:
                if platform != "dy" or not stream_items or content_callback is None or commit_page is None:
                    raise ValueError("creator resume requires a managed Douyin streaming task")
                target = len(committed_ids) + max_notes
                skip_file = inputs.enter_context(tempfile.NamedTemporaryFile(mode="w", encoding="utf-8"))
                skip_file.write("\n".join(sorted(committed_ids)))
                skip_file.flush()
                command.extend(["--skip_aweme_ids_file", str(Path(skip_file.name).resolve()),
                                "--dy_creator_resume_cursor", resume_cursor])
                receipts = CreatorPageReceipts(save_root, resume_cursor, committed_ids, commit_page)

                def deliver(contents: list[dict], comments: list[dict]) -> bool | None:
                    accepted = content_callback(contents, comments)
                    if accepted is not False:
                        receipts.advance()
                    return accepted

            output = self._run_command(
                command=command,
                save_root=save_root,
                platform=platform,
                max_notes=max_notes,
                progress_callback=progress_callback,
                content_callback=deliver if receipts else content_callback,
                stop_checker=stop_checker,
                auth_state=auth_state,
                started_callback=started_callback,
                checkpoint_callback=checkpoint_callback,
                account_id=account_id, route_context=route_context,
            )
            if page_read:
                pages = list((save_root / "douyin" / "collection_status").glob("*creator-page.json"))
                if len(pages) != 1 or pages[0].is_symlink() or output.contents or output.comments:
                    raise CrawlerCollectionIncompleteError("主页列表读取回执缺失或包含非列表数据")
                from urllib.parse import urlsplit
                target = urlsplit(creator_id).path.rstrip("/").rsplit("/", 1)[-1] if "://" in creator_id else creator_id
                output.creator_page = self.validate_creator_page(
                    json.loads(pages[0].read_text(encoding="utf-8")), target, resume_cursor)
            if receipts and len(committed_ids) < target and not receipts.exhausted and not (stop_checker and stop_checker()):
                raise CrawlerCollectionIncompleteError("主页未读完且新作品未全部入库，已保存断点")
            return output

    @staticmethod
    def validate_creator_page(page, creator_id, cursor):
        """Check a complete listing snapshot before delivery or durable replay."""
        if (not isinstance(page, dict)
                or set(page) != {"version", "creator_id", "cursor", "next_cursor", "exhausted", "ids"}
                or type(page["version"]) is not int or page["version"] != 1
                or page["creator_id"] != creator_id or page["cursor"] != cursor
                or type(page["exhausted"]) is not bool
                or not isinstance(page["next_cursor"], str)
                or len(page["next_cursor"]) > 512
                or not isinstance(page["ids"], list)
                or any(not isinstance(key, str) or not key.isascii() or not key.isdigit()
                       or len(key) > 128 for key in page["ids"])
                or len(page["ids"]) != len(set(page["ids"]))
                or (page["exhausted"] and page["next_cursor"] != "")
                or (not page["exhausted"] and page["next_cursor"] in {"", cursor})):
            raise CrawlerCollectionIncompleteError("主页列表读取回执与目标或分页不一致")
        return page

    def run_detail(
        self,
        platform: str,
        content_id: str,
        *,
        source_keyword: str,
        max_comments: int,
        max_concurrency: int,
        max_items_per_minute: int,
        get_sub_comment: bool,
        save_root: Path,
        progress_callback: ProgressCallback | None = None,
        content_callback: ContentCallback | None = None,
        stream_items: bool = False,
        stop_checker: StopChecker | None = None,
        auth_state: dict | None = None,
        started_callback: StartedCallback | None = None,
        account_id: str = "",
        collect_comments: bool = True,
        collect_media: bool = True,
        route_context=None,
        status_callback: Callable[[str], None] | None = None,
    ) -> CrawlOutput:
        """Collect one post by ID with media and full comments; tag rows with the originating keyword."""
        self._validate_platform(platform)
        content_id = str(content_id or "").strip()
        if not content_id:
            raise ValueError("run_detail requires a content id")
        # Detail mode writes the post BEFORE media/comments, even with STREAM_ITEMS.
        # Never expose those intermediate rows to ingestion. A fresh attempt also
        # prevents a retry from mistaking a previous attempt's post for success.
        attempts = save_root / "detail_attempts"
        attempts.mkdir(parents=True, exist_ok=True)
        attempt_root = Path(tempfile.mkdtemp(prefix="detail-", dir=attempts))
        stopped = False

        def check_stopped() -> bool:
            nonlocal stopped
            stopped = stopped or bool(stop_checker and stop_checker())
            return stopped

        effective_max_comments = max_comments if collect_comments else 0
        max_items_per_minute, account_pacing = self._account_pacing(account_id, max_items_per_minute)
        command = [
            *self._base_command(platform),
            "--platform", platform,
            "--lt", "cookie" if auth_state else "qrcode",
            "--type", "detail",
            "--specified_id", content_id,
            "--crawler_max_notes_count", "1",
            "--max_comments_count_singlenotes", str(effective_max_comments),
            "--max_concurrency_num", str(max_concurrency),
            "--crawler_max_items_per_minute", str(max_items_per_minute),
            "--crawler_sleep_sec", str(settings.crawler_sleep_seconds),
            "--get_comment", "true" if collect_comments else "false",
            "--get_sub_comment", "true" if collect_comments and get_sub_comment else "false",
            "--get_media", "true" if collect_media else "false",
            "--stream_items", "true" if stream_items else "false",
            "--save_data_option", "jsonl",
            "--save_data_path", str(attempt_root),
            *account_pacing,
        ]

        def only_target(contents: list[dict]) -> list[dict]:
            selected = []
            for item in contents:
                if self._content_identity(item, platform) == content_id:
                    tagged = dict(item)
                    tagged["source_keyword"] = source_keyword
                    if hasattr(item, "media_handoff"):
                        from .ordinary_comment_media import OrdinaryMediaItem
                        tagged = OrdinaryMediaItem(tagged, item.media_handoff)
                    selected.append(tagged)
            return selected

        # Diagnostics only: observe this fresh attempt without delivering partial
        # rows or turning a logging failure into another crawler attempt.
        observed_detail = False
        observed_media = set()
        last_comment_count = 0
        last_comment_time = 0.0
        last_observation_time = None

        def report_status(message: str) -> None:
            try:
                status_callback(message)
            except Exception:
                pass

        def observe_status(force: bool = False) -> None:
            nonlocal observed_detail, last_comment_count, last_comment_time, last_observation_time
            now = monotonic()
            if not force and last_observation_time is not None and now - last_observation_time < 5:
                return
            last_observation_time = now
            try:
                from .ingestion import comment_content_identity
                partial = self._load_platform_output(attempt_root, platform)
                if not observed_detail and only_target(partial.contents):
                    observed_detail = True
                    report_status("已取得目标作品详情，正在完成本次采集")
                if collect_media:
                    status_root = attempt_root / PLATFORM_DATA_DIRS[platform] / "collection_status"
                    for path in sorted(status_root.glob("*media-*.json")):
                        try:
                            record = json.loads(path.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        if (not isinstance(record, dict) or record.get("platform") != platform
                                or str(record.get("content_id")) != content_id
                                or record.get("stage") != "media"):
                            continue
                        status = record.get("status")
                        if status in {"complete", "failed"} and status not in observed_media:
                            observed_media.add(status)
                            report_status("目标作品媒体采集完成，尚未审核" if status == "complete"
                                          else "目标作品媒体采集未完成，等待采集流程处理")
                if collect_comments:
                    count = len({str(row.get("comment_id") or json.dumps(row, sort_keys=True, ensure_ascii=False))
                                 for row in partial.comments
                                 if comment_content_identity(row, platform) == content_id})
                    if count > last_comment_count and (force or now - last_comment_time >= 15):
                        last_comment_count = count
                        last_comment_time = now
                        report_status(f"本次已采集评论 {count} 条（采集上限 {effective_max_comments} 条），尚未审核")
            except Exception:
                # Concurrent spool publication/malformed diagnostics cannot change
                # the terminal receipt, cancellation, or recovery contract.
                pass

        def report_started() -> None:
            if started_callback:
                started_callback()
            report_status("采集进程已启动，正在读取目标作品")

        output = self._run_command(
            command=command, save_root=attempt_root, platform=platform, max_notes=1,
            progress_callback=None, content_callback=None,
            stop_checker=check_stopped, auth_state=auth_state,
            started_callback=report_started if status_callback else started_callback,
            checkpoint_callback=None, account_id=account_id, route_context=route_context,
            **({"diagnostic_callback": observe_status} if status_callback else {}),
        )
        if check_stopped():
            return CrawlOutput(platform=platform, contents=[], comments=[], output_dir=attempt_root, command=command)
        targeted = only_target(output.contents)
        if not targeted:
            raise CrawlerCollectionIncompleteError(f"精采未返回目标帖子：{content_id}；诊断目录：{attempt_root}")
        output.contents = [targeted[-1]]
        from .ingestion import comment_content_identity
        comments = {}
        for comment in output.comments:
            if comment_content_identity(comment, platform) == content_id:
                key = str(comment.get("comment_id") or json.dumps(comment, sort_keys=True, ensure_ascii=False))
                comments[key] = comment
        output.comments = list(comments.values()) if collect_comments else []
        output.command = command
        # Keep failed attempts for diagnosis, but publish only completed snapshots.
        # The normal media lookup still uses crawler/<platform>/<kind>/<post>.
        for kind in ("images", "videos"):
            source = attempt_root / PLATFORM_DATA_DIRS[platform] / kind / content_id
            if source.is_dir():
                shutil.copytree(source, save_root / PLATFORM_DATA_DIRS[platform] / kind / content_id, dirs_exist_ok=True)
        evidence = getattr(output.contents[0], "media_handoff", None)
        if evidence is not None:
            # Keep the current-run receipt beside the already copied original
            # media; the consumer checks both against the parent-held hashes.
            source_receipt = attempt_root / evidence["receipt"]
            if source_receipt.is_file():
                target_receipt = save_root / evidence["receipt"]
                target_receipt.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source_receipt, target_receipt)
            output.contents[0].media_handoff = {**evidence, "root": str(save_root.resolve())}
        completed_dir = save_root / PLATFORM_DATA_DIRS[platform] / "detail_completed"
        completed_dir.mkdir(parents=True, exist_ok=True)
        receipt = completed_dir / (hashlib.sha256(content_id.encode()).hexdigest() + ".json")
        pending = receipt.with_suffix(".tmp")
        pending.write_text(json.dumps({"contents": output.contents, "comments": output.comments,
                                       "creators": output.creators, "attempt_root": str(attempt_root)},
                                      ensure_ascii=False), encoding="utf-8")
        pending.replace(receipt)
        if content_callback:
            try:
                content_callback(output.contents, output.comments)
            except Exception as exc:
                raise CrawlerCollectionIncompleteError(
                    f"精采已完成但交付入库失败：{content_id}；完整快照已保留，可恢复"
                ) from exc
        if progress_callback:
            progress_callback(1, 1)
        return output

    def _run_command(self, *args, **kwargs) -> CrawlOutput:
        from .crawler_read_operation import current_read_operation, CrawlerReadError
        from .collection_recovery import is_search_read_timeout, is_transport_read_failure
        operation = current_read_operation()
        try:
            result = self._run_command_impl(*args, **kwargs)
        except CrawlerReadError as error:
            if operation:
                operation._adapter_returned = True
                candidate = operation._candidate
                search_timeout = bool(candidate and candidate['cleanup_complete'] is True
                    and is_search_read_timeout(candidate['kind'], candidate['scope'],
                                               candidate['producer_phase'], candidate['code']))
                network_read = bool(candidate and candidate['cleanup_complete'] is True
                    and is_transport_read_failure(candidate['kind'], candidate['scope'],
                                                  candidate['producer_phase'], candidate['code']))
                # Only a drained, typed recoverable SEARCH may carry confirmed partial
                # rows. Detail rows can precede required media/comments; unknown
                # outcomes must never be promoted to reusable content here.
                if (operation._drained and candidate
                        and candidate['status'] == 'failed'
                        and (candidate['kind'] in {'empty_output', 'verification'} or search_timeout or network_read)
                        and candidate['effect'] == 'read'
                        and operation.identity.phase == 'search'
                        and 'save_root' in kwargs and 'platform' in kwargs):
                    try:
                        partial = self._load_platform_output(kwargs['save_root'], kwargs['platform'])
                    except (OSError, ValueError, TypeError) as cause:
                        error.partial_output_unknown = True
                        raise error from cause
                    if candidate['kind'] == 'verification' or search_timeout or network_read:
                        # A known failure may interrupt comments/enrichment AFTER
                        # a post row was exported. Reuse only completed pages
                        # certified by this exact producer READ, not every row.
                        confirmed = set()
                        status_root = kwargs['save_root'] / PLATFORM_DATA_DIRS[kwargs['platform']] / 'collection_status'
                        for path in status_root.glob('*search-*.json'):
                            try:
                                record = json.loads(path.read_text())
                                if (not isinstance(record, dict) or record.get('stage') != 'search'
                                        or record.get('status') != 'complete'
                                        or not isinstance(record.get('content_id'), str) or not record['content_id']
                                        or not isinstance(record.get('read_identity'), dict)
                                        or set(record['read_identity']) != set(operation.identity.__dict__)):
                                    raise ValueError('invalid completed search evidence')
                            except (OSError, ValueError) as cause:
                                error.partial_output_unknown = True
                                raise error from cause
                            if record['read_identity'] == operation.identity.__dict__:
                                confirmed.add(record['content_id'])
                        available = {self._content_identity(row, partial.platform) for row in partial.contents}
                        if not confirmed.issubset(available):
                            error.partial_output_unknown = True
                            raise error from ValueError('confirmed search content missing')
                        partial.contents = [row for row in partial.contents
                            if self._content_identity(row, partial.platform) in confirmed]
                        from .ingestion import comment_content_identity
                        partial.comments = [row for row in partial.comments
                            if comment_content_identity(row, partial.platform) in confirmed]
                        partial.creators = []
                    partial.command = kwargs.get('command', [])
                    error.partial_output = partial
            raise
        else:
            if operation:
                operation._adapter_returned = True
            return result

    def _run_command_impl(
        self,
        command: list[str],
        save_root: Path,
        platform: str,
        max_notes: int,
        progress_callback: ProgressCallback | None,
        content_callback: ContentCallback | None,
        stop_checker: StopChecker | None = None,
        auth_state: dict | None = None,
        started_callback: StartedCallback | None = None,
        checkpoint_callback: CheckpointCallback | None = None,
        account_id: str = "",
        route_context=None,
        diagnostic_callback: Callable[[bool], None] | None = None,
    ) -> CrawlOutput:
        from backend.task_admission.resources import account_lease, file_lease
        while True:
            if stop_checker and stop_checker():
                raise RuntimeError("采集任务在等待账号资源时已停止")
            with ExitStack() as leases:
                legacy_acquired = settings.app_auth_mode == "required" or leases.enter_context(
                    file_lease(self.media_crawler_dir / ".xhs-audit-crawler.lock")
                )
                acquired = legacy_acquired and leases.enter_context(
                    route_context.borrow(account_id=account_id) if route_context else account_lease(platform, account_id)
                )
                if acquired:
                    try:
                        from .crawler_route import acquire_route_execution
                        from .crawler_route import get_current_route_context
                        from backend.task_admission.execution import current_execution
                        active_execution = current_execution()
                        owner = ""
                        execution_id = str(save_root)
                        if active_execution:
                            admission, execution_id, _ = active_execution
                            owner = admission.for_task(execution_id)["owner_id"]
                        bundle = route_context or get_current_route_context()
                        owns_bundle = bundle is None and platform == "dy" and bool(account_id)
                        if owns_bundle:
                            bundle = acquire_route_execution(account_id, execution_id, owner, account_store=self.account_store,
                                                             investigation_collection=True)
                        try:
                            return self._run_command_locked(
                                command, save_root, platform, max_notes, progress_callback,
                                content_callback, stop_checker, auth_state, started_callback,
                                checkpoint_callback, account_id, bundle,
                                **({"diagnostic_callback": diagnostic_callback} if diagnostic_callback else {}),
                            )
                        finally:
                            if owns_bundle:
                                closed = bundle.close()
                                from .crawler_read_operation import current_read_operation
                                if current_read_operation() and closed is not True:
                                    raise RuntimeError("READ_ROUTE_CLOSE_UNCONFIRMED")
                    except OSError:
                        # Preparation I/O can fail before spawn (e.g. log directory).
                        # This never retracts a prior launch barrier.
                        from backend.task_admission.execution import current_execution
                        execution = current_execution()
                        if execution:
                            store, task_id, token = execution
                            store.system_fault(task_id, token, "crawler_io_failed")
                        raise
            sleep(0.1)

    @_record_crawler_attempt
    def _run_command_locked(
        self, command: list[str], save_root: Path, platform: str, max_notes: int,
        progress_callback: ProgressCallback | None, content_callback: ContentCallback | None,
        stop_checker: StopChecker | None = None, auth_state: dict | None = None,
        started_callback: StartedCallback | None = None,
        checkpoint_callback: CheckpointCallback | None = None,
        account_id: str = "",
        route_context=None,
        diagnostic_callback: Callable[[bool], None] | None = None,
        _attempt_diagnostics=None,
    ) -> CrawlOutput:
        from .crawler_child_runtime import authority_for, child_environment, child_process_options, require_browser_available
        if platform == "dy":
            require_browser_available(account_id, store=getattr(route_context, "account_store", None))
        from .crawler_read_operation import current_read_operation, CrawlerReadError
        read_operation = current_read_operation()
        diagnostic = _attempt_diagnostics
        diagnostic.read_operation, diagnostic.route = read_operation, route_context
        if read_operation and platform != "dy":
            raise RuntimeError("TYPED_READ_PLATFORM_UNSUPPORTED")
        env = self._subprocess_env(auth_state, platform=platform, account_id=account_id)
        if read_operation:
            env.update(read_operation.environment(account_id))
        if platform == "dy":
            command = [*command,
                "--request_scheduler_db", str(settings.request_scheduler_db),
                "--request_min_interval", str(settings.request_min_interval),
                "--requests_per_minute", str(settings.requests_per_minute),
                "--request_concurrency", str(settings.request_concurrency),
                "--media_request_interval", str(settings.media_request_interval),
                "--request_cooldown_seconds", str(settings.request_cooldown_seconds),
                "--headless", "true" if sys.platform == "darwin" else "false"]
        requested_save_root = save_root.expanduser().absolute()
        save_root = requested_save_root.resolve()
        save_root.mkdir(parents=True, exist_ok=True)
        diagnostic.root = save_root
        spool = None
        completed = None
        route_pipe = receipt_pipe = authority = None
        stop_for_control = None
        try:
            if platform == "dy":
                # Normalize only the parent-created destination argument. macOS gives
                # tempfile paths under /var while their canonical root is /private/var.
                command = list(command)
                for index, value in enumerate(command[:-1]):
                    if value == "--save_data_path":
                        destination = Path(command[index + 1]).expanduser()
                        if ".." not in destination.parts and destination.absolute() == requested_save_root:
                            command[index + 1] = str(save_root)
                process_options = child_process_options()
                spool = ChildOutputSpool.create(
                    state_root=settings.crawler_camoufox_state_root,
                    uid=process_options.get("user", os.getuid()),
                    gid=process_options.get("group", os.getgid()), destination=save_root,
                    max_bytes=settings.crawler_child_output_max_bytes,
                    max_files=settings.crawler_child_output_max_files,
                )
                command = spool.rewrite_command(command)
                command = spool.stage_inputs(command)

            stdout_path, stderr_path = diagnostic.log_paths()
            with stdout_path.open("w", encoding="utf-8", errors="replace") as stdout_file, stderr_path.open(
                "w", encoding="utf-8", errors="replace"
            ) as stderr_file:
                from backend.task_admission.execution import crawler_fds, launch_crawler
                from .crawler_route import CollectionRouteError, RouteConfigPipe, RouteReceiptPipe, prepare_collection_child
                if route_context:
                    from backend.task_admission.resources import BorrowedRouteContext
                    prepare_collection_child(route_context,allowed_borrowers=2 if isinstance(route_context,BorrowedRouteContext) else 1)
                route_pipe = RouteConfigPipe(route_context.snapshot if route_context else None)
                receipt_pipe = RouteReceiptPipe(route_context) if route_context and route_context.snapshot else None
                if receipt_pipe:
                    env.update(receipt_pipe.env)
                env.update(route_pipe.env)
                if route_context:
                    from .crawler_route import probe_env
                    env.update(probe_env(route_context))
                    from backend.task_admission.resources import digest
                    env["MEDIACRAWLER_SOURCE_TASK_ID"] = route_context.execution_id if __import__("re").fullmatch(r"[A-Za-z0-9_.-]{1,128}", route_context.execution_id) else digest(route_context.execution_id)
                    env["MEDIACRAWLER_SOURCE_BATCH_ID"] = __import__("uuid").uuid4().hex
                cache_options = {}
                if platform == "dy" and "--reusable_content_db" in command:
                    cache_index = command.index("--reusable_content_db")
                    cache_path = Path(command[cache_index + 1]).expanduser().resolve()
                    allowed_cache = {(settings.data_dir / "audit_index.sqlite3").resolve()}
                    if getattr(route_context, "account_store", None):
                        allowed_cache.add(Path(route_context.account_store.db_path).resolve())
                    if cache_path not in allowed_cache:
                        raise RuntimeError("CRAWLER_CACHE_DATABASE_NOT_AUTHORIZED")
                    def command_value(flag):
                        return command[command.index(flag) + 1] if flag in command else ""
                    cache_options = dict(reusable_db=str(cache_path),
                        current_task_id=command_value("--current_task_id"),
                        keywords=tuple(part.strip() for part in command_value("--keywords").split(",") if part.strip()),
                        reusable_outputs_root=str(settings.outputs_dir.resolve()))
                authority = authority_for(route_context, **cache_options) if platform == "dy" else None
                if authority:
                    env = child_environment(env)
                    env.update(authority.env)
                try:
                    diagnostic.phase = "launch"
                    completed = launch_crawler(
                        command,
                        pass_fds=tuple(set((*crawler_fds(), *(route_context.pass_fds if route_context else ()), *route_pipe.pass_fds, *(receipt_pipe.pass_fds if receipt_pipe else ()), *(authority.pass_fds if authority else ()), *(read_operation.pass_fds if read_operation else ())))),
                        cwd=self.media_crawler_dir,
                        env=env,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        start_new_session=os.name != "nt",
                        **(child_process_options() if platform == "dy" else {}),
                    )
                    diagnostic.process = completed
                    if spool:
                        spool.bind_process_group(completed)
                    if authority:
                        authority.bind_child(completed.pid)
                except BaseException as error:
                    diagnostic.error(error, "launch")
                    diagnostic.phase = "launch_cleanup"
                    if completed is not None:
                        from .crawler_route import _stop_probe_process_group
                        _stop_probe_process_group(completed)
                    if authority:
                        authority.close()
                    route_pipe.close()
                    if receipt_pipe:
                        receipt_pipe.close()
                    raise
                if route_context:
                    route_context.child_active = True
                if receipt_pipe:
                    receipt_pipe.start(completed)
                route_pipe.start(completed)
                if route_pipe.thread is not None:
                    route_pipe.thread.join(timeout=5)
                if route_pipe.error or route_pipe.thread is not None and route_pipe.thread.is_alive():
                    route_pipe.close()
                    if receipt_pipe:
                        receipt_pipe.close()
                    if completed.poll() is None:
                        completed.terminate()
                    try:
                        completed.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        completed.kill()
                        completed.wait(timeout=5)
                    if route_context:
                        route_context.child_active = False
                    if authority:
                        authority.close()
                    raise route_pipe.error or CollectionRouteError("PROXY_CONFIG_INVALID")
                creator_run = spool.run_id if "--dy_creator_resume_cursor" in command else ""
                last_count = -1
                seen_content_ids: set[str] = set()
                stop_reason = ""
                terminate_sent = False
                kill_sent = False
                stop_error = ""
                cleanup_failed = False
                verification_drain_deadline = None
                operation_error: BaseException | None = None

                def append_stop_error(message: str) -> None:
                    nonlocal stop_error
                    stop_error = f"{stop_error}; {message}" if stop_error else message

                def stop_process(reason: str) -> None:
                    nonlocal terminate_sent
                    nonlocal kill_sent
                    nonlocal stop_reason
                    nonlocal cleanup_failed
                    if not stop_reason:
                        stop_reason = reason
                    if spool is not None and os.name == 'posix':
                        # dy uses the same bounded group stop as final handoff,
                        # including after leader exit. Keep other transports'
                        # existing stop path and its separate wait limits below.
                        from .crawler_route import _stop_probe_process_group
                        try:
                            _stop_probe_process_group(completed)
                        except Exception as exc:
                            diagnostic.error(exc, "cleanup")
                            append_stop_error(f"process group cleanup failed: {type(exc).__name__}")
                            cleanup_failed = True
                        return
                    if completed.returncode is not None:
                        return

                    terminate_just_sent = False
                    if not terminate_sent:
                        terminate_sent = True
                        try:
                            if os.name != 'nt' and isinstance(getattr(completed, 'pid', None), int):
                                os.killpg(completed.pid, signal.SIGTERM)
                            else:
                                completed.terminate()
                            terminate_just_sent = True
                        except Exception as exc:
                            append_stop_error(f"terminate failed: {exc}")
                            completed.poll()

                    if completed.returncode is None or terminate_just_sent:
                        try:
                            completed.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            append_stop_error("terminate timed out after 10 seconds")
                        except Exception as exc:
                            append_stop_error(f"wait after terminate failed: {exc}")

                    if completed.returncode is None and not kill_sent:
                        kill_sent = True
                        try:
                            if os.name != 'nt' and isinstance(getattr(completed, 'pid', None), int):
                                os.killpg(completed.pid, signal.SIGKILL)
                            else:
                                completed.kill()
                        except Exception as exc:
                            append_stop_error(f"kill failed: {exc}")
                            cleanup_failed = True
                        if completed.returncode is None:
                            try:
                                completed.wait(timeout=5)
                            except Exception as exc:
                                append_stop_error(f"wait after kill failed: {exc}")
                                cleanup_failed = True
                    elif completed.returncode is None:
                        cleanup_failed = True

                    # Launcher exit alone does not prove its worker exited. This is
                    # the private group created by Popen, never another task's group.
                    if os.name != 'nt' and isinstance(getattr(completed, 'pid', None), int):
                        try:
                            os.killpg(completed.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            append_stop_error(f"process group cleanup failed: {exc}")
                            cleanup_failed = True

                def raise_platform_failure(log: str) -> None:
                    # A challenge or rate limit must never be retried as an expired login,
                    # including when the child catches the error and exits successfully.
                    if "PLATFORM_RATE_LIMITED" in log:
                        raise CrawlerRateLimitError("平台请求被限流，共享冷却已记录；保留已采集内容，冷却结束后再继续")
                    if "REQUEST_SCHEDULER_WAIT_EXCEEDED" in log:
                        raise CrawlerRateLimitError("等待共享请求额度或冷却超时；未启动后续请求，请稍后继续")
                    recorded = bool(route_context and getattr(route_context, 'account_risk_recorded', False))
                    if recorded or "ACCOUNT_VERIFY" in log:
                        error = CrawlerVerificationError("采集账号需要平台验证")
                        error.account_risk_recorded = recorded
                        raise error
                    if ACCOUNT_AUTH_INVALID_MARKER in log:
                        raise CrawlerAuthenticationError("所选采集账号登录态已失效，请重新登录")

                def raise_exit_failure(returncode: int | None) -> None:
                    stdout_file.flush()
                    stderr_file.flush()
                    stdout = (
                        stdout_path.read_text(encoding="utf-8", errors="replace")
                        if stdout_path.exists()
                        else ""
                    )
                    stderr = (
                        stderr_path.read_text(encoding="utf-8", errors="replace")
                        if stderr_path.exists()
                        else ""
                    )
                    from .crawler_route import raise_route_log_error
                    raise_platform_failure(stdout + '\n' + stderr)
                    terminal_error = stderr.rstrip().rpartition("\n")[2]
                    if terminal_error == "tools.collection_route.CollectionRouteError: SCHEDULER_DATABASE_BUSY":
                        raise CrawlerCollectionIncompleteError(
                            "crawler_scheduler_database_busy: 采集调度数据库繁忙，本次采集已中断。"
                        )
                    raise_route_log_error(stdout + '\n' + stderr)
                    if "BROWSER_INITIALIZATION_FAILED:" in stdout or "BROWSER_INITIALIZATION_FAILED:" in stderr:
                        raise CrawlerBrowserInitializationError()
                    if "COLLECTION_INCOMPLETE" in stdout or "COLLECTION_INCOMPLETE" in stderr:
                        raise collection_incomplete_error(save_root, platform)
                    if is_media_download_timeout(stdout + "\n" + stderr):
                        raise CrawlerMediaDownloadError(
                            "crawler_media_download_failed: 媒体下载超时，失败记录已保留"
                        )
                    raise RuntimeError(
                        f"MediaCrawler failed with exit code {returncode}\n"
                        f"STDOUT:\n{stdout[-4000:]}\n"
                        f"STDERR:\n{stderr[-4000:]}"
                    )

                def stop_for_control() -> bool:
                    nonlocal stop_reason
                    if route_context and getattr(route_context, 'route_error', None):
                        raise CollectionRouteError(route_context.route_error)
                    if stop_checker and stop_checker():
                        # Cancellation arriving during risk shutdown supersedes
                        # that reason; a valid verification must not mask it.
                        stop_reason = "external_stop_requested"
                        stop_process(stop_reason)
                        return True
                    return False

                try:
                    diagnostic.phase = "running"
                    if started_callback:
                        started_callback()
                    while completed.poll() is None:
                        if spool:
                            diagnostic.phase = "spool_sync"
                            spool.sync()
                        diagnostic.phase = "running"
                        if stop_for_control():
                            break
                        if route_context and getattr(route_context,'account_risk_recorded',False):
                            if not read_operation:
                                error=CrawlerVerificationError('采集账号触发平台验证')
                                error.account_risk_recorded=True
                                raise error
                            # The producer has stopped this account and is unwinding.
                            # Do not replace its typed failure by cancelling close.
                            # Use the same final drain/handoff path below, even if
                            # the child needs a bounded stop after publishing.
                            if verification_drain_deadline is None:
                                verification_drain_deadline = monotonic() + _VERIFICATION_DRAIN_GRACE_SECONDS
                            if monotonic() >= verification_drain_deadline:
                                stop_process("account_risk_shutdown")
                                break
                            sleep(.1)
                            continue
                        if diagnostic_callback:
                            diagnostic_callback(False)
                        current_count = self._latest_content_count(save_root, platform)
                        if current_count != last_count:
                            last_count = current_count
                            if progress_callback:
                                progress_callback(min(current_count, max_notes), max_notes)
                        if content_callback:
                            diagnostic.phase = "stream_emit"
                            self._emit_new_content(
                                save_root,
                                platform,
                                seen_content_ids,
                                content_callback,
                                creator_run,
                                media_spool=spool,
                            )
                        if checkpoint_callback and stderr_path.exists():
                            try:
                                log_text = stderr_path.read_text(encoding="utf-8", errors="replace")
                                checkpoint = latest_search_checkpoint(log_text, platform)
                                if checkpoint:
                                    checkpoint_callback(*checkpoint)
                            except OSError:
                                pass
                        sleep(1)

                    if spool:
                        from .crawler_route import _stop_probe_process_group, assert_profile_browser_stopped
                        _stop_probe_process_group(completed)
                        assert_profile_browser_stopped(account_id)
                        diagnostic.phase = "spool_sync_final"
                        spool.sync_final()
                        stop_for_control()
                        if read_operation:
                            read_operation.capture_after_drain()
                        spool.cleanup()
                    if diagnostic_callback:
                        diagnostic_callback(True)
                    final_count = self._latest_content_count(save_root, platform)
                    if final_count != last_count and progress_callback:
                        progress_callback(min(final_count, max_notes), max_notes)
                    if content_callback:
                        diagnostic.phase = "final_emit"
                        self._emit_new_content(
                            save_root,
                            platform,
                            seen_content_ids,
                            content_callback,
                            creator_run,
                            media_spool=spool, final=True,
                        )

                    diagnostic.phase = "classify"
                    if read_operation:
                        candidate = read_operation._candidate
                        # A risk-driven stop may follow an already-published
                        # verification failure. Accept only that exact validated
                        # failure after physical drain; never turn a risk flag,
                        # cancelled success, or unknown result into a READ proof.
                        stopped_verification = (stop_reason == "account_risk_shutdown"
                            and candidate and candidate["status"] == "failed"
                            and candidate["kind"] == "verification" and candidate["effect"] == "read")
                        if ((stop_reason and not stopped_verification)
                                or (candidate and candidate["status"] == "success" and (
                                    completed.returncode != 0 or (route_context
                                    and getattr(route_context, 'account_risk_recorded', False))))):
                            read_operation._candidate = candidate = None
                        if (not candidate or candidate["status"] != "success"
                                or completed.returncode != 0 or stop_reason):
                            raise CrawlerReadError(read_operation)
                        output = (self._load_platform_output(save_root, platform, creator_run)
                                  if creator_run else self.load_latest_output(save_root, platform))
                        self._attach_current_media_evidence(output, spool)
                        output.command = command
                        return output

                    returncode = completed.returncode
                    if returncode is None:
                        append_stop_error("process did not expose an exit code after stop")
                    elif not kill_sent and stop_reason != "external_stop_requested" and returncode != 0:
                        raise_exit_failure(returncode)

                    # A caught platform limit must never look like successful completion.
                    terminal_log = stderr_path.read_text(encoding='utf-8', errors='replace') + stdout_path.read_text(encoding='utf-8', errors='replace')
                    from .crawler_route import raise_route_log_error
                    raise_platform_failure(terminal_log)
                    raise_route_log_error(terminal_log)
                    if 'BROWSER_INITIALIZATION_FAILED:' in terminal_log:
                        raise CrawlerBrowserInitializationError()
                    if 'COLLECTION_INCOMPLETE' in terminal_log:
                        raise collection_incomplete_error(save_root, platform)

                    output = (self._load_platform_output(save_root, platform, creator_run)
                              if creator_run else self.load_latest_output(save_root, platform))
                    self._attach_current_media_evidence(output, spool)
                    output.command = command
                    return output
                except BaseException as exc:
                    diagnostic.error(exc, "primary")
                    operation_error = exc
                    raise
                finally:
                    diagnostic.phase = "cleanup"
                    if completed.returncode is None:
                        try:
                            stop_process("exception_cleanup")
                        except BaseException as cleanup_exc:
                            diagnostic.error(cleanup_exc, "cleanup")
                            append_stop_error(f"cleanup failed: {cleanup_exc}")
                    if completed.returncode is None:
                        append_stop_error("process still running after cleanup")
                        cleanup_failed = True
                    if spool and completed.returncode is not None:
                        try:
                            from .crawler_route import _stop_probe_process_group, assert_profile_browser_stopped
                            _stop_probe_process_group(completed)
                            assert_profile_browser_stopped(account_id)
                            spool.cleanup(failed=True)
                        except (OSError, RuntimeError) as cleanup_exc:
                            diagnostic.error(cleanup_exc, "cleanup")
                            append_stop_error(f"output cleanup failed: {type(cleanup_exc).__name__}")
                            cleanup_failed = True
                    route_pipe.close()
                    if receipt_pipe:
                        receipt_pipe.close()
                    if route_context:
                        route_context.child_active = completed.returncode is None
                    if authority:
                        authority.close()
                    if cleanup_failed and read_operation:
                        read_operation._drained = False
                        read_operation._candidate = None
                    if cleanup_failed and operation_error is None:
                        raise RuntimeError(
                            f"MediaCrawler process cleanup failed: {stop_error}"
                        )
        finally:
            active_error = sys.exc_info()[1]
            if active_error is not None:
                diagnostic.error(active_error, "before_outer_cleanup")
            diagnostic.phase = "outer_cleanup"
            # Setup failures happen before the inner process-consumption cleanup.
            # Keep every private run and FD under this outer lifetime as well.
            try:
                if completed is not None and spool:
                    from .crawler_route import _stop_probe_process_group, assert_profile_browser_stopped
                    _stop_probe_process_group(completed)
                    assert_profile_browser_stopped(account_id)
            finally:
                if authority:
                    authority.close()
                if route_pipe:
                    route_pipe.close()
                if receipt_pipe:
                    receipt_pipe.close()
            if spool:
                if completed is None:
                    spool.cleanup_unstarted()
                else:
                    spool.cleanup(failed=True)
            # Receipt/authority threads may report a fault while being joined.
            # Recheck after all finalizers, before exposing a reusable result.
            if stop_for_control is not None:
                diagnostic.phase = "late_control"
                try:
                    control_stopped = stop_for_control()
                except BaseException:
                    if read_operation:
                        read_operation._candidate = None
                        read_operation._drained = False
                    raise
                if read_operation:
                    candidate = read_operation._candidate
                    late_risk_success = (candidate and candidate['status'] == 'success'
                        and route_context and getattr(route_context, 'account_risk_recorded', False))
                    if control_stopped or late_risk_success:
                        read_operation._candidate = None
                        raise CrawlerReadError(read_operation)

    def run_xhs_search(self, **kwargs) -> CrawlOutput:
        return self.run_search(platform="xhs", **kwargs)

    def _base_command(self, platform: str) -> list[str]:
        return self._build_runner()

    def _subprocess_env(self, auth_state: dict | None = None, *, platform: str = "", account_id: str = "") -> dict[str, str]:
        from .crawler_child_runtime import child_environment
        env = child_environment() if platform == "dy" else crawler_network_env()
        for name in ("MEDIACRAWLER_PROXY_CONFIG_FD", "MEDIACRAWLER_PROXY_RECEIPT_FD", "MEDIACRAWLER_ROUTE_ACK_FD", "MEDIACRAWLER_MANAGED_ROUTE", "MEDIACRAWLER_PROXY_REQUIRED", "MEDIACRAWLER_PROXY_PROBE_BUDGET_ID", "MEDIACRAWLER_SOURCE_TASK_ID", "MEDIACRAWLER_SOURCE_BATCH_ID"):
            env.pop(name, None)
        for name in ("MEDIACRAWLER_ACCOUNT_ID", "MEDIACRAWLER_CLOAK_PROFILE_ROOT", "MEDIACRAWLER_DY_BROWSER_ENGINE", *scheduler_env()):
            env.pop(name, None)
        if platform == "dy":
            env.update(account_browser_env(account_id))
            env.update(scheduler_env())
        path_parts = [
            str(settings.root_dir / "tools" / "node" / "bin"),
            env.get("PATH", ""),
        ]
        env["PATH"] = os.pathsep.join(part for part in path_parts if part)
        env.setdefault("EXECJS_RUNTIME", "Node")
        # A Firefox Profile owns its live session. Chromium-era database auth
        # snapshots must never be imported into this new browser identity.
        profile_owns_auth = (
            platform == "dy"
            and bool(account_id)
            and account_profile_owns_auth(account_id)
        )
        if auth_state is not None and platform != "dy" and not profile_owns_auth:
            payload = json.dumps(
                auth_state,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            env[ACCOUNT_AUTH_STATE_ENV] = base64.b64encode(payload).decode("ascii")
        else:
            env.pop(ACCOUNT_AUTH_STATE_ENV, None)
        if platform == "dy":
            from .crawler_child_runtime import child_environment
            return child_environment(env)
        return env

    def _build_runner(self) -> list[str]:
        configured_python = settings.crawler_login_python
        if configured_python.is_file():
            # Keep the venv launcher path itself. Resolving its ``python``
            # symlink to /usr/bin/python discards pyvenv.cfg and therefore the
            # crawler-only dependencies installed in that environment.
            return [str(configured_python.expanduser().absolute()), "main.py"]

        uv_path = shutil.which("uv")
        if uv_path:
            return [uv_path, "run", "main.py"]

        for venv_python in (
            self.media_crawler_dir / ".venv" / "bin" / "python",
            self.media_crawler_dir / ".venv" / "Scripts" / "python.exe",
        ):
            if venv_python.exists():
                return [str(venv_python), "main.py"]

        return ["python", "main.py"]

    def load_latest_output(self, save_root: Path, platform: str) -> CrawlOutput:
        self._validate_platform(platform)
        platform_dir = save_root / PLATFORM_DATA_DIRS[platform] / "jsonl"
        if not platform_dir.exists():
            return self._with_completed_details(CrawlOutput(platform=platform, contents=[], comments=[], output_dir=save_root))

        content_files = sorted(platform_dir.glob("*_contents_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        comment_files = sorted(platform_dir.glob("*_comments_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        creator_files = sorted(platform_dir.glob("*_creators_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)

        contents = self._read_jsonl(content_files[0]) if content_files else []
        comments = self._read_jsonl(comment_files[0]) if comment_files else []
        creators = self._read_jsonl(creator_files[0]) if creator_files else []
        return self._with_completed_details(CrawlOutput(platform=platform, contents=contents, comments=comments, creators=creators, output_dir=save_root))

    def load_latest_xhs_output(self, save_root: Path) -> CrawlOutput:
        return self.load_latest_output(save_root, "xhs")

    def list_existing_outputs(self) -> list[dict]:
        outputs = []
        root = settings.outputs_dir
        if not root.exists():
            return outputs

        for output_root in root.iterdir():
            if not output_root.is_dir():
                continue
            crawl_root = output_root / "crawler"
            if not crawl_root.exists():
                continue

            for platform in SUPPORTED_PLATFORMS:
                loaded = self.load_latest_output(crawl_root, platform)
                if not loaded.contents and not loaded.comments:
                    continue

                platform_dir = PLATFORM_DATA_DIRS[platform]
                image_count = self._count_files(crawl_root / platform_dir / "images", IMAGE_EXTENSIONS)
                video_count = self._count_files(crawl_root / platform_dir / "videos", VIDEO_EXTENSIONS)
                outputs.append({
                    "id": output_root.name,
                    "platform": platform,
                    "path": str(output_root),
                    "contents_count": len(loaded.contents),
                    "comments_count": len(loaded.comments),
                    "image_count": image_count,
                    "video_count": video_count,
                    "modified_at": self._latest_mtime(output_root),
                })

        return sorted(outputs, key=lambda item: item["modified_at"], reverse=True)

    def _count_files(self, root: Path, extensions: set[str]) -> int:
        if not root.exists():
            return 0
        return sum(1 for path in root.rglob("*") if path.is_file() and path.suffix.lower() in extensions)

    def _latest_content_count(self, save_root: Path, platform: str) -> int:
        platform_dir = save_root / PLATFORM_DATA_DIRS[platform] / "jsonl"
        if not platform_dir.exists():
            return 0
        content_files = sorted(platform_dir.glob("*_contents_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not content_files:
            return 0
        return len(self._read_jsonl(content_files[0]))

    def _attach_current_media_evidence(self, output, spool):
        if spool is None:
            return
        from .ordinary_comment_media import OrdinaryMediaItem, handoff_evidence
        current = self._load_platform_output(output.output_dir, output.platform, spool.run_id)
        current_items = {self._content_identity(item, output.platform): item for item in current.contents}
        output.contents = [OrdinaryMediaItem(item, handoff_evidence(spool,
            self._content_identity(item, output.platform), final=True))
            if current_items.get(self._content_identity(item, output.platform)) == item else item
            for item in output.contents]

    def _emit_new_content(
        self,
        save_root: Path,
        platform: str,
        seen_content_ids: set[str],
        callback: ContentCallback,
        creator_run: str = "",
        *, media_spool=None, final=False,
    ) -> None:
        output = (self._load_platform_output(save_root, platform, creator_run)
                  if creator_run else self._load_platform_output(save_root, platform))
        current_items = ({self._content_identity(row, platform): row
                          for row in self._load_platform_output(save_root, platform, media_spool.run_id).contents}
                         if media_spool is not None else {})
        delivered = False
        for item in output.contents:
            content_id = self._content_identity(item, platform)
            if not content_id or content_id in seen_content_ids:
                continue
            if media_spool is not None and current_items.get(content_id) == item:
                from .ordinary_comment_media import OrdinaryMediaItem, handoff_evidence
                item = OrdinaryMediaItem(item, handoff_evidence(
                    media_spool, content_id, final=final))
            # A pending current-run media transfer must remain eligible on the
            # next spool poll. Other callbacks retain their existing None contract.
            if callback([item], output.comments) is False:
                # Preserve selection order while the first post finishes transfer.
                return
            seen_content_ids.add(content_id)
            delivered = True
        if not delivered:
            callback([], output.comments)

    def _load_platform_output(self, save_root: Path, platform: str, creator_run: str = "") -> CrawlOutput:
        """Managed creator runs only deliver rows published by their own child spool."""
        platform_dir = save_root / PLATFORM_DATA_DIRS[platform] / "jsonl"
        prefix = f"{creator_run}_" if creator_run else ""

        def rows(kind: str) -> list[dict]:
            return [item for path in sorted(platform_dir.glob(f"{prefix}*_{kind}_*.jsonl"))
                    for item in self._read_jsonl(path)]

        output = CrawlOutput(platform=platform, contents=rows("contents"), comments=rows("comments"),
                             creators=rows("creators"), output_dir=save_root)
        return output if creator_run else self._with_completed_details(output)

    def _with_completed_details(self, output: CrawlOutput) -> CrawlOutput:
        """Replay completed detail payloads, never partial attempt directories.

        Each post snapshot atomically replaces its legacy rows and comments, so
        a previous zero-comment/partial snapshot cannot win during recovery.
        """
        from .ingestion import comment_content_identity
        root = output.output_dir / PLATFORM_DATA_DIRS[output.platform] / "detail_completed"
        for path in sorted(root.glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            contents = payload["contents"]
            keys = {self._content_identity(item, output.platform) for item in contents}
            output.contents = [item for item in output.contents
                               if self._content_identity(item, output.platform) not in keys] + contents
            output.comments = [comment for comment in output.comments
                               if comment_content_identity(comment, output.platform) not in keys] + payload["comments"]
            output.creators.extend(payload.get("creators", []))
        return output

    def _content_identity(self, item: dict, platform: str) -> str:
        fields = {
            "xhs": ("note_id", "note_url"),
            "dy": ("aweme_id", "note_id", "aweme_url"),
            "ks": ("video_id", "note_id", "video_url"),
        }.get(platform, ("note_id",))
        for field in fields:
            value = item.get(field)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                if value > 0:
                    return str(value)
                continue
            if not isinstance(value, str):
                continue
            cleaned = value.strip()
            if cleaned != value or cleaned.lower() in {"", "none", "null", "undefined"}:
                continue
            return cleaned
        return ""

    def _latest_mtime(self, root: Path) -> float:
        latest = root.stat().st_mtime
        for path in root.rglob("*"):
            if path.is_file():
                latest = max(latest, path.stat().st_mtime)
        return latest

    def _read_jsonl(self, path: Path) -> list[dict]:
        rows = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(value, dict):
                    continue
                rows.append(value)
        return rows

    def _validate_platform(self, platform: str) -> None:
        if platform not in SUPPORTED_PLATFORMS:
            supported = ", ".join(sorted(SUPPORTED_PLATFORMS))
            raise ValueError(f"Unsupported platform: {platform}. Supported: {supported}")
