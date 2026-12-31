"""A missing lookup is not proof that the previous owner released its node."""

from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, create_node, read_node
from mdclaw.node.lifecycle import _node_reservation
from mdclaw.node.owner import owner_path, read_owner
from mdclaw.slurm.node_sync import _reserve_slurm_submission_on_node
from tests.test_water_refusal_ownership import _other_owner


@pytest.mark.parametrize("operation", ["claim", "submit"])
def test_pending_owner_hidden_from_path_lookups(tmp_path, monkeypatch, operation):
    job = str(tmp_path / "job")
    node = create_node(job, "prep")["node_id"]
    path = owner_path(job, node)

    def hide_owner(method):
        def lookup(self, *args, **kwargs):
            if self == path:
                raise FileNotFoundError("stale negative lookup during heartbeat rename")
            return method(self, *args, **kwargs)
        return lookup

    with _other_owner(job, node, pending=True) as worker:
        before = read_node(job, node)
        with monkeypatch.context() as fault:
            fault.setattr(Path, "read_text", hide_owner(Path.read_text))
            fault.setattr(Path, "stat", hide_owner(Path.stat))
            if operation == "claim":
                with pytest.raises(NodeAlreadyRunningError):
                    with _node_reservation(job, node):
                        pytest.fail("the competing process claimed a live node")
            else:
                error, _ = _reserve_slurm_submission_on_node(job, node, "other", kind="single")
                assert error and error["code"] == "node_already_running"
        assert worker.poll() is None and read_owner(job, node)["pid"] == worker.pid
        assert read_node(job, node) == before
