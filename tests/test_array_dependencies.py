"""Coverage of a dependency edge can depend on the child array index."""
import pytest

from mdclaw import _node
from mdclaw.slurm import mps, node_sync, submit
from tests.test_submission_contract import allocation as allocation
from tests.test_execution_reservations import _local  # noqa: F401


@pytest.mark.parametrize("kind", ["afterok", "aftercorr"])
@pytest.mark.parametrize("layout", ["aligned", "reversed", "shared", "mps"])
def test_array_parent_coverage(allocation, kind, layout):
    job, _, slurm = allocation
    parents = []
    for idx, sid in enumerate(("41", "42")):
        parent = _node.create_node(job, "eq")["node_id"]
        assert not node_sync._stamp_slurm_on_node(
            job, parent, f"{sid}_{idx}", parent_job_id=sid, array_task_id=idx,
            script_file="s", stdout_log="o", stderr_log="e")
        parents.append(parent)
    slurm.queue = "41_0|RUNNING|41\n42_1|RUNNING|42\n"
    if layout == "shared":
        parents[1] = parents[0]
    if layout == "reversed":
        parents.reverse()
    members = [_node.create_node(job, "prod", parent_node_ids=[p])["node_id"] for p in parents]
    tasks = [dict(command=f"mdclaw --job-dir {job} --node-id {nid} run_production --platform CUDA",
                  job_dir=job, node_id=nid) for nid in members]
    dependency = kind + (":41" if layout == "shared" else ":41:42")
    launch = mps.submit_mps_job if layout == "mps" else submit.submit_array_job
    result = launch(tasks=tasks, output_dir=job, dependency=dependency)
    assert result["success"] and len(slurm.scripts) == 1, result
    missing = {"reversed": "42_1:41_0", "shared": "41_0", "mps": "41_0:42_1"}
    if kind == "aftercorr" and layout in missing:
        dependency += ",afterok:" + missing[layout]
    assert result["dependency"] == dependency and dependency in slurm.scripts[0]
