"""Attempt diagnostics retain evidence without changing execution outcomes."""
import json
import subprocess

import pytest

from backend.audit_agent.crawler_adapter import (
    _CrawlerAttemptDiagnostics, _record_crawler_attempt,
)
from tests.test_crawler_adapter_output_handoff import handoff


def test_attempt_logs_survive_next_run_and_public_paths_show_only_current(tmp_path):
    old = tmp_path / 'mediacrawler_stderr.log'
    old.write_text('pre-feature failure')
    first = _CrawlerAttemptDiagnostics(tmp_path)
    _, first_error = first.log_paths()
    first_error.write_text('REQUEST_SCHEDULER_WAIT_EXCEEDED\n')
    first.finish()
    second = _CrawlerAttemptDiagnostics(tmp_path)
    second_out, second_error = second.log_paths()
    second_out.write_text('completed')
    second_error.write_text('')
    second.finish()
    assert (first.directory / first_error.name).read_text() == 'REQUEST_SCHEDULER_WAIT_EXCEEDED\n'
    assert first_error == second_error == old
    assert first_error.stat().st_ino != (first.directory / first_error.name).stat().st_ino
    assert old.read_text() == ''
    assert (tmp_path / 'mediacrawler_stdout.log').read_text() == 'completed'
    assert (first.directory / 'previous_mediacrawler_stderr.log').read_text() == 'pre-feature failure'
    assert json.loads((first.directory / 'diagnostic.json').read_text())['stderr_markers'] == ['REQUEST_SCHEDULER_WAIT_EXCEEDED']
    assert json.loads((second.directory / 'diagnostic.json').read_text())['stderr_markers'] == []


def test_primary_and_cleanup_tracebacks_retained_without_error_text(tmp_path):
    primary = ValueError('SECRET_COOKIE_AND_SIGNED_URL')
    cleanup = RuntimeError('OTHER_SECRET')

    @_record_crawler_attempt
    def invoke(self, command, save_root, platform, *, _attempt_diagnostics):
        diagnostic = _attempt_diagnostics
        diagnostic.log_paths()
        diagnostic.phase = 'final_emit'
        try:
            raise primary
        except ValueError as error:
            diagnostic.error(error, 'primary')
            raise
        finally:
            diagnostic.phase = 'late_control'
            raise cleanup

    with pytest.raises(RuntimeError) as caught:
        invoke(None, [], tmp_path, 'dy')
    assert caught.value is cleanup and cleanup.__context__ is primary
    manifest = next(tmp_path.glob('crawler_attempts/*/diagnostic.json'))
    text = manifest.read_text()
    assert 'SECRET' not in text
    record = json.loads(text)
    assert record['attempt_id'] == manifest.parent.name == cleanup.crawler_attempt_id
    assert record['started_at'].endswith('+00:00')
    assert record['phase'] == 'late_control'
    assert any(x['type'] == 'ValueError' and x['phase'] == 'final_emit' for x in record['exceptions'])
    assert any(x['type'] == 'RuntimeError' and x['role'] == 'propagated' for x in record['exceptions'])
    assert all(set(frame) == {'file', 'line', 'function'} for x in record['exceptions'] for frame in x['frames'])


def test_diagnostics_unwritable_does_not_change_original_exception(tmp_path):
    (tmp_path / 'crawler_attempts').write_text('not a directory')
    error = RuntimeError('original')

    @_record_crawler_attempt
    def invoke(self, command, save_root, platform, *, _attempt_diagnostics):
        out, err = _attempt_diagnostics.log_paths()
        out.write_text('stdout')
        err.write_text('stderr')
        raise error

    with pytest.raises(RuntimeError) as caught:
        invoke(None, [], tmp_path, 'dy')
    assert caught.value is error
    assert (tmp_path / 'mediacrawler_stderr.log').read_text() == 'stderr'


def test_manifest_write_failure_does_not_mask_success(tmp_path, monkeypatch):
    @_record_crawler_attempt
    def invoke(self, command, save_root, platform, *, _attempt_diagnostics):
        _attempt_diagnostics.log_paths()
        (_attempt_diagnostics.directory / 'diagnostic.tmp').mkdir()
        return 'success'

    assert invoke(None, [], tmp_path, 'dy') == 'success'


