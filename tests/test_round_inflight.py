"""A packed leader can seal before its worker takes the next segment."""

import subprocess

import pytest

from mdclaw import _node
from mdclaw.node.lifecycle import _node_reservation, allocation_end_path
from mdclaw.rounds import driver
from mdclaw.slurm import _base, mps
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_round_reservation_recovery import allocation as allocation, job as job
from tests.test_slurm_submit_uncertain import _proc


@pytest.fixture
def packed(allocation, monkeypatch, request):
    runner, nodes, _, slurm = allocation
    jd = runner.job_dir
    task = dict(command=runner._batch_command(nodes), job_dir=jd, node_id=nodes[0], batch_node_ids=nodes)
    result = mps.submit_mps_job(tasks=[task], output_dir=runner.slurm_output_dir)
    assert result["success"], result
    sid = result["slurm_job_id"]

    def finish(member):
        with monkeypatch.context() as worker:
            worker.setenv("SLURM_JOB_ID", sid)
            worker.setenv("MDCLAW_MPS_SLOT", "0")
            with _node_reservation(jd, member, mps_batch=tuple(nodes)):
                _node.begin_node(jd, member)
                if member == nodes[0] and getattr(request, "param", None) == "failed":
                    _node.fail_node(jd, member, errors=["stage failed"])
                else:
                    _node.complete_node(jd, member, artifacts={})

    finish(nodes[0])
    end = allocation_end_path(jd, _node.read_node(jd, nodes[0])["metadata"])
    assert not end.exists()
    assert not _node.read_node(jd, nodes[1])["metadata"].get("slurm_submission_intent_id")

    def retry(tasks, **kwargs):
        assert end.is_file(), "another allocation can still claim the follower"
        assert [t["node_id"] for t in tasks] == nodes[1:]
        return {"success": False, "code": "stop_at_retry"}

    monkeypatch.setattr(driver, "_SUBMIT_MPS", retry)
    return jd, nodes[1], slurm, sid, finish, end


def test_worker_can_finish_while_resumed_driver_waits(packed, monkeypatch):
    jd, follower, slurm, sid, finish, end = packed
    slurm.states[sid] = "RUNNING"

    def advance(_):
        assert slurm.states[sid] == "RUNNING" and not end.exists()
        finish(follower)
        slurm.states[sid] = "COMPLETED"

    monkeypatch.setattr(driver, "_SLEEP", advance)
    result = driver.run_rounds(jd, "rep", executor="mps", max_rounds=1)
    assert result["success"] and result["segments_run"] == 0
    assert end.is_file() and _node.read_node(jd, follower)["status"] == "completed"


@pytest.mark.parametrize("state", ["REVOKED", "expired", "offline", "write_error"])
def test_retry_needs_durable_retirement(packed, monkeypatch, state):
    jd, follower, slurm, sid, _, end = packed
    slurm.states[sid] = "REVOKED"
    if state in {"expired", "offline"}:
        def scheduler(cmd, **kwargs):
            if cmd[:2] == ["squeue", "-h"] and state == "expired":
                return _proc("")
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(_base, "run_command", scheduler)
        monkeypatch.setattr(driver, "_SLEEP", lambda _: None)
    if state == "write_error":
        def fail(*args):
            raise OSError("cannot persist allocation end")

        monkeypatch.setattr("mdclaw.slurm.node_sync.retire_allocation", fail)

    result = driver.run_rounds(jd, "rep", executor="mps", max_rounds=1)
    if state in {"offline", "write_error"}:
        assert result["code"] in {"rounds_slurm_unavailable", "rounds_job_invalid"}
        assert not end.exists()
    else:
        assert "stop_at_retry" in result["message"]
    assert _node.read_node(jd, follower)["status"] == "pending"


def test_local_resume_cannot_take_a_live_follower(packed):
    jd, follower, *_ = packed
    result = driver.run_rounds(jd, "rep", executor="local", max_rounds=1)
    assert result["code"] == "rounds_round_in_progress"
    assert _node.read_node(jd, follower)["status"] == "pending"


@pytest.mark.parametrize("packed", ["failed"], indirect=True)
def test_retry_of_failed_leader_does_not_free_the_batch(allocation, packed):
    runner, nodes, *_ = allocation
    jd, follower, *_ = packed
    runner._retry_segment(nodes[0], 1, 1, 1)
    result = driver.run_rounds(jd, "rep", executor="local", max_rounds=1)
    assert result["code"] == "rounds_round_in_progress"
    assert _node.read_node(jd, follower)["status"] == "pending"
