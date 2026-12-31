"""Recovery after scheduler exit or a failed batch follower."""

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from mdclaw import _node
from mdclaw._envelope import next_step
from mdclaw.node.owner import owner_liveness
from mdclaw.rounds import batch, driver
from mdclaw.rounds.scheme import RoundsError
from mdclaw.slurm.node_sync import _stamp_slurm_on_node, _sync_slurm_state_to_node
from tests.test_dag_recovery_guards import _block_failure_write
from tests.test_envelope import _tools
from tests.test_md_run_guard import _cli
from tests.test_water_route_constraints import _zinc_study


@pytest.mark.parametrize("planned,fixed", [("implicit", "vacuum"), ("vacuum", "implicit")])
def test_fixed_dry_route_takes_precedence(tmp_path, capsys, planned, fixed):
    opts = _zinc_study(tmp_path, planned, solvent_type=fixed, keep_waters="none")
    job, node = opts["job_dir"], opts["node_id"]
    command = next_step(job, node, _tools())["run_command"]
    code, result = _cli(shlex.split(command)[1:] + ["--no-process-proteins"], capsys)
    assert code == 0, result
    assert result["solvent_type"] == fixed
    assert ("--implicit-solvent GBn2" in result["next"]["run_command"]) == (fixed == "implicit")


def test_resume_ends_when_scheduler_cannot_seal(tmp_path, monkeypatch):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prod")["node_id"]
    assert not _stamp_slurm_on_node(job, node, "321", script_file="s", stdout_log="o", stderr_log="e")
    _block_failure_write(monkeypatch, Path(job, "nodes", node, "node.json"))
    calls = []

    def check(job_id, **kwargs):
        calls.append(job_id)
        assert len(calls) == 1, "polling a terminal job again"
        warning = _sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id=job_id)
        assert warning and "could not fail" in warning
        return {"success": True, "state": "FAILED", "warnings": [warning]}

    monkeypatch.setattr(driver, "_CHECK_JOB", check)
    stub = SimpleNamespace(job_dir=job, slurm_output_dir=job,
                           round_summary=lambda _: {"latest": {}, "policy": None})
    stub._wait_for_jobs = lambda ids: driver._Driver._wait_for_jobs(stub, ids)
    with pytest.raises(RoundsError):
        driver._Driver._wait_for_nodes(stub, [node], 1)
    assert calls == ["321"]


@pytest.mark.parametrize("problem", ["keyboard", "one_write", "persistent"])
def test_follower_failure_remains_recoverable(tmp_path, monkeypatch, problem):
    job = str(tmp_path / "job")
    meta = {"scheme": {"scheme_id": "rep", "role": "segment"}}
    nodes = [_node.create_node(job, "prod", _metadata=meta)["node_id"] for _ in range(2)]
    _node.complete_node(job, nodes[0], artifacts={})
    follower = nodes[1]

    def crash(job_dir, node_id, **kwargs):
        _node.begin_node(job_dir, node_id)
        if problem == "keyboard":
            raise KeyboardInterrupt
        raise RuntimeError("segment failed")

    monkeypatch.setattr(batch, "resolve_tool", lambda _: (crash, None))
    if problem == "keyboard":
        with pytest.raises(KeyboardInterrupt):
            batch.run_segment_batch(job, nodes)
    else:
        faults = _block_failure_write(monkeypatch, Path(job, "nodes", follower, "node.json"),
                                      once=problem == "one_write")
        result = batch.run_segment_batch(job, nodes)
        assert faults
        if problem == "persistent":
            assert not result["success"]
            assert owner_liveness(job, follower)["alive"] is False
            return
        assert result["failed"] == 1
    assert _node.read_node(job, follower)["status"] == "failed"