@pytest.mark.parametrize('mode', ['normal', 'nonzero'])
def test_real_handoff_preserves_exit_and_independent_logs(handoff, monkeypatch, mode):
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler', subprocess.Popen)
    if mode == 'normal':
        handoff.run(mode, extra=('--fixture-stdout', 'this attempt'))
    else:
        with pytest.raises(RuntimeError):
            handoff.run(mode, extra=('--fixture-stderr', 'private failure'))
    root = handoff.tmp_path / 'published'
    manifests = list(root.glob('crawler_attempts/*/diagnostic.json'))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text())
    assert record['returncode'] == (0 if mode == 'normal' else 7)
    assert (root / 'mediacrawler_stderr.log').read_bytes() == (manifests[0].parent / 'mediacrawler_stderr.log').read_bytes()
    if mode == 'nonzero':
        assert any(x['role'] == 'primary' for x in record['exceptions'])
        assert 'private failure' not in manifests[0].read_text()


def test_diagnostics_setup_failure_does_not_truncate_prior_archive(tmp_path, monkeypatch):
    first = _CrawlerAttemptDiagnostics(tmp_path)
    _, original = first.log_paths()
    original.write_text('prior failure')
    first.finish()
    archived = first.directory / original.name
    original_mkdir = type(tmp_path).mkdir

    def unavailable(path, *args, **kwargs):
        if path.parent.name == 'crawler_attempts':
            raise OSError('unavailable')
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), 'mkdir', unavailable)
    second = _CrawlerAttemptDiagnostics(tmp_path)
    _, current = second.log_paths()
    current.write_text('new attempt')
    assert archived.read_text() == 'prior failure'
    assert current.read_text() == 'new attempt'


def test_copy_failure_keeps_current_root_logs_for_business_consumers(tmp_path, monkeypatch):
    from backend.audit_agent import crawler_adapter
    stderr = tmp_path / 'mediacrawler_stderr.log'
    stderr.write_text('old error')

    def copy_failed(*args, **kwargs):
        raise OSError('SECRET_NOT_FOR_MANIFEST')

    monkeypatch.setattr(crawler_adapter.shutil, 'copyfile', copy_failed)
    diagnostic = _CrawlerAttemptDiagnostics(tmp_path)
    stdout, current = diagnostic.log_paths()
    assert current == stderr
    stdout.write_text('new page receipt')
    current.write_text('new successful execution')
    diagnostic.finish()
    assert stderr.read_text() == 'new successful execution'
    assert stdout.read_text() == 'new page receipt'
    text = (diagnostic.directory / 'diagnostic.json').read_text()
    record = json.loads(text)
    assert record['archive_errors']
    assert record['stderr_markers'] == []
    assert 'SECRET' not in text


def test_next_attempt_preserves_logs_when_previous_finish_did_not_run(tmp_path):
    first = _CrawlerAttemptDiagnostics(tmp_path)
    _, stderr = first.log_paths()
    stderr.write_text('abruptly interrupted')
    second = _CrawlerAttemptDiagnostics(tmp_path)
    _, current = second.log_paths()
    current.write_text('resumed')
    assert (second.directory / 'previous_mediacrawler_stderr.log').read_text() == 'abruptly interrupted'
    assert stderr.read_text() == 'resumed'


@pytest.mark.parametrize('requested', ['relative-output', '~/attempt-output'])
def test_attempt_diagnostics_uses_normalized_business_root(handoff, monkeypatch, requested):
    from pathlib import Path
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler', subprocess.Popen)
    monkeypatch.chdir(handoff.tmp_path)
    expanduser = Path.expanduser
    expected = handoff.tmp_path / ('home-output' if requested.startswith('~') else requested)

    def isolated_expanduser(path):
        return expected if str(path) == requested and requested.startswith('~') else expanduser(path)

    monkeypatch.setattr(Path, 'expanduser', isolated_expanduser)
    handoff.run(save_root=Path(requested))
    manifests = list(expected.glob('crawler_attempts/*/diagnostic.json'))
    assert len(manifests) == 1
    assert (expected / 'mediacrawler_stderr.log').is_file()
    assert not (handoff.tmp_path / '~').exists()
