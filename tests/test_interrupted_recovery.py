"""A retry must be safe after a partial failure or reservation write."""

import json
import os
import shlex
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.node.lifecycle import reserve_during_validation
from mdclaw.node.owner import read_owner
from mdclaw.rounds import driver
from mdclaw.slurm import monitor, node_sync, tracker
from mdclaw.slurm.mps import submit_mps_job
from tests.test_dag_recovery_guards import _block_failure_write
from tests.test_execution_reservations import _local, _tasks  # noqa: F401
from tests.test_slurm_submit_uncertain import _Slurm


@pytest.mark.parametrize("once", [True, False])
def test_stage_seal_recovers_without_losing_owner(tmp_path, monkeypatch, once):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prep")["node_id"]
    faults = _block_failure_write(monkeypatch, Path(job, "nodes", node, "node.json"), once=once)

    @reserve_during_validation
    def stage(job_dir, node_id):
        _node.begin_node(job_dir, node_id)
        return {"success": False, "code": "prepared_atoms_overlap", "errors": ["atoms overlap"]}

    result = stage(job, node)
    assert faults and result["code"] == "prepared_atoms_overlap"
    if once:
        assert _node.read_node(job, node)["status"] == "failed"
        assert read_owner(job, node) is None
    else:
        assert read_owner(job, node)["released_at"]
        assert "interrupted failure write" in result["node_recording_error"]


@pytest.mark.parametrize("status", ["failed", "completed"])
@pytest.mark.parametrize("persistent", [False, True])
def test_local_stage_publishes_terminal_index(tmp_path, monkeypatch, status, persistent):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prep")["node_id"]
    node_json = Path(job, "nodes", node, "node.json")
    progress = Path(job, "progress.json")
    replace = os.replace
    sealed, faults = [], []

    def fault(src, dst, *args, **kwargs):
        if Path(dst) == node_json and json.loads(Path(src).read_text())["status"] == status:
            sealed.append(Path(src).read_bytes())
        if (Path(dst) == progress and (persistent or not faults)
                and json.loads(Path(src).read_text())["nodes"][node]["status"] == status):
            faults.append(node_json.read_bytes())
            raise OSError("index interrupted")
        return replace(src, dst, *args, **kwargs)

    @reserve_during_validation
    def stage(job_dir, node_id):
        _node.begin_node(job_dir, node_id)
        if status == "failed":
            return {"success": False, "code": "prepared_atoms_overlap", "errors": ["atoms overlap"]}
        _node.complete_node(job_dir, node_id, {})
        return {"success": True}

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fault)
        if persistent and status == "completed":
            with pytest.raises(OSError, match="rebuild_progress_index"):
                stage(job, node)
        else:
            result = stage(job, node)
            assert result["success"] == (status == "completed")
            if persistent:
                assert "rebuild_progress_index" in result["node_recording_error"]
            if status == "failed":
                assert result["code"] == "prepared_atoms_overlap"
    assert sealed == [node_json.read_bytes()]
    assert faults and all(snapshot == sealed[0] for snapshot in faults)
    assert read_owner(job, node) is None
    assert _node.wait_node(job, node)["status"] == status
    if persistent:
        assert _node.rebuild_progress_index(job)["success"]
    assert _node.inspect_job(job)["nodes"][node]["status"] == status
    if not persistent:
        assert "node_recording_error" not in result
    if status == "failed":
        assert _node.read_node(job, node)["metadata"]["failure_code"] == "prepared_atoms_overlap"
        assert not (node_json.parent / "artifacts/failure/observations").exists()


