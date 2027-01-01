"""A packed task has one allocation and every member's prerequisites."""

import pytest

from mdclaw import _node
from mdclaw._tool_meta import node_tool
from mdclaw.node.lifecycle import _node_reservation
from mdclaw.rounds.batch import run_segment_batch
from mdclaw.rounds.scheme import _TOOL_OVERRIDES
from mdclaw.slurm import mps, node_sync
from mdclaw.slurm.monitor import check_job
from tests import test_submission_contract as submission
from tests.test_execution_reservations import _local  # noqa: F401

allocation = submission.allocation


def _segment(job, **kwargs):
    return _node.create_node(job, "prod", _metadata={"scheme": {"role": "segment", "scheme_id": "rep"}},
                             **kwargs)["node_id"]


def _submit(job, members, **kwargs):
    task = dict(command=submission._batch(job, members), job_dir=job, node_id=members[0], batch_node_ids=members)
    return mps.submit_mps_job(tasks=[task], output_dir=job, **kwargs)


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("role", ["parent_node_ids", "dependency_node_ids"])
def test_failed_prerequisite_refuses_entire_task(allocation, position, role):
    job, ids, slurm = allocation
    parent = _node.create_node(job, "eq")["node_id"]
    member = _node.create_node(job, "prod", **{role: [parent]})["node_id"]
    _node.fail_node(job, parent, errors=["failed"])
    members = ids[:2]
    members.insert(position, member)
    before = [_node.read_node(job, nid) for nid in members]
    result = _submit(job, members)
    assert not slurm.scripts
    assert result["code"] == "node_execution_context_invalid"
    assert result["next_action"] and result["blocking_nodes"][0]["node_id"] == parent
    assert [_node.read_node(job, nid) for nid in members] == before


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("explicit", [None, "afterok:42"])
def test_distinct_and_shared_prerequisites_are_joined_once(allocation, reverse, explicit):
    job, _, slurm = allocation
    members = []
    for sid in ("41", "41", "42"):
        parent = _node.create_node(job, "eq")["node_id"]
        assert not node_sync._stamp_slurm_on_node(job, parent, sid, script_file="s", stdout_log="o", stderr_log="e")
        members.append(_segment(job, parent_node_ids=[parent]))
    slurm.queue = "41|RUNNING|41\n42|PENDING|42\n"
    if reverse:
        members.reverse()
    result = _submit(job, members, dependency=explicit)
    assert result["success"] and len(slurm.scripts) == 1, result
    spec = result["dependency"]
    assert spec.count("41") == spec.count("42") == 1 and spec in slurm.scripts[0]


@pytest.mark.parametrize("stage", ["completed", "failed"])
@pytest.mark.parametrize("state", ["REVOKED", "FAILED", "COMPLETED", "RUNNING"])
def test_allocation_end_controls_followers_independently_of_stage(allocation, monkeypatch, stage, state):
    job, ids, slurm = allocation
    sid = _submit(job, ids)["slurm_job_id"]
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", sid)
        worker.setenv("MDCLAW_MPS_SLOT", "0")
        with _node_reservation(job, ids[0], mps_batch=tuple(ids)):
            _node.begin_node(job, ids[0])
            if stage == "completed":
                _node.complete_node(job, ids[0], artifacts={})
            else:
                _node.fail_node(job, ids[0], errors=["stage failure"])
    sealed = _node.read_node(job, ids[0])
    slurm.states[sid] = state
    for _ in range(2):
        assert check_job(job_dir=job, node_id=ids[0])["state"] == state
    assert _node.read_node(job, ids[0]) == sealed
    calls = []

    @node_tool(node_type="prod")
    def record(job_dir, node_id, **kwargs):
        calls.append(node_id)
        _node.begin_node(job_dir, node_id)
        _node.complete_node(job_dir, node_id, artifacts={})
        return {"success": True}

    monkeypatch.setitem(_TOOL_OVERRIDES, "run_production", record)
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", sid)
        worker.setenv("MDCLAW_MPS_SLOT", "0")
        result = run_segment_batch(job, ids, platform="CUDA")
    if state == "RUNNING":
        assert result["success"] and calls == ids[1:]
    else:
        assert not calls
        assert result["code"] == "node_already_running" and result["next_action"]
        assert all(_node.read_node(job, nid)["status"] == "pending" for nid in ids[1:])
        assert _submit(job, ids[1:])["success"]


def test_crash_after_retirement_before_node_sync_rejects_entire_old_batch(allocation, monkeypatch):
    job, ids, _ = allocation
    sid = _submit(job, ids)["slurm_job_id"]

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as fault:
        fault.setattr(node_sync, "_release_packed_followers", interrupt)
        with pytest.raises(KeyboardInterrupt):
            node_sync._sync_slurm_state_to_node(job, ids[0], "TIMEOUT", slurm_job_id=sid)
    monkeypatch.setenv("SLURM_JOB_ID", sid)
    monkeypatch.setenv("MDCLAW_MPS_SLOT", "0")
    for nid in ids:
        with pytest.raises(_node.NodeAlreadyRunningError):
            with _node_reservation(job, nid, mps_batch=tuple(ids)):
                pytest.fail("an old worker acquired a member")


