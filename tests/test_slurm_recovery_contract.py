"""Recovery for a reserved worker before and after the scheduler stamps its ID."""

import shlex
import shutil

import pytest

from mdclaw._envelope import next_step
from mdclaw._node import NodeAlreadyRunningError, begin_node, complete_node, create_node, read_node
from mdclaw.node.failure import trace_failure
from mdclaw.slurm import node_sync as sync
from tests.test_crystal_water_contracts import _box
from tests.test_md_run_guard import _cli


@pytest.fixture(autouse=True)
def _local_worker(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("tool,args", [
    ("build_hybrid_system", ["--mutation", "A:A1G"]),
    ("build_decoupled_system", []),
])
@pytest.mark.parametrize("surface", ["next", "trace_failure"])
def test_failed_worker_keeps_upstream_recovery(tmp_path, monkeypatch, capsys, tool, args, surface):
    job = str(tmp_path / "job")
    source = create_node(job, "source")["node_id"]
    complete_node(job, source, artifacts={})
    job, solv, _ = _box(tmp_path)
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    assert not sync._stamp_slurm_on_node(job, node, "1001", script_file="x", stdout_log="o", stderr_log="e")
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    code, out = _cli(["--job-dir", job, "--node-id", node, tool, *args], capsys)
    assert code == 1 and out["code"] == "crystal_waters_tool_unsupported"
    assert read_node(job, node)["status"] == "failed"

    # Both views must render the same recipe after a move, without touching
    # the sealed failure evidence or borrowing the old job's absolute path.
    moved = shutil.copytree(job, tmp_path / "another user's job")
    folder = moved / "nodes" / node
    files = [folder / "node.json", folder / "artifacts/failure/latest/tool_result.json"]
    before = [path.read_bytes() for path in files]
    expected = ["mdclaw", "create_node", "--job-dir", str(moved),
                "--node-type", "prep", "--parent-node-ids", source]
    if surface == "next":
        assert out["next"]["create_command"] == out["next_command"]
        command = next_step(str(moved), node, {})["create_command"]
    else:
        trace = trace_failure(str(moved), node)
        assert not trace["can_retry_same_node"]
        command, = trace["next_commands"]
        assert trace["tool_result"]["next_command"] == command
        option, = trace["recovery_options"]
        assert option["node_type"] == "prep" and option["parent_node_ids"] == [source]
        assert str(job) not in option["message"]
    assert shlex.split(command) == expected
    assert before == [path.read_bytes() for path in files]


def test_failed_worker_never_suggests_reusing_a_wet_parent_without_a_source(tmp_path, monkeypatch, capsys):
    job, solv, _ = _box(tmp_path)
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    assert not sync._stamp_slurm_on_node(job, node, "1001", script_file="x", stdout_log="o", stderr_log="e")
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    code, out = _cli(["--job-dir", job, "--node-id", node, "build_decoupled_system"], capsys)
    assert code == 1 and out["code"] == "crystal_waters_tool_unsupported"
    assert "create_command" not in out["next"]
    trace = trace_failure(job, node)
    assert not trace["next_commands"]
    option, = trace["recovery_options"]
    assert not option.get("parent_node_ids")
    assert "--keep-waters none" in option["message"]


@pytest.mark.parametrize("stamp", ["1001", "1002", None])
def test_worker_covers_submitter_queue_confirmation(tmp_path, monkeypatch, stamp):
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    # The last squeue can start at the confirmation deadline and take almost
    # a full RPC timeout. A clean worker may have different environment settings.
    monkeypatch.setenv("MDCLAW_SLURM_TIMEOUT", "10")
    monkeypatch.setenv("MDCLAW_SLURM_CONFIRM_SECONDS", "30")
    assert sync._reserve_slurm_submission_on_node(job, node, "intent", kind="single")[0] is None
    monkeypatch.setenv("MDCLAW_SLURM_TIMEOUT", "2")
    monkeypatch.setenv("MDCLAW_SLURM_CONFIRM_SECONDS", "0")
    monkeypatch.setenv("SLURM_JOB_ID", "1001")

    class Clock:
        now = 0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds
            assert self.now < 60  # lost submitters must not hang a worker
            if stamp and self.now >= 49:
                assert not sync._stamp_slurm_on_node(job, node, stamp, script_file="x", stdout_log="o",
                                                     stderr_log="e", submission_intent_id="intent")

    clock = Clock()
    monkeypatch.setattr(sync, "time", clock)
    if stamp == "1001":
        begin_node(job, node)
        assert read_node(job, node)["status"] == "running"
        complete_node(job, node, artifacts={})
    else:
        with pytest.raises(NodeAlreadyRunningError):
            begin_node(job, node)
    assert clock.now >= 49
    meta = read_node(job, node)["metadata"]
    if stamp:
        assert meta["slurm_job_id"] == stamp
        assert not any(key.startswith("slurm_submission_") for key in meta)
    else:
        assert meta["slurm_submission_intent_id"] == "intent"
