"""A reservation ends only after the stage or submission outcome is known."""

import subprocess
from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, begin_node, complete_node, create_node, read_node
from mdclaw.node.failure import trace_failure
from mdclaw.node.lifecycle import reserve_during_validation
from mdclaw.node.owner import read_owner
from mdclaw.slurm import node_sync
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_crystal_water_contracts import _atom
from tests.test_execution_reservations import _local, _tasks  # noqa: F401
from tests.test_md_run_guard import _cli
from tests.test_slurm_submit_uncertain import _Slurm


def test_started_prep_records_failure_before_releasing_owner(tmp_path, capsys):
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    job = str(tmp_path / "job")
    source = create_node(job, "source")["node_id"]
    pdb = tmp_path / "input.pdb"
    peptide = _hydrogenated_dipeptide(tmp_path).read_text().split("END")[0]
    pdb.write_text(peptide + _atom(25, 101, 0, 1.012, res="MG") + "END\n")
    complete_node(job, source, artifacts={"structure_file": str(pdb)})
    node = create_node(job, "prep")["node_id"]
    code, result = _cli(["--job-dir", job, "--node-id", node, "prepare_complex"], capsys)
    assert code and result["code"] == "prepared_atoms_overlap"
    failed = read_node(job, node)
    assert failed["status"] == "failed"
    assert trace_failure(job, node)["failure_code"] == result["code"]
    assert Path(job, "nodes", node, failed["artifacts"]["failure"]).is_file()
    assert result["next"]["action"] == "branch"
    assert read_owner(job, node) is None


@pytest.mark.parametrize("start", [False, True])
@pytest.mark.parametrize("raises", [False, True])
def test_exit_preserves_preflight_and_records_started_failures(tmp_path, start, raises):
    job = str(tmp_path / "job")
    node = create_node(job, "prep")["node_id"]

    @reserve_during_validation
    def tool(job_dir, node_id):
        if start:
            begin_node(job_dir, node_id)
        if raises:
            raise RuntimeError("stage interrupted")
        return {"success": False, "code": "prepared_atoms_overlap", "errors": ["atoms overlap"]}

    if raises:
        with pytest.raises(RuntimeError, match="stage interrupted"):
            tool(job, node)
    else:
        assert not tool(job, node)["success"]
    data = read_node(job, node)
    assert data["status"] == ("failed" if start else "pending")
    assert read_owner(job, node) is None
    if start:
        assert data["artifacts"]["failure"]
        assert ("interrupted" if raises else "overlap") in str(data["metadata"]["errors"])


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("outcome", ["interrupt", "lookup", "disconnect", "unknown", "refused"])
def test_submitter_retains_unresolved_intents(tmp_path, monkeypatch, kind, outcome):
    tasks, nodes = _tasks(tmp_path, kind)
    slurm = _Slurm()

    looked_up = False

    def scheduler(cmd, **kwargs):
        nonlocal looked_up
        if outcome == "lookup" and not looked_up and cmd[:2] == ["squeue", "--me"]:
            looked_up = True
            raise KeyboardInterrupt
        if cmd[0] == "sbatch":
            slurm.scripts.append(Path(cmd[1]).read_text())
            if outcome == "interrupt":
                raise KeyboardInterrupt
            reason = {
                "disconnect": "Batch job submission failed: Software caused connection abort",
                "lookup": "Socket timed out on send/recv operation",
                "unknown": "controller did not send a reply",
                "refused": "invalid partition specified: not-a-queue",
            }[outcome]
            raise subprocess.CalledProcessError(1, cmd, stderr="sbatch: error: " + reason)
        return slurm(cmd, **kwargs)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    try:
        if kind == "single":
            nodes = nodes[:1]
            job, node = nodes[0]
            result = submit_job("bash run.sh", job_dir=job, node_id=node, output_dir=str(tmp_path))
        else:
            submit = submit_array_job if kind == "array" else submit_mps_job
            result = submit(tasks=tasks, output_dir=str(tmp_path))
    except KeyboardInterrupt:
        assert outcome in {"interrupt", "lookup"}
    else:
        if outcome == "refused":
            assert result["code"] == "slurm_submit_failed"
            assert all(not read_node(*n)["metadata"].get("slurm_submission_intent_id") for n in nodes)
            return
        assert result.get("code") == "slurm_submit_uncertain" and "check_job" in result["next_action"]
    assert len(slurm.scripts) == 1
    for pair in nodes:
        meta = read_node(*pair)["metadata"]
        assert meta.get("slurm_submission_uncertain_at") and meta.get("slurm_submission_intent_id")
        assert read_node(*pair)["status"] == "pending"
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", "99999")
        if kind == "array":
            worker.setenv("SLURM_ARRAY_JOB_ID", "99999")
            worker.setenv("SLURM_ARRAY_TASK_ID", "0")
        with pytest.raises(NodeAlreadyRunningError):
            begin_node(*nodes[0])
    assert node_sync.settle_uncertain_submission(*nodes[0])["outcome"] == "not_submitted"
