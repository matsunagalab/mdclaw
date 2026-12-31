"""Failure recording keeps the worker's claim but never revalidates a stage."""

import json
import sys
from pathlib import Path

import pytest

from mdclaw._node import read_node
from mdclaw.node.lifecycle import update_workflow_state
from mdclaw.node.owner import read_owner
from mdclaw.rounds import driver
from mdclaw.rounds.scheme import setup_rounds
from mdclaw.slurm.node_sync import _stamp_slurm_on_node, _sync_slurm_state_to_node
from tests.test_md_run_guard import _cli
from tests.test_rounds import _job_with_eq, _scheme, periodic_triple  # noqa: F401
from tests.test_rounds_mps import fake_slurm  # noqa: F401
from tests.test_water_route_constraints import _zinc_study


def _assert_failed(job, node):
    data = read_node(str(job), node)
    assert data["status"] == "failed"
    assert read_owner(str(job), node) is None
    path = Path(job, "nodes", node, data["artifacts"]["failure"])
    manifest = json.loads(path.read_text())
    assert manifest["node_status_after"] == "failed"
    assert "node_recording_error" not in manifest
    assert data["metadata"]["failure_code"] == manifest["code"]
    return manifest


@pytest.mark.parametrize("action", ["abandon", "worker", "scheduler"])
def test_bad_legacy_condition_does_not_block_failure_recording(tmp_path, monkeypatch, capsys, action):
    opts = _zinc_study(tmp_path, "explicit")
    job, node = opts["job_dir"], opts["node_id"]
    path = Path(job, "nodes", node, "node.json")
    data = read_node(job, node)
    data["conditions"]["keep_waters"] = "alll"  # accepted by earlier versions
    path.write_text(json.dumps(data))
    if action == "abandon":
        result = update_workflow_state(job, node, abandon=True, reason="replace unusable conditions")
        assert result["success"] and result["abandon_result"]["status"] == "failed"
        code = "node_abandoned"
    else:
        assert not _stamp_slurm_on_node(job, node, "20001", script_file="s", stdout_log="o", stderr_log="e")
        if action == "worker":
            monkeypatch.setenv("SLURM_JOB_ID", "20001")
            status, result = _cli(["--job-dir", job, "--node-id", node, "prepare_complex",
                                   "--no-process-proteins", "--keep-waters", "none"], capsys)
            assert status == 1 and result["code"] == "invalid_parameter_value"
            code = result["code"]
        else:
            _sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id="20001")
            code = "slurm_failed"
    assert _assert_failed(job, node)["code"] == code


def test_launcher_exit_after_begin_seals_policy_before_releasing_owner(
    tmp_path, periodic_triple, monkeypatch, fake_slurm,  # noqa: F811
):
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    policy = {"pcoord": [{"type": "distance", "name": "d",
                          "selection_group1": "name C1", "selection_group2": "name C2"}],
              "bins": {"edges": [[0.5, 1.0, 1.5]]}, "walkers_per_bin": 2,
              "target": {"pcoord_ranges": [[2.5, None]]}}
    spec = _scheme(eq, policy="we_resample", initial_weights="uniform", policy_args=policy)
    assert setup_rounds(str(job), spec)["success"]
    launcher = tmp_path / "launcher"
    launcher.write_text(f"#!{sys.executable}\n" + """
import os
from mdclaw import _node, _cli
begin = _node.begin_node
def stop_after_begin(job_dir, node_id):
    begin(job_dir, node_id)
    os._exit(137)
_node.begin_node = stop_after_begin
_cli.main()
""")
    launcher.chmod(0o755)
    monkeypatch.setattr(driver, "_launcher_path", lambda: launcher)
    monkeypatch.setattr(driver, "_POLICY_MODE", "launcher")
    result = driver.run_rounds(str(job), "rep", max_rounds=1, executor="mps")
    assert result["code"] == "rounds_policy_failed"
    manifest = _assert_failed(job, "analyze_rep_r0001")
    assert manifest["code"] == "unhandled_exception"
    assert "137" in " ".join(manifest["errors"])
    monkeypatch.setattr(driver, "_POLICY_MODE", "inprocess")
    retry = driver.run_rounds(str(job), "rep", max_rounds=1, executor="mps")
    assert retry["success"], retry


def test_abandon_does_not_report_an_unwritten_transition(tmp_path, monkeypatch):
    from mdclaw.node import failure

    opts = _zinc_study(tmp_path, "explicit")
    job, node = opts["job_dir"], opts["node_id"]

    def interrupted(*args, **kwargs):
        raise OSError("status write interrupted")

    monkeypatch.setattr(failure, "_finalize_failed_node", interrupted)
    result = update_workflow_state(job, node, abandon=True)
    assert not result["success"] and result["code"] == "node_abandon_refused"
    assert "status write interrupted" in result["errors"][0]
    assert read_node(job, node)["status"] == "pending"
    path = Path(job, "nodes", node, "artifacts", "failure", "latest", "failure_manifest.json")
    assert json.loads(path.read_text())["node_status_after"] == "pending"
