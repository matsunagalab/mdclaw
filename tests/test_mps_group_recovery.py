"""One MPS allocation has one decision, including without a live submitter."""

import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from mdclaw import _node
from mdclaw.slurm import monitor, mps, node_sync, tracker
from tests.test_execution_reservations import _local, _tasks  # noqa: F401
from tests.test_slurm_submit_uncertain import _Slurm


_JOB = "141980"


def _submission(tmp_path, monkeypatch, *, lost=False, separate=True):
    slurm = _Slurm() if lost else _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    monkeypatch.setattr(node_sync, "_submission_wait_seconds", lambda _: 0)
    tasks, nodes = [], []
    for slot in range(2):
        job = str(tmp_path / f"job{slot if separate else 0}")
        node = _node.create_node(job, "prod")["node_id"]
        command = f"mdclaw --job-dir {job} --node-id {node} run_production --platform CUDA"
        tasks.append(dict(job_dir=job, node_id=node, command=command))
        nodes.append((job, node))
    return slurm, tasks, nodes


def _crash(tasks, root, phase, stop=os._exit):
    stamp = mps._stamp_slurm_on_node
    append = mps._append_job_record

    def interrupt(operation, name, *args, **kwargs):
        if phase == f"before-{name}":
            stop(71)
        result = operation(*args, **kwargs)
        if phase == f"after-{name}":
            assert not result
            stop(71)
        return result

    def register(*args, **kwargs):
        return interrupt(stamp, f"stamp{kwargs['mps_slot']}", *args, **kwargs)

    def publish(record):
        return interrupt(append, f"track{record['mps_slot']}", record)

    replace = os.replace

    def replace_then_stop(src, dst):
        replace(src, dst)
        if phase == "first-grant" and Path(dst).name == "node.json":
            meta = json.loads(Path(dst).read_text())["metadata"]
            if meta.get("slurm_job_id") and not meta.get("slurm_submission_intent_id"):
                stop(71)

    with patch.object(mps, "_stamp_slurm_on_node", register), patch.object(mps, "_append_job_record", publish), \
            patch.object(os, "replace", replace_then_stop):
        mps.submit_mps_job(tasks=tasks, output_dir=str(root))


def _stop_submitter(tasks, root, phase):
    # The child dies without finally handlers. The parent shares only the DAG.
    proc = multiprocessing.get_context("fork").Process(target=_crash, args=(tasks, root, phase))
    proc.start()
    proc.join(30)
    assert proc.exitcode == 71


def _run_each_once(monkeypatch, nodes):
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", _JOB)
        for slot, target in enumerate(nodes):
            worker.setenv("MDCLAW_MPS_SLOT", str(slot))
            _node.begin_node(*target)
            _node.complete_node(*target, artifacts={})
            with pytest.raises(_node.NodeSealedError):
                _node.begin_node(*target)
            assert not _node.read_node(*target)["metadata"].get("slurm_submission_intent_id")


@pytest.mark.parametrize("separate", [True, False])
@pytest.mark.parametrize("via", ["worker", "check", "terminal"])
def test_recover_final_stamp_without_finally(tmp_path, monkeypatch, via, separate):
    slurm, tasks, nodes = _submission(tmp_path, monkeypatch, separate=separate)
    _stop_submitter(tasks, tmp_path, "after-stamp1")
    if via != "worker":
        slurm.states[_JOB] = "FAILED" if via == "terminal" else "RUNNING"
        report = monitor.check_job(job_dir=nodes[1][0], node_id=nodes[1][1])
        assert report["success"], report
        expected = "failed" if via == "terminal" else "running"
        assert [_node.read_node(*n)["status"] for n in nodes] == [expected, expected]
    if via != "terminal":
        _run_each_once(monkeypatch, nodes)
    assert all("slurm_submission_intent_id" not in _node.read_node(*n)["metadata"] for n in nodes)


