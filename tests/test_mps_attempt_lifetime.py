"""An accepted MPS ID must survive every catchable interruption until commit."""

import json
import os
import resource
import sys
from contextlib import ExitStack

import pytest

from mdclaw import _node
from mdclaw.slurm import monitor, mps, mps_group, node_sync, submit
from tests.test_execution_reservations import _local, _tasks  # noqa: F401
from tests.test_slurm_submit_uncertain import _Slurm


_JOB = "141980"


@pytest.mark.parametrize("phase", ["reply", "result", "before-record", "after-record", "first",
                                   "last", "cancel-failure", "cleanup-failure",
                                   "parsed", "_submit_sbatch", "_resolve_sbatch", "handoff"])
def test_accepted_id_controls_interruption(tmp_path, monkeypatch, phase):
    slurm = _Slurm(None)
    tasks, nodes = _tasks(tmp_path, "mps")
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    monkeypatch.setattr(node_sync, "_submission_wait_seconds", lambda _: 0)
    cancelled = []
    failure = KeyboardInterrupt("interrupted registration")
    record = mps_group.record_job
    stamp = mps._stamp_slurm_on_node

    def manifest():
        return json.loads(next(tmp_path.glob(".mdclaw-mps-*.json")).read_text())

    def cancel(job_id, timeout):
        cancelled.append((job_id, manifest()["state"]))
        if phase == "cancel-failure":
            raise OSError("scheduler unavailable")

    def interrupt_record(*args, **kwargs):
        if phase == "before-record":
            raise failure
        record(*args, **kwargs)
        if phase == "after-record":
            raise failure

    def interrupt_stamp(*args, **kwargs):
        assert stamp(*args, **kwargs) is None
        if phase in {"first", "last", "cancel-failure", "cleanup-failure"} and (
                kwargs["mps_slot"] == (1 if phase == "last" else 0)):
            raise failure

    def interrupt_line(frame, event, arg):
        # A line in a finally block can be interrupted before it transfers
        # control. With no finally the first event may already be the return.
        if (phase == "handoff" and frame.f_code is submit._submit_sbatch.__code__
                and event in ("line", "return") and getattr(frame.f_locals.get("reply"), "job_id", None) == _JOB):
            raise failure
        if (phase == "parsed" and frame.f_code is submit._resolve_sbatch.__code__
                and event == "line" and frame.f_locals.get("match")):
            raise failure
        if event == "return" and frame.f_code.co_name == phase and arg == _JOB:
            raise failure
        if event == "line" and frame.f_code is mps.submit_mps_job.__code__:
            local = frame.f_locals
            if phase == "reply" and (_JOB == local.get("slurm_job_id")
                                     or _JOB == local.get("attempt", {}).get("job_id")):
                raise failure
            if phase == "result" and _JOB == local.get("result", {}).get("slurm_job_id"):
                raise failure
        return interrupt_line

    def broken_clear(*args, **kwargs):
        raise OSError("storage unavailable during revocation")

    with monkeypatch.context() as fault:
        fault.setattr(mps, "_try_scancel_submitted_job", cancel)
        fault.setattr(mps_group, "record_job", interrupt_record)
        fault.setattr(mps, "_stamp_slurm_on_node", interrupt_stamp)
        if phase == "cleanup-failure":
            fault.setattr(node_sync, "_clear_slurm_submission_intent", broken_clear)
        prior = sys.gettrace()
        try:
            with pytest.raises(KeyboardInterrupt) as caught:
                if phase in {"reply", "result", "parsed", "handoff", "_submit_sbatch", "_resolve_sbatch"}:
                    sys.settrace(interrupt_line)
                mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
        finally:
            sys.settrace(prior)
        assert caught.value is failure
    assert len(slurm.scripts) == 1
    committed = phase == "last"
    assert manifest()["job_id"] == _JOB
    assert manifest()["state"] == ("committed" if committed else "revoked")
    assert cancelled == ([] if committed else [(_JOB, "revoked")])
    # Even a positive queue match after the interrupted rollback cannot re-adopt.
    slurm.queue = f"{_JOB}|{slurm.marker()}\n"
    slurm.states[_JOB] = "RUNNING"
    monitor.check_job(job_dir=nodes[0][0], node_id=nodes[0][1])
    monkeypatch.setenv("SLURM_JOB_ID", _JOB)
    for idx, target in enumerate(nodes):
        meta = _node.read_node(*target)["metadata"]
        assert "slurm_submission_intent_id" not in meta
        if committed:
            assert meta.get("slurm_job_id") == (_JOB if idx < 2 else None)
        else:
            assert _JOB in meta["cleared_slurm_job_ids"]
            monkeypatch.setenv("MDCLAW_MPS_SLOT", str(idx % 2))
            with pytest.raises(_node.NodeAlreadyRunningError):
                _node.begin_node(*target)


@pytest.mark.parametrize("limit,occupied,allowed", [(32, 0, False), (96, 62, False), (96, 0, True)])
def test_group_descriptor_budget_includes_followers(tmp_path, monkeypatch, limit, occupied, allowed):
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    tasks, nodes = [], []
    for slot in range(4):
        jd = str(tmp_path / str(slot))
        ids = [_node.create_node(jd, "prod", _metadata={"scheme": {"role": "segment", "scheme_id": "rep"}})
               ["node_id"] for _ in range(8)]
        nodes.extend((jd, nid) for nid in ids)
        command = f"mdclaw run_segment_batch --job-dir {jd} --node-ids {' '.join(ids)} --platform CUDA"
        tasks.append(dict(job_dir=jd, node_id=ids[0], batch_node_ids=ids, command=command))
    original = resource.getrlimit(resource.RLIMIT_NOFILE)
    with ExitStack() as stack:
        for _ in range(occupied):
            stack.enter_context(open(os.devnull))
        stack.callback(resource.setrlimit, resource.RLIMIT_NOFILE, original)
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, original[1]))
        result = mps.submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    assert result["success"] is allowed, result
    assert len(slurm.scripts) == int(allowed)
    if not allowed:
        assert result["code"] == "mps_file_descriptor_limit"
        assert "split" in result["next_action"].lower()
        assert not list(tmp_path.glob(".mdclaw-mps-*"))
    for target in nodes:
        data = _node.read_node(*target)
        assert "slurm_submission_intent_id" not in data["metadata"]
        assert data["status"] == ("queued" if allowed and target[1] == "prod_001" else "pending")
