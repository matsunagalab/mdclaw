"""An MPS slot's submission controls all segments dispatched in that task."""

import os
import subprocess
import sys

import pytest

from mdclaw._node import read_node
from mdclaw.node.owner import read_owner
from mdclaw.rounds.batch import run_segment_batch
from mdclaw.rounds.driver import run_rounds
from mdclaw.rounds.scheme import segment_node_id, setup_rounds
from mdclaw.slurm import mps
from mdclaw.slurm.node_sync import _stamp_slurm_on_node
from tests.test_rounds import STAGE_ARGS, _job_with_eq, _scheme, periodic_triple  # noqa: F401
from tests.test_slurm_server import _mock_run_command
from tests.test_water_refusal_ownership import _other_owner


@pytest.fixture
def revoked_batch(tmp_path, periodic_triple, monkeypatch):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")
    for key in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    monkeypatch.setattr("mdclaw.slurm._base.check_external_tool", lambda name: True)
    monkeypatch.setattr("mdclaw.node.owner.slurm_job_alive", lambda _: None)

    def scheduler(cmd, **kwargs):
        if cmd[0] == "sbatch":
            return _mock_run_command(stdout="Submitted batch job 99999\n")
        if cmd[0] == "scancel":
            raise subprocess.TimeoutExpired(cmd, timeout=1)
        raise AssertionError(cmd)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    jd, eq = _job_with_eq(tmp_path, periodic_triple)
    assert setup_rounds(str(jd), _scheme(eq))["success"]
    tasks = []
    submit, stamp = mps.submit_mps_job, mps._stamp_slurm_on_node

    def submission(**kwargs):
        tasks.extend(kwargs["tasks"])
        result = submit(**kwargs)
        assert not result["success"] and result["slurm_job_id"] == "99999", result
        return result

    def fail_last(job, node, *args, **kwargs):
        if node == segment_node_id("rep", 1, 3):
            return "last registration failed"
        return stamp(job, node, *args, **kwargs)

    monkeypatch.setattr(mps, "submit_mps_job", submission)
    monkeypatch.setattr(mps, "_stamp_slurm_on_node", fail_last)
    run = run_rounds(str(jd), "rep", max_rounds=1, executor="mps", mps_segments_per_task=2)
    assert run["code"] == "rounds_submit_failed"
    nodes = [segment_node_id("rep", 1, i) for i in (1, 2)]
    assert all(read_node(str(jd), nid)["status"] == "pending" for nid in nodes)
    return str(jd), nodes, tasks[0]["command"]


def test_revoked_batch_cannot_start_a_later_segment(revoked_batch):
    job, nodes, command = revoked_batch
    before = [read_node(job, nid) for nid in nodes]
    assert command.argv[:2] == ("mdclaw", "run_segment_batch")
    argv = list(command.argv[1:])
    index = argv.index("--platform") + 1
    assert argv[index] == "CUDA"
    argv[index] = "Reference"
    worker = subprocess.run([sys.executable, "-m", "mdclaw._cli", *argv], capture_output=True, text=True,
                            env=dict(os.environ, SLURM_JOB_ID="99999"), timeout=60)
    assert [read_node(job, nid) for nid in nodes] == before, worker.stdout
    assert worker.returncode != 0 and "node_already_running" in worker.stdout
    assert all(read_owner(job, nid) is None for nid in nodes)


def test_stale_slot_cannot_take_resubmitted_or_completed_leader(revoked_batch, monkeypatch):
    from mdclaw._node import begin_node, complete_node

    job, nodes, _ = revoked_batch
    assert not _stamp_slurm_on_node(job, nodes[0], "100000", script_file="s", stdout_log="o",
                                    stderr_log="e", mps_slot=0)
    monkeypatch.setenv("SLURM_JOB_ID", "100000")
    begin_node(job, nodes[0])
    complete_node(job, nodes[0], artifacts={})
    monkeypatch.setenv("SLURM_JOB_ID", "99999")
    result = run_segment_batch(job, nodes, stage_args=STAGE_ARGS)
    assert read_node(job, nodes[1])["status"] == "pending"
    assert result["code"] == "node_already_running"


def test_batch_cannot_overwrite_live_follower_owner(revoked_batch):
    job, nodes, _ = revoked_batch
    with _other_owner(job, nodes[1], pending=True) as owner:
        result = run_segment_batch(job, nodes, stage_args=STAGE_ARGS)
        assert read_node(job, nodes[1])["status"] == "pending"
        assert read_owner(job, nodes[1])["pid"] == owner.pid
        assert result["code"] == "node_already_running"


@pytest.mark.parametrize("sync", [False, True])
def test_granted_batch_runs_even_after_scheduler_reports_running(revoked_batch, monkeypatch, sync):
    from mdclaw.slurm.node_sync import _sync_slurm_state_to_node

    job, nodes, _ = revoked_batch
    assert not _stamp_slurm_on_node(job, nodes[0], "100000", script_file="s", stdout_log="o",
                                    stderr_log="e", mps_slot=0)
    monkeypatch.setenv("SLURM_JOB_ID", "100000")
    if sync:
        assert not _sync_slurm_state_to_node(job, nodes[0], "RUNNING", slurm_job_id="100000")
    result = run_segment_batch(job, nodes, stage_args=STAGE_ARGS, platform="Reference")
    assert result["success"] and result["completed"] == len(nodes), result
    assert all(read_node(job, n)["status"] == "completed" for n in nodes)


def test_manual_batch_in_interactive_allocation(tmp_path, periodic_triple, monkeypatch):  # noqa: F811
    from mdclaw.rounds.driver import _Driver
    from mdclaw.rounds.plan import first_round_plan
    from mdclaw.rounds.scheme import read_scheme

    job, eq = _job_with_eq(tmp_path, periodic_triple)
    assert setup_rounds(str(job), _scheme(eq))["success"]
    scheme = read_scheme(str(job), "rep")
    driver = _Driver(str(job), scheme, executor="mps", platform=None, device_index=None,
                     mps_tasks_per_gpu=8, mps_gpus=1, mps_time_limit="01:00:00",
                     mps_poll_seconds=30, slurm_output_dir=None)
    nodes = driver.create_segments(1, first_round_plan(scheme), None)
    monkeypatch.setenv("SLURM_JOB_ID", "321")
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    result = run_segment_batch(str(job), nodes, stage_args=STAGE_ARGS, platform="Reference")
    assert result["success"] and result["completed"] == len(nodes), result