@pytest.mark.parametrize("phase", ["before-stamp0", "after-stamp0", "before-stamp1"])
def test_abandoned_partial_submission_never_opens(tmp_path, monkeypatch, phase):
    slurm, tasks, nodes = _submission(tmp_path, monkeypatch)
    _stop_submitter(tasks, tmp_path, phase)
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", _JOB)
        for slot, target in enumerate(nodes):
            worker.setenv("MDCLAW_MPS_SLOT", str(slot))
            with pytest.raises(_node.NodeAlreadyRunningError):
                _node.begin_node(*target)
    slurm.states[_JOB] = "FAILED"
    monitor.check_job(job_dir=nodes[1][0], node_id=nodes[1][1])
    for target in nodes:
        data = _node.read_node(*target)
        assert data["status"] == "pending"
        assert _JOB in data["metadata"]["cleared_slurm_job_ids"]
        assert "slurm_submission_intent_id" not in data["metadata"]


@pytest.mark.parametrize("phase", ["first-grant", "before-track0", "after-track0", "before-track1", "after-track1"])
def test_terminal_sync_needs_no_complete_tracker(tmp_path, monkeypatch, phase):
    slurm, tasks, nodes = _submission(tmp_path, monkeypatch)
    _stop_submitter(tasks, tmp_path, phase)
    slurm.states[_JOB] = "FAILED"
    kwargs = {"job_id": _JOB} if tracker._find_records_by_job_id(_JOB) else dict(job_dir=nodes[0][0], node_id=nodes[0][1])
    assert monitor.check_job(**kwargs)["state"] == "FAILED"
    assert [_node.read_node(*n)["status"] for n in nodes] == ["failed", "failed"]


@pytest.mark.parametrize("separate", [True, False])
@pytest.mark.parametrize("via", ["worker", "check"])
def test_one_marker_reconciles_every_slot(tmp_path, monkeypatch, via, separate):
    slurm, tasks, nodes = _submission(tmp_path, monkeypatch, lost=True, separate=separate)
    result = mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    assert result["code"] == "slurm_submit_uncertain"
    slurm.queue = f"{_JOB}|{slurm.marker()}\n"
    slurm.states[_JOB] = "RUNNING"
    if via == "worker":
        with monkeypatch.context() as worker:
            worker.setenv("SLURM_JOB_ID", _JOB)
            worker.setenv("MDCLAW_MPS_SLOT", "0")
            _node.begin_node(*nodes[0])
            _node.complete_node(*nodes[0], artifacts={})
    else:
        assert monitor.check_job(job_dir=nodes[0][0], node_id=nodes[0][1])["adopted_slurm_job_id"] == _JOB
    for slot, target in enumerate(nodes):
        meta = _node.read_node(*target)["metadata"]
        assert meta.get("slurm_job_id") == _JOB and meta["slurm_mps_slot"] == slot
        assert "slurm_submission_intent_id" not in meta
    if via == "check":
        _run_each_once(monkeypatch, nodes)


