"""An accepted Slurm job loses every slot when registration rolls back."""

import subprocess
from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, begin_node, complete_node, create_node, read_node
from mdclaw.node import progress
from mdclaw.node.owner import read_owner
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_slurm_server import _mock_run_command, _mps_tasks


@pytest.fixture(autouse=True)
def _scheduler(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(name, raising=False)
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


@pytest.mark.parametrize("kind", ["array", "mps", "single"])
@pytest.mark.parametrize("fault", ["before_stamp", "sync_progress"])
def test_late_workers_after_registration_failure(tmp_path, monkeypatch, kind, fault):
    jobs = [str(tmp_path / f"job{i}") for i in range(1 if kind == "single" else 3)]
    for job in jobs:
        assert create_node(job, "prod")["node_id"] == "prod_001"
    # In a group, task 0 is registered, task 1 fails and task 2 has only
    # a reservation. A successful sbatch issued IDs to all three.
    failing = jobs[0 if kind == "single" else 1]
    if fault == "sync_progress":
        lock = progress.file_lock

        def fail_lock(path, *args, **kwargs):
            if Path(path) == Path(failing) / "progress.lock":
                raise OSError("progress unavailable")
            return lock(path, *args, **kwargs)

        monkeypatch.setattr(progress, "file_lock", fail_lock)
    else:
        from mdclaw.slurm import mps, submit

        module = mps if kind == "mps" else submit
        stamp = module._stamp_slurm_on_node

        def fail_stamp(job_dir, *args, **kwargs):
            if job_dir == failing:
                return "cannot register this slot"
            return stamp(job_dir, *args, **kwargs)

        monkeypatch.setattr(module, "_stamp_slurm_on_node", fail_stamp)
    if kind == "single":
        result = submit_job(script="echo test", job_dir=failing, node_id="prod_001", output_dir=str(tmp_path))
    else:
        submit_group = submit_mps_job if kind == "mps" else submit_array_job
        result = submit_group(tasks=_mps_tasks(jobs), output_dir=str(tmp_path))
    assert not result["success"] and result["slurm_job_id"] == "99999", result
    assert any("scancel" in warning for warning in result["warnings"])
    for idx, job in enumerate(jobs):
        before = read_node(job, "prod_001")
        assert before["status"] == "pending"
        assert "slurm_submission_intent_id" not in before["metadata"]
        with monkeypatch.context() as worker:
            worker.setenv("SLURM_JOB_ID", "99999")
            if kind == "array":
                worker.setenv("SLURM_ARRAY_JOB_ID", "99999")
                worker.setenv("SLURM_ARRAY_TASK_ID", str(idx))
                worker.setenv("SLURM_JOB_ID", str(100001 + idx))
            with pytest.raises(NodeAlreadyRunningError):
                begin_node(job, "prod_001")
        assert read_node(job, "prod_001") == before
        assert read_owner(job, "prod_001") is None
        # A fresh local run can still use the released slot.
        begin_node(job, "prod_001")
        complete_node(job, "prod_001", artifacts={})
