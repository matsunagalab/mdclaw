"""Only the stage invocation that sealed a node can publish its result."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from mdclaw import _cli as cli, _node
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.node.failure import trace_failure
from mdclaw.slurm import node_sync as sync
from tests.test_crystal_water_contracts import _box
from tests.test_md_run_guard import _cli
from tests.test_water_route_constraints import _zinc_study


@pytest.fixture(autouse=True)
def _local_worker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    monkeypatch.setattr("mdclaw.node.owner.slurm_job_alive", lambda _: None)


def _queue(job, node):
    assert not sync._stamp_slurm_on_node(job, node, "1001", script_file="x", stdout_log="o", stderr_log="e")


@pytest.mark.parametrize("pause,command,expected", [
    ("_run_tool", ["build_amber_system", "--implicit-solvent", "OBC2", "--no-pablo-auto-download"],
     "node_execution_context_invalid"),
    ("_record_cli_node_failure", ["build_hybrid_system"], "missing_required_arguments"),
    ("record_node_failure", ["build_hybrid_system"], "missing_required_arguments"),
    ("dag_context", ["build_hybrid_system"], "missing_required_arguments"),
], ids=["stage", "failure", "reservation", "output"])
def test_competing_cli_preserves_failed_workers_evidence(tmp_path, monkeypatch, capsys, pause, command, expected):
    job = str(tmp_path / "job")
    source = create_node(job, "source")["node_id"]
    complete_node(job, source, artifacts={})
    job, solv, _ = _box(tmp_path)
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    _queue(job, node)
    folder = Path(job, "nodes", node)
    latest = folder / "artifacts/failure/latest"
    prefix = ["--job-dir", job, "--node-id", node]
    saved = {}
    module = _node if pause == "record_node_failure" else cli
    real = getattr(module, pause)

    def interleave(*args, **kwargs):
        # Delay the competing CLI at different points after preflight. The
        # worker seals the node in a real, separate process before it resumes.
        answer = real(*args, **kwargs) if pause == "dag_context" else None
        proc = subprocess.run(
            [sys.executable, "-m", "mdclaw._cli", *prefix, "build_hybrid_system", "--mutation", "A:A1G"],
            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "SLURM_JOB_ID": "1001"},
            capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 1 and json.loads(proc.stdout)["code"] == "crystal_waters_tool_unsupported"
        manifest = json.loads((latest / "failure_manifest.json").read_text())
        assert manifest["tool"] == "build_hybrid_system" and manifest["exit_code"] == 1
        for path in (folder / "node.json", folder / "result.json", *latest.iterdir()):
            saved[path] = path.read_bytes()
        return answer if pause == "dag_context" else real(*args, **kwargs)

    monkeypatch.setattr(module, pause, interleave)
    code, result = _cli([*prefix, *command], capsys)
    assert code == 1 and result["code"] == expected
    assert saved
    assert [path.name for path, data in saved.items() if path.read_bytes() != data] == []
    assert not result.get("result_file")
    command, = trace_failure(job, node)["next_commands"]
    assert shlex.split(command)[-4:] == ["--node-type", "prep", "--parent-node-ids", source]


@pytest.mark.parametrize("regime", ["implicit", "explicit"])
@pytest.mark.parametrize("queued", [True, False], ids=["worker", "local"])
def test_bad_plan_action_matches_node_state(tmp_path, monkeypatch, capsys, regime, queued):
    opts = _zinc_study(tmp_path, regime)
    job, node = opts["job_dir"], opts["node_id"]
    if queued:
        _queue(job, node)
        monkeypatch.setenv("SLURM_JOB_ID", "1001")
    plan = tmp_path / "study" / "study_plan.json"
    original = plan.read_text()
    plan.write_text("{")
    args = ["--job-dir", job, "--node-id", node, "prepare_complex", "--no-process-proteins"]
    code, result = _cli(args, capsys)
    assert code == 1 and result["code"] == "study_plan_invalid"
    plan.write_text(original)
    trace = trace_failure(job, node)
    assert trace["can_retry_same_node"] is (not queued)
    assert "Restore" in result["next_action"]
    if queued:
        assert read_node(job, node)["status"] == "failed"
        command = result["next"]["create_command"]
        assert "pending" not in result["next_action"]
        assert command in result["next_action"] and trace["next_commands"] == [command]
        assert command in trace["tool_result"]["next_action"]
        assert shlex.split(command)[-4:] == ["--node-type", "prep", "--parent-node-ids", "source_001"]
        monkeypatch.delenv("SLURM_JOB_ID")
        code, branch = _cli(shlex.split(command)[1:], capsys)
        assert code == 0 and branch["node_id"] != node
        args[3] = branch["node_id"]
    else:
        assert read_node(job, node)["status"] == "pending"
        assert "pending" in result["next_action"]
    code, out = _cli(args, capsys)
    assert code == 0 and out["node_status"] == "completed"
    assert json.loads(Path(out["result_file"]).read_text())["success"]


def test_queued_bad_water_mode_branches_before_retry(tmp_path, monkeypatch, capsys):
    opts = _zinc_study(tmp_path, "explicit")
    job, node = opts["job_dir"], opts["node_id"]
    _queue(job, node)
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    code, result = _cli(["--job-dir", job, "--node-id", node, "prepare_complex",
                         "--keep-waters", "unsupported"], capsys)
    assert code == 1 and result["node_status"] == "failed"
    assert "--keep-waters" in result["next_action"]
    assert result["next"]["create_command"] in result["next_action"]
