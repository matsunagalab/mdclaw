"""Durable DAG state takes precedence over derived indexes and tracker records."""

from contextlib import contextmanager

import pytest

from mdclaw import _node
from mdclaw.node import progress
from mdclaw.node.owner import read_owner
from mdclaw.slurm import monitor, mps, node_sync, tracker
from tests.test_execution_reservations import _local, _tasks  # noqa: F401
from tests.test_interrupted_recovery import _interrupt_mps_registration
from tests.test_slurm_submit_uncertain import _Slurm, _proc


def test_rebuild_cannot_overwrite_a_completion_while_waiting_for_lock(tmp_path, monkeypatch):
    job = str(tmp_path / "job")
    node = _node.create_node(job, "prep")["node_id"]
    _node.begin_node(job, node)
    lock = progress.file_lock

    @contextmanager
    def writer_goes_first(path):
        # A stage takes node.lock and progress.lock ahead of the rebuild.
        _node.complete_node(job, node, {})
        with lock(path):
            yield

    monkeypatch.setattr(progress, "file_lock", writer_goes_first)
    assert progress.rebuild_progress_index(job)["success"]
    assert _node.read_node(job, node)["status"] == "completed"
    assert _node.inspect_job(job)["nodes"][node]["status"] == "completed"


@pytest.mark.parametrize("worker", [False, True])
def test_interrupted_group_rollback_respects_worker_claim(tmp_path, monkeypatch, worker):
    # A worker starting synchronously inside stamp cannot outwait this
    # submitter. Exercise its deadline without sleeping for a queue timeout.
    monkeypatch.setattr(node_sync, "_submission_wait_seconds", lambda _: 0)
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm(None)
    slurm.states["141980"] = "RUNNING"
    job, node = nodes[0]

    def scheduler(cmd, **kw):
        return _proc() if cmd[0] == "scancel" else slurm(cmd, **kw)

    def stamp(jd, nid, *args, **kwargs):
        if (jd, nid) == nodes[1]:
            assert monitor.check_job(job_dir=job, node_id=node)["state"] == "RUNNING"
            if worker:
                with monkeypatch.context() as patch:
                    patch.setenv("SLURM_JOB_ID", "141980")
                    with pytest.raises(_node.NodeAlreadyRunningError):
                        _node.begin_node(job, node)
                    assert read_owner(job, node) is None
            return "second stamp failed"
        return node_sync._stamp_slurm_on_node(jd, nid, *args, **kwargs)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    monkeypatch.setattr(mps, "_stamp_slurm_on_node", stamp)
    result = mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path / "logs"))
    assert not result["success"] and "second stamp failed" in result["errors"]
    for jd, nid in nodes:
        record = _node.read_node(jd, nid)
        assert record["status"] == _node.inspect_job(jd)["nodes"][nid]["status"] == "pending"
        assert not record["metadata"].get("slurm_job_id")
        assert not record["metadata"].get("slurm_submission_intent_id")
        assert "141980" in record["metadata"]["cleared_slurm_job_ids"]
        with monkeypatch.context() as patch:
            patch.setenv("SLURM_JOB_ID", "141980")
            with pytest.raises(_node.NodeAlreadyRunningError):
                _node.begin_node(jd, nid)
        assert not node_sync._reserve_slurm_submission_on_node(jd, nid, "new", kind="mps")[0]


def test_rollback_protects_a_worker_with_a_published_grant(tmp_path, monkeypatch):
    tasks, nodes = _tasks(tmp_path, "mps")
    monkeypatch.setattr("mdclaw.slurm._base.run_command", _Slurm(None))
    assert mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path / "logs"))["success"]
    job, node = nodes[1]
    monkeypatch.setenv("SLURM_JOB_ID", "141980")
    monkeypatch.setenv("MDCLAW_MPS_SLOT", "1")
    _node.begin_node(job, node)
    running = _node.read_node(job, node)
    owner = read_owner(job, node)
    assert owner and running["status"] == "running"
    assert node_sync._rollback_slurm_stamp_on_node(
        job, node, "141980", "pending", expected_intent=running["metadata"]["slurm_registration"]["intent"]
    )
    assert _node.read_node(job, node) == running
    assert _node.inspect_job(job)["nodes"][node]["status"] == "running"
    assert read_owner(job, node)["pid"] == owner["pid"]
    _node.complete_node(job, node, {})


@pytest.mark.parametrize("fault", ["append", "update", "read", "open"])
def test_tracker_io_does_not_block_terminal_recovery(tmp_path, monkeypatch, fault):
    nodes, slurm = _interrupt_mps_registration(tmp_path, monkeypatch)
    slurm.states["141980"] = "FAILED"
    job, node = nodes[2]

    def fail(*args, **kwargs):
        raise OSError("tracker unavailable")

    with monkeypatch.context() as patch:
        if fault == "append":
            patch.setattr(tracker, "_append_job_record", fail)
        elif fault == "update":
            patch.setattr(monitor, "_update_job_record", fail)
        elif fault == "read":
            patch.setattr(tracker, "_read_job_records", fail)
        else:
            patch.setattr(tracker, "open", fail, raising=False)
        report = monitor.check_job(job_dir=job, node_id=node)
        assert report["success"] and report["state"] == "FAILED"
        sealed = _node.read_node(*nodes[0])
        assert sealed["status"] == "failed"
        assert "slurm_submission_intent_id" not in _node.read_node(job, node)["metadata"]
        assert any("tracker unavailable" in w for w in report["warnings"])
    # Once tracking is writable, checking the stamped leader repairs it.
    monitor.check_job(job_dir=job, node_id=nodes[0][1])
    assert _node.read_node(*nodes[0]) == sealed
    records = tracker._find_records_by_job_id("141980")
    assert [(r["node_id"], r["status"]) for r in records] == [(nodes[0][1], "FAILED")]