def test_lost_reply_with_one_failed_stamp_keeps_the_group_closed(tmp_path, monkeypatch):
    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm()
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    monkeypatch.setattr(node_sync, "_submission_wait_seconds", lambda _: 0)
    assert mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["code"] == "slurm_submit_uncertain"
    slurm.queue = f"{_JOB}|{slurm.marker()}\n"
    slurm.states[_JOB] = "RUNNING"
    stamp = node_sync._stamp_slurm_on_node

    def fail_second(*args, **kwargs):
        if kwargs["mps_slot"] == 1:
            return "write failed"
        return stamp(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(node_sync, "_stamp_slurm_on_node", fail_second)
        assert node_sync.settle_uncertain_submission(*nodes[2])["outcome"] == "unknown"
        assert all(_node.read_node(*n)["metadata"]["slurm_submission_intent_id"] for n in nodes)
        fault.setenv("SLURM_JOB_ID", _JOB)
        fault.setenv("MDCLAW_MPS_SLOT", "1")
        with pytest.raises(_node.NodeAlreadyRunningError):
            _node.begin_node(*nodes[1])
    report = monitor.check_job(job_dir=nodes[0][0], node_id=nodes[0][1])
    assert report["state"] == "RUNNING"
    assert [_node.read_node(*n)["status"] for n in nodes] == ["running", "running", "pending"]
    assert all("slurm_submission_intent_id" not in _node.read_node(*n)["metadata"] for n in nodes)


@pytest.mark.parametrize("phase", ["before-stamp0", "after-stamp0", "before-stamp1", "after-stamp1",
                                   "before-track0", "after-track0", "before-track1", "after-track1"])
def test_ordinary_submit_error_obeys_the_durable_decision(tmp_path, monkeypatch, phase):
    _, tasks, nodes = _submission(tmp_path, monkeypatch)

    def stop(code):
        raise RuntimeError("interrupted publication")

    with pytest.raises(RuntimeError, match="interrupted publication"):
        _crash(tasks, tmp_path, phase, stop)
    if phase in ("before-stamp0", "after-stamp0", "before-stamp1"):
        for target in nodes:
            meta = _node.read_node(*target)["metadata"]
            assert _JOB in meta["cleared_slurm_job_ids"]
            assert "slurm_submission_intent_id" not in meta
    else:
        _run_each_once(monkeypatch, nodes)


@pytest.mark.parametrize("damage", ["missing", "incomplete"])
def test_a_lost_reply_cannot_adopt_a_shorter_roster(tmp_path, monkeypatch, damage):
    slurm, tasks, nodes = _submission(tmp_path, monkeypatch, lost=True)
    assert mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))["code"] == "slurm_submit_uncertain"
    slurm.queue = f"{_JOB}|{slurm.marker()}\n"
    job, nid = nodes[0]
    path = Path(job, "nodes", nid, "node.json")
    data = _node.read_node(job, nid)
    group = data["metadata"].get("slurm_submission_group")
    if damage == "missing":
        data["metadata"].pop("slurm_submission_group", None)
        path.write_text(json.dumps(data))
    elif group:
        attempt = json.loads(Path(group).read_text())
        attempt["slots"].pop()
        Path(group).write_text(json.dumps(attempt))
    assert node_sync.settle_uncertain_submission(job, nid)["outcome"] == "unknown"
    for target in nodes:
        meta = _node.read_node(*target)["metadata"]
        assert meta["slurm_submission_intent_id"] and "slurm_job_id" not in meta


@pytest.mark.parametrize("phase", ["after-stamp1", "before-track0"])
def test_round_driver_resumes_without_tracker(tmp_path, monkeypatch, phase):
    from mdclaw.rounds import driver, scheme
    from tests.test_round_boundaries import _create_first_round, _member, job

    root, _ = job.__wrapped__(tmp_path, monkeypatch)()
    _create_first_round(root)
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    runner = driver._Driver(root, scheme.read_scheme(root, "rep"), executor="mps", platform=None,
                            device_index=None, mps_tasks_per_gpu=2, mps_gpus=1, mps_time_limit="04:00:00",
                            mps_poll_seconds=5, slurm_output_dir=None)
    members = [_member(1, 1), _member(1, 2)]
    tasks = [dict(node_id=n, job_dir=root, command=runner._segment_command(n)) for n in members]
    _stop_submitter(tasks, runner.slurm_output_dir, phase)
    assert not tracker._find_records_by_job_id(_JOB, job_dir=root, output_dir=runner.slurm_output_dir)
    slurm.states[_JOB] = "FAILED"
    monkeypatch.setattr(driver, "_SLEEP", lambda *_: pytest.fail("polled a terminal job again"))
    monkeypatch.setattr(driver, "_SUBMIT_MPS", lambda **kwargs: {"success": False, "code": "stop_before_retry"})
    result = driver.run_rounds(root, "rep", executor="mps", max_rounds=1, mps_tasks_per_gpu=2)
    assert result["code"] == "rounds_submit_failed" and "stop_before_retry" in result["message"]
    for nid in members:
        node = _node.read_node(root, nid)
        assert node["status"] == "failed"
        assert not node["metadata"].get("slurm_submission_intent_id")
