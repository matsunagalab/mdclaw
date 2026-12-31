"""Resume a real MPS round across registration and tracker publication gaps."""

import subprocess

import pytest

from mdclaw import _node
from mdclaw.rounds import driver, scheme
from mdclaw.slurm import _base, monitor, mps, tracker
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_mps_group_recovery import _JOB, _stop_submitter
from tests.test_round_boundaries import _create_first_round, _member, job as job
from tests.test_slurm_submit_uncertain import _Slurm, _proc


@pytest.fixture
def allocation(job, monkeypatch):
    root, _ = job()
    _create_first_round(root)
    runner = driver._Driver(root, scheme.read_scheme(root, "rep"), executor="mps", platform=None,
                            device_index=None, mps_tasks_per_gpu=2, mps_gpus=1, mps_time_limit="01:00:00",
                            mps_poll_seconds=5, slurm_output_dir=None)
    nodes = [_member(1, i) for i in (1, 2)]
    tasks = [dict(node_id=n, job_dir=root, command=runner._segment_command(n)) for n in nodes]
    slurm = _Slurm(None)
    monkeypatch.setattr(_base, "run_command", slurm)
    monkeypatch.setattr(driver, "_SLEEP", lambda *_: pytest.fail("polled a settled job again"))
    return runner, nodes, tasks, slurm


@pytest.mark.parametrize("phase", ["before-stamp0", "after-stamp0"])
def test_resume_revokes_once_before_new_submission(allocation, monkeypatch, phase):
    runner, nodes, tasks, _ = allocation
    _stop_submitter(tasks, runner.slurm_output_dir, phase)
    checked = []

    def observe(**kwargs):
        checked.append(kwargs["node_id"])
        return monitor.check_job(**kwargs)

    monkeypatch.setattr(driver, "_CHECK_JOB", observe)
    monkeypatch.setattr(driver, "_SUBMIT_MPS", lambda **kw: pytest.fail("resubmitted before reconciliation"))
    result = driver.run_rounds(runner.job_dir, "rep", executor="mps", max_rounds=1)
    assert checked == [nodes[0]]
    assert result["code"] == "rounds_job_invalid"
    assert _JOB in result["next_action"] and "cancel" in result["next_action"].lower()
    assert "run_rounds" in result["next_action"] and "submit_mps_job" not in result["next_action"]
    for slot, node in enumerate(nodes):
        current = _node.read_node(runner.job_dir, node)
        assert current["status"] == "pending"
        assert _JOB in current["metadata"]["cleared_slurm_job_ids"]
        assert "slurm_submission_intent_id" not in current["metadata"]
        with monkeypatch.context() as worker:
            worker.setenv("SLURM_JOB_ID", _JOB)
            worker.setenv("MDCLAW_MPS_SLOT", str(slot))
            with pytest.raises(_node.NodeAlreadyRunningError):
                _node.begin_node(runner.job_dir, node)


@pytest.mark.parametrize("reply", ["unavailable", "adopted", "absent"])
def test_resume_marker_before_submit(allocation, monkeypatch, reply):
    runner, nodes, tasks, slurm = allocation
    slurm.sbatch_stderr = _Slurm().sbatch_stderr
    result = mps.submit_mps_job(tasks=tasks, output_dir=runner.slurm_output_dir)
    assert result["code"] == "slurm_submit_uncertain"
    if reply == "unavailable":
        def offline(*args, **kwargs):
            raise OSError("controller unavailable")

        monkeypatch.setattr(_base, "run_command", offline)
    if reply == "adopted":
        slurm.queue = f"{_JOB}|{slurm.marker()}\n"
        slurm.states[_JOB] = "FAILED"

    def retry(**kwargs):
        assert reply != "unavailable"
        for node in nodes:
            current = _node.read_node(runner.job_dir, node)
            assert "slurm_submission_intent_id" not in current["metadata"]
            assert current["status"] == ("failed" if reply == "adopted" else "pending")
        return {"success": False, "code": "stop_before_retry"}

    monkeypatch.setattr(driver, "_SUBMIT_MPS", retry)
    response = driver.run_rounds(runner.job_dir, "rep", executor="mps", max_rounds=1)
    if reply == "unavailable":
        assert response["code"] == "rounds_slurm_unavailable"
        assert "check_job" in response["next_action"]
        assert all(_node.read_node(runner.job_dir, n)["metadata"]["slurm_submission_intent_id"] for n in nodes)
    else:
        assert "stop_before_retry" in response["message"]
    assert len(slurm.scripts) == 1


