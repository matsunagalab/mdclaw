"""A recovery recommendation must reflect the durable node state."""

import json
import os
import shlex
from pathlib import Path

import pytest

from mdclaw import _envelope, _node
from mdclaw.node.owner import read_owner
from mdclaw.rounds.driver import run_rounds
from mdclaw.rounds.scheme import setup_rounds
from mdclaw.slurm.node_sync import _stamp_slurm_on_node, _sync_slurm_state_to_node
from tests.test_envelope import _tools
from tests.test_job_solvent_route import _job
from tests.test_md_run_guard import _cli
from tests.test_rounds import _job_with_eq, _owner, _round_one_running, _scheme, periodic_triple  # noqa: F401
from tests.test_water_route_constraints import _zinc_study


def test_stale_parent_cannot_suggest_vacuum(tmp_path, monkeypatch):
    job, prep = _job(tmp_path, "explicit")
    pending = _node.read_node(job, prep)
    _node.complete_node(job, prep, artifacts={}, metadata={"prep_solvent_type": "implicit"})
    topo = _node.create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    read = _envelope._read_node
    monkeypatch.setattr(_envelope, "_read_node", lambda jd, nid: pending if nid == prep else read(jd, nid))
    step = _envelope.next_step(job, topo, _tools())
    assert step["action"] == "repair" and "run_command" not in step


@pytest.mark.parametrize("mode", ["all", "none"])
def test_fixed_retention_survives_next_command(tmp_path, capsys, mode):
    opts = _zinc_study(tmp_path, "explicit", keep_waters=mode)
    job, prep = opts["job_dir"], opts["node_id"]
    step = _envelope.next_step(job, prep, _tools())
    code, result = _cli(shlex.split(step["run_command"])[1:] + ["--no-process-proteins"], capsys)
    assert code == 0, result
    assert result["keep_waters"] == mode
    assert result["crystal_waters"]["kept_count"] == int(mode == "all")


def _block_failure_write(monkeypatch, path, *, once=False):
    replace = os.replace
    faults = []

    def interrupt(src, dst, *args, **kwargs):
        if Path(dst) == path and (not once or not faults) and json.loads(Path(src).read_text())["status"] == "failed":
            faults.append(path)
            raise OSError("interrupted failure write")
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", interrupt)
    return faults


@pytest.mark.parametrize("state", ["FAILED", "COMPLETED"])
@pytest.mark.parametrize("problem", ["index", "node"])
def test_slurm_reports_unwritten_failure(tmp_path, monkeypatch, state, problem):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prod")["node_id"]
    assert not _stamp_slurm_on_node(job, node, "234", script_file="s", stdout_log="o", stderr_log="e")
    if problem == "index":
        read = Path.read_text

        def read_index(path, *args, **kwargs):
            if path == Path(job, "progress.json"):
                raise PermissionError("cannot read index")
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_index)
    else:
        _block_failure_write(monkeypatch, Path(job, "nodes", node, "node.json"))
    warning = _sync_slurm_state_to_node(job, node, state, slurm_job_id="234")
    assert _node.read_node(job, node)["status"] == "queued"
    assert warning and "could not fail" in warning and "marked failed" not in warning


@pytest.mark.parametrize("problem", ["keyboard", "one_write"])
def test_interrupted_policy_can_resume(tmp_path, monkeypatch, periodic_triple, problem):  # noqa: F811
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    policy = {"pcoord": [{"type": "distance", "name": "d",
                          "selection_group1": "name C1", "selection_group2": "name C2"}],
              "bins": {"edges": [[0.5, 1.0, 1.5]]}, "walkers_per_bin": 2,
              "target": {"pcoord_ranges": [[2.5, None]]}}
    spec = _scheme(eq, policy="we_resample", initial_weights="uniform", policy_args=policy)
    assert setup_rounds(str(job), spec)["success"]
    node = "analyze_rep_r0001"
    begin = _node.begin_node

    def stop(job_dir, node_id):
        begin(job_dir, node_id)
        if node_id == node:
            if problem == "keyboard":
                raise KeyboardInterrupt
            raise RuntimeError("policy crashed")

    with monkeypatch.context() as ctx:
        ctx.setattr(_node, "begin_node", stop)
        if problem == "keyboard":
            with pytest.raises(KeyboardInterrupt):
                run_rounds(str(job), "rep", max_rounds=1, platform="Reference")
        else:
            faults = _block_failure_write(ctx, job / "nodes" / node / "node.json", once=True)
            result = run_rounds(str(job), "rep", max_rounds=1, platform="Reference")
            assert faults and not result["success"]
    assert _node.read_node(str(job), node)["status"] == "failed"
    assert read_owner(str(job), node) is None
    assert run_rounds(str(job), "rep", max_rounds=1, platform="Reference")["success"]


def test_stale_recovery_requires_a_durable_failure(tmp_path, monkeypatch, periodic_triple):  # noqa: F811
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    _, created = _round_one_running(job, eq)
    node = created[0]
    _owner(job, node, age_seconds=3600)
    with monkeypatch.context() as ctx:
        faults = _block_failure_write(ctx, job / "nodes" / node / "node.json")
        result = run_rounds(str(job), "rep", max_rounds=1, platform="Reference")
    assert faults and not result["success"] and not result["recovered"]
    assert _node.read_node(str(job), node)["status"] == "running"
    assert run_rounds(str(job), "rep", max_rounds=1, platform="Reference")["success"]
