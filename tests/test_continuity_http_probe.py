"""Small real-confirmation HTTP probe; full publication is covered by six groups."""
from continuity_http_probe import run_probe
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_transaction_business_continuity import confirm_private_users


def test_required_main_http_on_three_confirmed_private_users(creation_stack, content, monkeypatch, tmp_path):
    adapter, _ = confirm_private_users(creation_stack, content, monkeypatch, tmp_path, 3, 'round1')
    output = tmp_path / 'http-evidence'
    output.mkdir()
    receipt = run_probe(output, creation_stack, adapter, creation_stack['continuity_runs'], 'before')
    assert len([c for c in receipt['checks'] if c['label'].startswith('foreign-control-')]) == 6
    assert receipt['startup_executed'] is False


def test_http_owner_stop_only_cancels_target_admission(creation_stack, content, monkeypatch, tmp_path):
    adapter, _ = confirm_private_users(creation_stack, content, monkeypatch, tmp_path, 3, 'round1')
    runs = creation_stack['continuity_runs']
    # Match the Job binding normally recorded by the worker before HTTP control.
    for run in runs:
        creation_stack['creation_store'].admission.bind_job(run.id, adapter.job_id_for_run(run.id))
    output = tmp_path / 'http-stop-evidence'
    output.mkdir()
    receipt = run_probe(output, creation_stack, adapter, runs, 'stop')
    assert receipt['stop_target'] == adapter.job_id_for_run(runs[0].id)
    admission = creation_stack['creation_store'].admission
    assert admission.for_task(runs[0].id)['decision'] == 'CANCELLED'
    assert all(admission.for_task(run.id)['decision'] == 'OPEN' for run in runs[1:])