@pytest.mark.parametrize("phase,count", [("before-track0", 0), ("sparse", 1), ("after-track0", 1), ("after-track1", 2)])
@pytest.mark.parametrize("observation", ["expired", "offline", "FAILED", "RUNNING"])
def test_one_observation_uses_the_committed_roster(allocation, monkeypatch, phase, count, observation):
    runner, nodes, tasks, slurm = allocation
    _stop_submitter(tasks, runner.slurm_output_dir, "before-track0" if phase == "sparse" else phase)
    if phase == "sparse":
        tracker._append_job_record(dict(job_id=_JOB, job_dir=runner.job_dir, node_id=nodes[0], script_file="old"))
    assert len(tracker._find_records_by_job_id(_JOB, job_dir=runner.job_dir)) == count

    def scheduler(cmd, **kwargs):
        if cmd[:2] == ["squeue", "--json"]:
            return slurm(cmd, **kwargs)
        if cmd[:2] == ["squeue", "-h"] and observation == "expired":
            return _proc("")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(_base, "run_command", scheduler)
    if observation in {"FAILED", "RUNNING"}:
        slurm.states[_JOB] = observation
    lookup = dict(job_id=_JOB) if count else dict(node_id=nodes[1])
    report = monitor.check_job(job_dir=runner.job_dir, **lookup)
    expected = "queued"
    if observation == "expired":
        assert report["code"] == "slurm_job_vanished"
        assert sorted(n["node_id"] for n in report["stranded_nodes"]) == nodes
    elif observation == "offline":
        assert report["code"] == "slurm_status_unavailable" and "stranded_nodes" not in report
    else:
        assert report["state"] == observation
        expected = observation.lower()
    assert [_node.read_node(runner.job_dir, n)["status"] for n in nodes] == [expected] * 2


def test_queue_absence_after_resubmission_does_not_retire_the_new_job(allocation, monkeypatch):
    runner, nodes, tasks, _ = allocation
    _stop_submitter(tasks, runner.slurm_output_dir, "after-track1")

    def scheduler(cmd, **kwargs):
        if cmd[:2] == ["squeue", "-h"]:
            # The node-directed leader changed while squeue was in flight.
            from mdclaw.slurm import node_sync

            with monkeypatch.context() as during:
                during.setattr(node_sync, "_slurm_job_in_queue", lambda _: False)
                assert node_sync.clear_slurm_submission_on_node(runner.job_dir, nodes[0])["success"]
                assert not node_sync._stamp_slurm_on_node(
                    runner.job_dir, nodes[0], "99", script_file="s", stdout_log="o", stderr_log="e")
            return _proc("")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(_base, "run_command", scheduler)
    report = monitor.check_job(job_dir=runner.job_dir, node_id=nodes[0])
    assert report["code"] == "slurm_status_unavailable" and "stranded_nodes" not in report
    assert any("changed" in w for w in report["warnings"])
    assert _node.read_node(runner.job_dir, nodes[0])["metadata"]["slurm_job_id"] == "99"


def test_round_resume_after_tracker_loss_retries_the_whole_group(allocation, monkeypatch):
    runner, nodes, tasks, _ = allocation
    _stop_submitter(tasks, runner.slurm_output_dir, "before-track0")
    listings = []

    def scheduler(cmd, **kwargs):
        if cmd[:2] == ["squeue", "-h"]:
            listings.append(cmd)
            return _proc("")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(_base, "run_command", scheduler)
    monkeypatch.setattr(driver, "_SUBMIT_MPS", lambda **kwargs: {"success": False, "code": "stop_before_retry"})
    result = driver.run_rounds(runner.job_dir, "rep", executor="mps", max_rounds=1)
    assert "stop_before_retry" in result["message"]
    assert len(listings) == 1
    for node_id in nodes:
        node = _node.read_node(runner.job_dir, node_id)
        assert node["status"] == "failed" and node["metadata"]["failure_code"] == "slurm_job_vanished"


def test_driver_can_poll_its_own_job_if_no_tracker_copy_was_writable(allocation, monkeypatch):
    runner, nodes, _, slurm = allocation

    def scheduler(cmd, **kwargs):
        if cmd[0] == "sbatch":
            return slurm(cmd, **kwargs)
        if cmd[:2] == ["squeue", "-h"]:
            return _proc("")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(mps, "_append_job_record", lambda _: ["tracker storage unavailable"])
    monkeypatch.setattr(_base, "run_command", scheduler)
    runner._run_segments_mps(1, nodes)
    assert len(slurm.scripts) == 1 and len(runner.failures) == 2
    assert all(f["code"] == "slurm_job_vanished" for f in runner.failures)


def test_failed_retirement_does_not_authorize_a_round_retry(allocation, monkeypatch):
    from mdclaw.slurm import node_sync

    runner, nodes, tasks, _ = allocation
    _stop_submitter(tasks, runner.slurm_output_dir, "before-track0")

    def scheduler(cmd, **kwargs):
        if cmd[:2] == ["squeue", "-h"]:
            return _proc("")
        raise subprocess.CalledProcessError(1, cmd)

    def fail_write(*args):
        raise OSError("cannot persist allocation end")

    monkeypatch.setattr(_base, "run_command", scheduler)
    with monkeypatch.context() as fault:
        fault.setattr(node_sync, "retire_allocation", fail_write)
        report = monitor.check_job(job_dir=runner.job_dir, node_id=nodes[0])
        assert report["code"] == "slurm_status_unavailable" and "stranded_nodes" not in report
        assert any("cannot persist" in w for w in report["warnings"])
    report = monitor.check_job(job_dir=runner.job_dir, node_id=nodes[0])
    assert sorted(n["node_id"] for n in report["stranded_nodes"]) == nodes