def _interrupt_mps_registration(tmp_path, monkeypatch):
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    # Simulate process death after all stamps, before both tracker and cleanup.
    with monkeypatch.context() as patch:
        patch.setattr("mdclaw.slurm.mps._append_job_record", interrupt)
        patch.setattr("mdclaw.slurm.mps._clear_slurm_submission_intent", interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit_mps_job(tasks=tasks, output_dir=str(tmp_path / "logs"))
    assert not tracker._find_records_by_job_id("141980")
    assert _node.read_node(*nodes[2])["metadata"]["slurm_submission_intent_id"]
    return nodes, slurm


@pytest.mark.parametrize("via", [0, 2])
@pytest.mark.parametrize("state", ["FAILED", "COMPLETED", "REVOKED"])
def test_ended_mps_recovers_missing_tracker_and_release(tmp_path, monkeypatch, via, state):
    nodes, slurm = _interrupt_mps_registration(tmp_path, monkeypatch)
    slurm.states["141980"] = state
    job, node = nodes[via]
    report = monitor.check_job(job_dir=job, node_id=node)
    assert report["success"] and report["state"] == state
    assert _node.read_node(*nodes[0])["status"] == "failed"
    follower = _node.read_node(*nodes[2])
    assert follower["status"] == "pending"
    assert "slurm_submission_intent_id" not in follower["metadata"]
    error, _ = node_sync._reserve_slurm_submission_on_node(*nodes[2], "new", kind="mps")
    assert not error
    # An old observation must never clear a second submitter's reservation.
    monitor.check_job(job_dir=job, node_id=nodes[0][1])
    assert _node.read_node(*nodes[2])["metadata"]["slurm_submission_intent_id"] == "new"
    records = tracker._find_records_by_job_id("141980")
    assert [(r["node_id"], r["status"]) for r in records] == [(nodes[0][1], state)]


@pytest.mark.parametrize("state", ["RUNNING", "PENDING"])
def test_inflight_mps_registration_keeps_follower_reserved(tmp_path, monkeypatch, state):
    nodes, slurm = _interrupt_mps_registration(tmp_path, monkeypatch)
    slurm.states["141980"] = state
    before = _node.read_node(*nodes[2])
    job, node = nodes[2]
    assert monitor.check_job(job_dir=job, node_id=node)["state"] == state
    assert _node.read_node(*nodes[2]) == before
    assert not tracker._find_records_by_job_id("141980")


@pytest.mark.parametrize("via", [0, 2])
@pytest.mark.parametrize("before_tracker", [True, False])
def test_reconcile_partial_mps_adoption(tmp_path, monkeypatch, via, before_tracker):
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm()
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    assert submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["code"] == "slurm_submit_uncertain"
    slurm.queue = f"88888|{slurm.marker()}\n"

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if before_tracker:
            patch.setattr(tracker, "_append_job_record", interrupt)
        else:
            patch.setattr(node_sync, "_clear_slurm_submission_intent", interrupt)
        with pytest.raises(KeyboardInterrupt):
            node_sync.settle_uncertain_submission(*nodes[0])
    assert _node.read_node(*nodes[0])["metadata"]["slurm_job_id"] == "88888"
    assert node_sync.settle_uncertain_submission(*nodes[via])["outcome"] == "settled"
    follower = _node.read_node(*nodes[2])
    assert follower["status"] == "pending"
    assert "slurm_submission_intent_id" not in follower["metadata"]
    records = tracker._find_records_by_job_id("88888")
    assert len(records) == 1 and records[0]["node_id"] == nodes[0][1]
    # A repeated reconciliation must not revoke a newer reservation.
    error, _ = node_sync._reserve_slurm_submission_on_node(*nodes[2], "new", kind="single")
    assert not error
    assert node_sync.settle_uncertain_submission(*nodes[0])["outcome"] == "settled"
    assert _node.read_node(*nodes[2])["metadata"]["slurm_submission_intent_id"] == "new"


@pytest.mark.parametrize("state", ["FAILED", "COMPLETED"])
def test_retry_repairs_terminal_index(tmp_path, monkeypatch, state):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prod")["node_id"]
    assert not node_sync._stamp_slurm_on_node(job, node, "234", script_file="s", stdout_log="o", stderr_log="e")
    progress = Path(job, "progress.json")
    replace = os.replace

    def fault(src, dst, *args, **kwargs):
        if Path(dst) == progress:
            raise OSError("index interrupted")
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fault)
        assert node_sync._sync_slurm_state_to_node(job, node, state, slurm_job_id="234")
    sealed = _node.read_node(job, node)
    assert sealed["status"] == "failed"
    assert json.loads(progress.read_text())["nodes"][node]["status"] == "queued"
    assert not node_sync._sync_slurm_state_to_node(job, node, state, slurm_job_id="234")
    assert _node.read_node(job, node) == sealed
    assert json.loads(progress.read_text())["nodes"][node]["status"] == "failed"


