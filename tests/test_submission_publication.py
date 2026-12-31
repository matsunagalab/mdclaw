"""State, event and result publication through transient filesystem failures."""

import json
import os
from pathlib import Path

import pytest

from mdclaw import _cli, _node
from mdclaw._event import read_events
from mdclaw.node.owner import owner_path, write_owner
from mdclaw.slurm import node_sync


@pytest.mark.parametrize("ownership", ["free", "live", "invalid", "unreadable"])
def test_local_refusal_requires_verifiable_absence(tmp_path, monkeypatch, ownership):
    job = str(tmp_path)
    node = _node.create_node(job, "prep")["node_id"]
    record = owner_path(job, node)
    result = tmp_path / "nodes" / node / "result.json"
    result.write_text('{"worker": "evidence"}')
    if ownership != "free":
        write_owner(job, node, executor="stage_tool", scheme_id=None, role="stage")
    if ownership == "invalid":
        record.write_text("[]")
    if ownership == "unreadable":
        read_text = Path.read_text

        def denied(path, *args, **kwargs):
            if path == record:
                raise PermissionError("owner read interrupted")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)

    refusal = {"code": "refused"}
    _cli._publish_stage_result(refusal, job, node)
    assert json.loads(result.read_text()) == (refusal if ownership == "free" else {"worker": "evidence"})


@pytest.mark.parametrize("fault", ["none", "index", "persistent_index", "event", "after_event", "resubmit"])
def test_clear_slurm_replays_only_missing_publication(tmp_path, monkeypatch, fault):
    job = str(tmp_path)
    node = _node.create_node(job, "prep")["node_id"]
    monkeypatch.setattr(node_sync, "_slurm_job_in_queue", lambda _: False)
    assert not node_sync._stamp_slurm_on_node(job, node, "123", script_file="test", stdout_log="", stderr_log="")
    replace = os.replace
    interrupted = []

    def inject(src, dst, *args, **kwargs):
        target = Path(dst)
        if (not interrupted or fault == "persistent_index") and (
            (fault in ("index", "persistent_index") and target == tmp_path / "progress.json")
            or (fault in ("event", "after_event", "resubmit") and target.parent == tmp_path / "events")
        ):
            interrupted.append(target)
            if fault == "after_event":
                replace(src, dst, *args, **kwargs)
            raise OSError("transient publication failure")
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", inject)
        first = _node.update_workflow_state(job, node_id=node, clear_slurm_metadata=True)
    assert bool(interrupted) == (fault != "none")
    if fault == "index":
        assert first["success"]
        assert _node.inspect_job(job)["nodes"][node]["status"] == "pending"
    elif fault == "persistent_index":
        assert first["code"] == "slurm_node_unavailable"
        assert _node.read_node(job, node)["status"] == "pending"
    else:
        assert first["success"] or first.get("code")
    if fault == "resubmit":
        error, _ = node_sync._reserve_slurm_submission_on_node(job, node, "new", kind="job")
        assert error is None
    else:
        assert _node.update_workflow_state(job, node_id=node, clear_slurm_metadata=True)["success"]
        assert _node.inspect_job(job)["nodes"][node]["status"] == "pending"
    assert _node.read_node(job, node)["status"] == "pending"
    events = read_events(job, node_id=node, event_type="slurm_metadata_cleared")
    assert len(events) == 1
    assert events[0]["details"]["cleared"]["slurm_job_id"] == "123"
    assert events[0]["details"]["prior_status"] == "queued"
