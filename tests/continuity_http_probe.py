"""Fresh-process main HTTP probe over the continuity fixture's actual databases.

TestClient is deliberately NOT used as a context manager: startup recovery and
background workers must not run against an in-flight UNKNOWN. Requests still
execute the unmodified main middleware, dependencies, routes and background tasks.
No auth/provider/route overrides are installed.
"""
import json
import os
from pathlib import Path
import sqlite3
import sys


def run_probe(output, stack, adapter, runs, phase):
    from backend.audit_agent.config import settings
    from test_startup_continuity_protocol import REAL_POPEN
    import subprocess

    root = output / 'http'
    root.mkdir(exist_ok=True, mode=0o700)
    aliases = root / 'data'
    aliases.mkdir(exist_ok=True)
    paths = {
        'audit_index.sqlite3': Path(adapter.job_store.db_path).resolve(),
        'investigation_creation.sqlite3': Path(stack['creation_store'].db_path).resolve(),
        'investigation.sqlite3': Path(stack['conversation'].store.db_path).resolve(),
    }
    for name, target in paths.items():
        assert target.is_file()
        alias = aliases / name
        if not alias.exists():
            alias.symlink_to(target)
        assert alias.resolve() == target
    for store in (adapter.ingestion_store, adapter.audit_result_store, adapter.crawler_account_store):
        assert Path(store.db_path).resolve() == paths['audit_index.sqlite3']
    runs = [stack['creation_store'].get_run_for_worker(r.id) for r in runs]
    spec = dict(phase=phase, paths={k: str(v) for k, v in paths.items()},
        runs=[dict(id=r.id, job=adapter.job_id_for_run(r.id), owner=r.owner_principal,
                   report=r.report_version_id) for r in runs])
    spec_path = root / f'{phase}-input.json'
    spec_path.write_text(json.dumps(spec))
    # Rebuild the environment from runner infrastructure only; never propagate keys.
    allow = ('PATH', 'PYTHONPATH', 'TMPDIR', 'LANG', 'FFMPEG_PATH', 'MEDIACRAWLER_DIR',
             'MEDIACRAWLER_APP_TEST_ROOT', 'MEDIACRAWLER_PYTHON', 'CRAWLER_LOGIN_PYTHON')
    env = {key: os.environ[key] for key in allow if key in os.environ}
    assert 'network_guard' in env.get('PYTHONPATH', ''), 'Use the isolated acceptance runner'
    env.update(PYTHON_DOTENV_DISABLED='1', PYTHONUNBUFFERED='1',
        APP_AUTH_MODE='required', APP_AUTH_COOKIE_SECURE='false',
        APP_AUTH_COOKIE_NAME='continuity_http', APP_AUTH_DB=str(paths['investigation_creation.sqlite3']),
        XHS_AUDIT_DATA_DIR=str(aliases), XHS_AUDIT_OUTPUTS_DIR=str(settings.outputs_dir),
        HERMES_HOME=str(root / 'hermes'), TASK_EXECUTION_CAPACITY='3', TASK_ANALYSIS_CAPACITY='3',
        REQUEST_SCHEDULER_DB=str(settings.request_scheduler_db))
    with (root / f'{phase}.log').open('w') as log:
        child = REAL_POPEN([sys.executable, str(Path(__file__).resolve()), str(spec_path)],
            env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            code = child.wait(timeout=90)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert code == 0, (root / f'{phase}.log').read_text()
    receipt = json.loads((root / f'{phase}-receipt.json').read_text())
    assert receipt['pid'] != os.getpid() and receipt['auth_mode'] == 'required'
    return receipt


def main(spec_path):
    spec = json.loads(spec_path.read_text())
    assert 'backend.main' not in sys.modules
    assert os.environ['APP_AUTH_MODE'] == 'required'
    from backend import main as api
    from backend.audit_agent.config import settings
    from backend.application_auth.middleware import ApplicationAuthMiddleware
    from backend.investigation_creation.principal import RequestPrincipalProvider
    from fastapi.testclient import TestClient

    assert settings.app_auth_mode == 'required'
    assert isinstance(api.principal_provider, RequestPrincipalProvider)
    assert any(m.cls is ApplicationAuthMiddleware for m in api.app.user_middleware)
    assert not api.app.dependency_overrides
    connections = {}
    for name, store, expected in (
        ('jobs', api.job_store, 'audit_index.sqlite3'),
        ('results', api.audit_result_store, 'audit_index.sqlite3'),
        ('ingestion', api.ingestion_store, 'audit_index.sqlite3'),
        ('accounts', api.crawler_account_store, 'audit_index.sqlite3'),
        ('reports', api.report_store, 'audit_index.sqlite3'),
        ('creation', api.investigation_creation_store, 'investigation_creation.sqlite3'),
        ('auth', api.auth_store, 'investigation_creation.sqlite3'),
        ('conversation', api.investigation_creation_conversation_service.store, 'investigation.sqlite3'),
    ):
        with sqlite3.connect(store.db_path) as db:
            actual = Path(db.execute('PRAGMA database_list').fetchone()[2]).resolve()
        assert actual == Path(spec['paths'][expected]), (name, actual)
        connections[name] = str(actual)
    admission = api.investigation_creation_store.admission
    assert admission.enabled and admission.auth_db == admission.db_path
    assert admission.account_db == Path(spec['paths']['audit_index.sqlite3'])
    checks = []
    clients = []
    anonymous = TestClient(api.app)

    def checked(client, method, url, expected, label, **kwargs):
        response = client.request(method, url, **kwargs)
        assert response.status_code == expected, (label, response.status_code, response.text[:1000])
        checks.append(dict(label=label, method=method, url=url, status=response.status_code))
        return response

    try:
        tokens = []
        for lane, run in enumerate(spec['runs']):
            client = TestClient(api.app)
            clients.append(client)
            login = checked(client, 'POST', '/api/auth/login', 200, f'login-{lane}',
                json=dict(username=f'continuity-{lane}', password='Offline-Only-593!'))
            assert login.json()['user']['id'] == run['owner']
            assert client.cookies.get(settings.app_auth_cookie_name)
            tokens.append(login.json()['csrf_token'])
            me = checked(client, 'GET', '/api/auth/me', 200, f'identity-{lane}')
            assert me.json()['user']['id'] == run['owner']
            assert me.headers['x-application-user'] == run['owner']

        for lane, run in enumerate(spec['runs']):
            path = f"/api/jobs/{run['job']}"
            own = checked(clients[lane], 'GET', path, 200, f'own-job-{lane}')
            assert own.json()['id'] == run['job']
            checked(anonymous, 'GET', path, 401, f'anonymous-job-{lane}')
            control = path + '/control'
            checked(anonymous, 'POST', control, 401, f'anonymous-control-{lane}', json={'action': 'stop_all'})
            for csrf in (None, 'incorrect-csrf'):
                denied = checked(clients[lane], 'POST', control, 403, f'csrf-{lane}-{csrf is None}',
                    json={'action': 'stop_all'}, headers={} if csrf is None else {'X-CSRF-Token': csrf})
                assert denied.json()['detail']['code'] == 'CSRF_VALIDATION_FAILED'
            for other, client in enumerate(clients):
                if other == lane:
                    continue
                checked(client, 'GET', path, 404, f'foreign-job-{other}-{lane}')
                checked(client, 'POST', control, 404, f'foreign-control-{other}-{lane}',
                    json={'action': 'stop_all'}, headers={'X-CSRF-Token': tokens[other]})
            if run['report']:
                report = f"/api/report-versions/{run['report']}"
                response = checked(clients[lane], 'GET', report, 200, f'own-report-{lane}')
                assert response.json()['report_version_id'] == run['report']
                checked(anonymous, 'GET', report, 401, f'anonymous-report-{lane}')
                for other, client in enumerate(clients):
                    if other != lane:
                        checked(client, 'GET', report, 404, f'foreign-report-{other}-{lane}')
        stop_status = None
        if spec['phase'] == 'stop':
            target = spec['runs'][0]
            before = {r['id']: api.investigation_creation_store.get_run_for_worker(r['id']).status.value
                      for r in spec['runs'][1:]}
            stopped = checked(clients[0], 'POST', f"/api/jobs/{target['job']}/control", 200, 'owner-stop',
                json={'action': 'stop_all'}, headers={'X-CSRF-Token': tokens[0], 'Idempotency-Key': 'isolated-unknown-cleanup'})
            assert stopped.json()['id'] == target['job']
            stop_status = stopped.json()['status']
            assert before == {r['id']: api.investigation_creation_store.get_run_for_worker(r['id']).status.value
                              for r in spec['runs'][1:]}
        receipt = dict(pid=os.getpid(), auth_mode=settings.app_auth_mode, transport='ASGI TestClient',
            startup_executed=False, dependency_overrides=False, connections=connections, checks=checks,
            phase=spec['phase'], stop_status=stop_status, stop_target=spec['runs'][0]['job'] if spec['phase'] == 'stop' else None)
        spec_path.with_name(f"{spec['phase']}-receipt.json").write_text(json.dumps(receipt, indent=2))
    finally:
        for client in clients + [anonymous]:
            client.close()


if __name__ == '__main__':
    main(Path(sys.argv[1]))