@pytest.mark.parametrize("legacy", [False, True])
def test_end_evidence_is_scoped_to_the_exact_attempt(allocation, monkeypatch, legacy):
    from pathlib import Path

    from mdclaw.node.io import _atomic_write_json

    job, ids, _ = allocation
    sid = _submit(job, ids)["slurm_job_id"]
    leader = _node.read_node(job, ids[0])
    meta = leader["metadata"]
    if legacy:
        meta.pop("slurm_registration")
        _atomic_write_json(Path(job, "nodes", ids[0], "node.json"), leader)
    else:
        monkeypatch.setenv("MDCLAW_MPS_SLOT", "0")
    monkeypatch.setenv("SLURM_JOB_ID", sid)
    node_sync.retire_allocation(job, meta, "999", "TIMEOUT")
    node_sync.retire_allocation(job, meta, sid, "RUNNING")
    with _node_reservation(job, ids[1], mps_batch=tuple(ids)):
        pass
    node_sync.retire_allocation(job, meta, sid, "VANISHED")
    with pytest.raises(_node.NodeAlreadyRunningError):
        with _node_reservation(job, ids[1], mps_batch=tuple(ids)):
            pytest.fail("vanished worker reacquired a follower")


@pytest.mark.parametrize("reverse", [False, True])
def test_follower_job_is_a_prerequisite_of_the_whole_allocation(allocation, reverse):
    job, ids, slurm = allocation
    parent = _node.create_node(job, "eq")["node_id"]
    assert not node_sync._stamp_slurm_on_node(job, parent, "41", script_file="s", stdout_log="o", stderr_log="e")
    follower = _segment(job, dependency_node_ids=[parent])
    slurm.queue = "41|RUNNING|41\n"
    batches = [[ids[0], follower], ids[1:]]
    if reverse:
        batches.reverse()
    tasks = [dict(command=submission._batch(job, group), job_dir=job, node_id=group[0], batch_node_ids=group)
             for group in batches]
    result = mps.submit_mps_job(tasks=tasks, output_dir=job)
    assert result["success"] and len(slurm.scripts) == 1, result
    assert result["dependency"] == "afterok:41"


@pytest.mark.parametrize("layout", ["packed", "split", "array"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("dependency", ["afterok:41?afterok:42", "afterok:42", "afterok:41:42"])
def test_allocation_waits_for_every_parent(allocation, layout, reverse, dependency):
    job, _, slurm = allocation
    members = []
    for sid in ("41", "42"):
        parent = _node.create_node(job, "eq")["node_id"]
        assert not node_sync._stamp_slurm_on_node(job, parent, sid, script_file="s", stdout_log="o", stderr_log="e")
        members.append(_segment(job, parent_node_ids=[parent]))
    slurm.queue = "41|RUNNING|41\n42|RUNNING|42\n"
    if reverse:
        members.reverse()
    before = [_node.read_node(job, nid) for nid in members]
    if layout == "packed":
        result = _submit(job, members, dependency=dependency)
    else:
        submit = mps.submit_mps_job if layout == "split" else submission.submit_array_job
        tasks = [dict(command=f"mdclaw --job-dir {job} --node-id {nid} run_production --platform CUDA",
                      job_dir=job, node_id=nid) for nid in members]
        result = submit(tasks=tasks, output_dir=job, dependency=dependency)
    if "?" in dependency:
        assert not slurm.scripts
        assert result["code"] == "parent_dependency_missing"
        assert "41" in result["next_action"] and "42" in result["next_action"]
        assert [_node.read_node(job, nid) for nid in members] == before
    else:
        assert result["success"] and len(slurm.scripts) == 1, result
        expected = "afterok:42,afterok:41" if dependency == "afterok:42" else dependency
        assert result["dependency"] == expected and expected in slurm.scripts[0]
        if dependency == "afterok:42":
            assert result["dependency_added"][0]["task_index"] == int(reverse and layout != "packed")


def test_or_with_every_alternative_waiting_for_the_parent(allocation):
    job, _, slurm = allocation
    parent = _node.create_node(job, "eq")["node_id"]
    assert not node_sync._stamp_slurm_on_node(job, parent, "41", script_file="s", stdout_log="o", stderr_log="e")
    members = [_segment(job, parent_node_ids=[parent]) for _ in range(2)]
    slurm.queue = "41|RUNNING|41\n"
    spec = "afterok:41?afterany:41"
    result = _submit(job, members, dependency=spec)
    assert result["success"] and result["dependency"] == spec and spec in slurm.scripts[0]


def test_missing_parent_reports_the_affected_task(allocation):
    job, ids, slurm = allocation
    parent = _node.create_node(job, "eq")["node_id"]
    child = _node.create_node(job, "prod", parent_node_ids=[parent])["node_id"]
    tasks = [dict(command=f"mdclaw --job-dir {job} --node-id {nid} run_production --platform CUDA",
                  job_dir=job, node_id=nid) for nid in (ids[0], child)]
    result = mps.submit_mps_job(tasks=tasks, output_dir=job)
    assert not slurm.scripts and result["code"] == "parent_not_submitted"
    assert result["message"].startswith("tasks[1]: ")
    assert child in result["next_action"]
