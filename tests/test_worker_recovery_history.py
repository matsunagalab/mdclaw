"""Worker retries must respect both sealed results and released reservations."""

import shlex
import shutil
from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, begin_node, complete_node, create_node, read_node
from mdclaw.node.owner import read_owner
from mdclaw.slurm import node_sync as sync
from tests.test_crystal_water_contracts import _box
from tests.test_md_run_guard import _cli


@pytest.fixture(autouse=True)
def _local_worker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    monkeypatch.setattr(sync, "_slurm_job_in_queue", lambda _: None)


def _stamp(job, node, job_id, **kwargs):
    assert sync._stamp_slurm_on_node(job, node, job_id, script_file="job.sh",
                                     stdout_log="out", stderr_log="err", **kwargs) is None


def _failed_topo(tmp_path, monkeypatch, capsys, tool, args, with_source=True):
    job = str(tmp_path / "job")
    if with_source:
        source = create_node(job, "source")["node_id"]
        complete_node(job, source, artifacts={})
    job, solv, _ = _box(tmp_path)
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    _stamp(job, node, "1001")
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", "1001")
        code, out = _cli(["--job-dir", job, "--node-id", node, tool, *args], capsys)
    assert code == 1 and out["code"] == "crystal_waters_tool_unsupported"
    assert read_node(job, node)["status"] == "failed"
    return job, node


@pytest.mark.parametrize("tool,args", [
    ("build_hybrid_system", ["--mutation", "A:A1G"]),
    ("build_decoupled_system", []),
])
@pytest.mark.parametrize("with_source", [True, False])
def test_terminal_retry_preserves_upstream_remedy(tmp_path, monkeypatch, capsys, tool, args, with_source):
    job, node = _failed_topo(tmp_path, monkeypatch, capsys, tool, args, with_source)
    moved = shutil.copytree(job, tmp_path / "another user's job")
    code, out = _cli(["--job-dir", str(moved), "--node-id", node, tool, *args], capsys)
    assert code == 1 and out["code"] == "node_terminal"
    assert "--keep-waters none" in out["next_action"]
    advice = " ".join([*out["hints"], out["next_action"]])
    assert "same parents" not in advice and "--node-type topo" not in advice
    assert str(job) not in advice
    if with_source:
        command = out["next"]["create_command"]
        assert command in out["next_action"]
        assert shlex.split(command)[-6:] == [
            "--job-dir", str(moved), "--node-type", "prep", "--parent-node-ids", "source_001"]
    else:
        assert "create_command" not in out["next"] and "create_node" not in advice


@pytest.mark.parametrize("after_preflight", [False, True])
def test_terminal_retry_cannot_replace_the_stage_result(tmp_path, monkeypatch, capsys, after_preflight):
    tool = "build_decoupled_system"
    job, node = _failed_topo(tmp_path, monkeypatch, capsys, tool, [])
    folder = Path(job, "nodes", node)
    files = [folder / "node.json", folder / "result.json", *(folder / "artifacts/failure/latest").iterdir()]
    before = [path.read_bytes() for path in files]
    if after_preflight:
        # Another worker sealed the node between preflight and the locked claim.
        monkeypatch.setattr("mdclaw._cli._node_type_preflight_error", lambda **kw: None)
        monkeypatch.setattr("mdclaw._cli._run_tool", lambda *args: begin_node(job, node))
    code, out = _cli(["--job-dir", job, "--node-id", node, tool], capsys)
    assert code == 1 and out["code"] == "node_terminal"
    for path, contents in zip(files, before):
        assert path.read_bytes() == contents, path
    assert "--keep-waters none" in out["next_action"]
    assert not out.get("result_file")


@pytest.mark.parametrize("first,stamp", [
    ("1001", {}),
    ("1001_0", {"array_task_id": 0, "parent_job_id": "1001"}),
    ("1001", {"mps_slot": 0}),
], ids=["single", "array", "mps"])
@pytest.mark.parametrize("rollback", [False, True])
def test_older_worker_stays_revoked_across_releases(tmp_path, monkeypatch, first, stamp, rollback):
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    _stamp(job, node, first, **stamp)
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    _stamp(job, node, "1002")
    if rollback:
        assert sync._rollback_slurm_stamp_on_node(job, node, "1002", "pending") is None
    else:
        assert sync.clear_slurm_submission_on_node(job, node)["success"]
    before = read_node(job, node)
    for worker in ("1002", first):
        with monkeypatch.context() as env:
            env.setenv("SLURM_JOB_ID", worker.split("_")[0])
            if "_" in worker:
                env.setenv("SLURM_ARRAY_JOB_ID", "1001")
                env.setenv("SLURM_ARRAY_TASK_ID", "0")
            with pytest.raises(NodeAlreadyRunningError):
                begin_node(job, node)
        assert before == read_node(job, node)
        assert read_owner(job, node) is None
    _stamp(job, node, "1003")
    monkeypatch.setenv("SLURM_JOB_ID", "1003")
    begin_node(job, node)
    complete_node(job, node, artifacts={})
    assert read_node(job, node)["status"] == "completed"


def test_older_clear_marker_survives_an_upgrade(tmp_path, monkeypatch):
    job = str(tmp_path / "job")
    node = create_node(job, "prod", _metadata={"last_cleared_slurm_job_id": "1001"})["node_id"]
    _stamp(job, node, "1002")
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)
    # An unrelated manual allocation can still run an unreserved node.
    monkeypatch.setenv("SLURM_JOB_ID", "2000")
    begin_node(job, node)
    complete_node(job, node, artifacts={})


@pytest.mark.parametrize("surface", ["status", "submit", "clear"])
def test_status_change_on_failed_worker_uses_the_same_remedy(tmp_path, monkeypatch, capsys, surface):
    from mdclaw._node import update_node_status

    job, node = _failed_topo(tmp_path, monkeypatch, capsys, "build_decoupled_system", [])
    if surface == "submit":
        out = sync._validate_node_ready_for_slurm_submit(job, node)
    elif surface == "clear":
        out = sync.clear_slurm_submission_on_node(job, node)
    else:
        out = update_node_status(job, node, "pending")
    assert out["code"] == "node_terminal"
    assert "--node-type prep --parent-node-ids source_001" in out["next_action"]
    assert "--keep-waters none" in out["next_action"]
    assert "same parents" not in " ".join(out["hints"])
