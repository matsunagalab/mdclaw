"""A partial MPS submission must never grant execution to an early worker."""

import pytest

from mdclaw import _node
from mdclaw.slurm import mps, node_sync
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_slurm_submit_uncertain import _Slurm


@pytest.mark.parametrize("separate_dirs", [False, True])
@pytest.mark.parametrize("phase", ["half", "full", "tracker", "normal"])
def test_mps_registration_is_a_group_decision(tmp_path, monkeypatch, separate_dirs, phase):
    tasks = []
    for i in range(2):
        job = str(tmp_path / f"job-{i if separate_dirs else 0}")
        node = _node.create_node(job, "prod")["node_id"]
        cmd = f"mdclaw --job-dir {job} --node-id {node} run_production --platform CUDA"
        tasks.append(dict(job_dir=job, node_id=node, command=cmd))
    nodes = [(task["job_dir"], task["node_id"]) for task in tasks]
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    # Simulate a worker that reached its wait deadline on a slow submitter.
    monkeypatch.setattr(node_sync, "_submission_wait_seconds", lambda _: 0)
    original = mps._stamp_slurm_on_node

    def stamp(*args, **kwargs):
        if kwargs["mps_slot"] == 1 and phase == "half":
            with monkeypatch.context() as worker:
                worker.setenv("SLURM_JOB_ID", "141980")
                worker.setenv("MDCLAW_MPS_SLOT", "0")
                with pytest.raises(_node.NodeAlreadyRunningError):
                    _node.begin_node(*nodes[0])
            raise KeyboardInterrupt
        outcome = original(*args, **kwargs)
        if kwargs["mps_slot"] == 1 and phase == "full":
            assert outcome is None
            raise KeyboardInterrupt
        return outcome

    def interrupt(record):
        raise KeyboardInterrupt

    monkeypatch.setattr(mps, "_stamp_slurm_on_node", stamp)
    if phase == "tracker":
        monkeypatch.setattr(mps, "_append_job_record", interrupt)
    if phase == "normal":
        assert mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["success"]
    else:
        with pytest.raises(KeyboardInterrupt):
            mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    monkeypatch.setenv("SLURM_JOB_ID", "141980")
    for slot, target in enumerate(nodes):
        monkeypatch.setenv("MDCLAW_MPS_SLOT", str(slot))
        node = _node.read_node(*target)
        assert "slurm_submission_intent_id" not in node["metadata"]
        if phase == "half":
            assert node["status"] == "pending"
            with pytest.raises(_node.NodeAlreadyRunningError):
                _node.begin_node(*target)
        else:
            assert node["status"] == "queued"
            _node.begin_node(*target)
            _node.complete_node(*target, artifacts={})