def test_rounds_error_preserves_executor_and_limits(tmp_path, monkeypatch):
    def refuse(*args):
        raise driver.RoundsError(code="rounds_job_invalid", message="could not seal segment")

    monkeypatch.setattr(driver, "read_scheme", refuse)
    options = dict(job_dir=str(tmp_path / "my job"), scheme_id="run", executor="mps",
                   max_rounds=2, max_aggregate_ns=5, max_wall_hours=3,
                   mps_time_limit="01:00:00", mps_gpus=3, slurm_output_dir="path with spaces")
    result = driver.run_rounds(**options)
    assert result["code"] == "rounds_job_invalid"
    args = shlex.split(result["next_action"].split("rerun: ")[1])
    for key, value in options.items():
        assert args[args.index("--" + key.replace("_", "-")) + 1] == str(value)


def test_adoption_index_failure_keeps_reservation(tmp_path, monkeypatch):
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm()
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    assert submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["code"] == "slurm_submit_uncertain"
    slurm.queue = f"88888|{slurm.marker()}\n"

    def interrupt(*args):
        raise OSError("index unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(node_sync, "_sync_progress_node_entry", interrupt)
        assert node_sync.settle_uncertain_submission(*nodes[0])["outcome"] == "unknown"
    assert node_sync.settle_uncertain_submission(*nodes[2])["outcome"] == "adopted"
    assert "slurm_submission_intent_id" not in _node.read_node(*nodes[2])["metadata"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_check_job_finishes_interrupted_registration(tmp_path, monkeypatch, uncertain):
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm() if uncertain else _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    job_id = "88888" if uncertain else "141980"
    slurm.states[job_id] = "FAILED"
    job, node = nodes[1 if uncertain else 0]

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if uncertain:
            assert submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["code"] == "slurm_submit_uncertain"
            slurm.queue = f"{job_id}|{slurm.marker()}\n"
            patch.setattr(tracker, "_append_job_record", interrupt)
            with pytest.raises(KeyboardInterrupt):
                node_sync.settle_uncertain_submission(job, node)
        else:
            patch.setattr("mdclaw.slurm.mps._clear_slurm_submission_intent", interrupt)
            with pytest.raises(KeyboardInterrupt):
                submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    monitor.check_job(job_dir=job, node_id=node)
    assert _node.read_node(job, node)["status"] == "failed"
    if uncertain:
        assert len(tracker._find_records_by_job_id(job_id)) == 1
    else:
        assert "slurm_submission_intent_id" not in _node.read_node(*nodes[2])["metadata"]


@pytest.mark.parametrize("slot", [0, 1])
@pytest.mark.parametrize("partial", [False, True])
def test_node_check_survives_missing_tracker(tmp_path, monkeypatch, slot, partial):
    tasks, nodes = _tasks(tmp_path, "mps")
    job, node = nodes[slot]
    output = str(tmp_path / "logs")
    slurm = _Slurm() if partial else _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    job_id = "88888" if partial else "141980"
    slurm.states[job_id] = "FAILED"
    real_open = open

    def interrupt_job_tracker(path, mode="r", *args, **kwargs):
        if mode == "a" and Path(path) == tracker._get_jobs_path(job):
            raise KeyboardInterrupt
        return real_open(path, mode, *args, **kwargs)

    def interrupt(record):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if partial:
            assert submit_mps_job(tasks=tasks, output_dir=output)["code"] == "slurm_submit_uncertain"
            slurm.queue = f"{job_id}|{slurm.marker()}\n"
            patch.setattr("builtins.open", interrupt_job_tracker)
            with pytest.raises(KeyboardInterrupt):
                node_sync.settle_uncertain_submission(job, node)
            assert tracker._find_records_by_job_id(job_id, output_dir=output)
        else:
            patch.setattr("mdclaw.slurm.mps._append_job_record", interrupt)
            with pytest.raises(KeyboardInterrupt):
                submit_mps_job(tasks=tasks, output_dir=output)
    monkeypatch.chdir(job)
    assert not tracker._find_records_by_job_id(job_id, job_dir=job)
    for _ in range(2):
        report = monitor.check_job(job_dir=job, node_id=node)
        assert report["success"] and report["state"] == "FAILED"
    assert _node.read_node(job, node)["status"] == "failed"
    if slot == 0:
        assert "slurm_submission_intent_id" not in _node.read_node(*nodes[2])["metadata"]
        assert _node.read_node(*nodes[2])["status"] == "pending"
