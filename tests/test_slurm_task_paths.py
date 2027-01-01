"""Keep the task that supplied a path attached to its preflight refusal."""
import json
import shlex
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


@pytest.mark.parametrize("submit", [submit_array_job, submit_mps_job])
@pytest.mark.parametrize("problem,code", [
    ("normalized", "submission_path_not_shared"),
    ("missing", "container_bind_missing"),
    ("separator", "invalid_parameter_value"),
    ("configured", "container_bind_missing"),
])
def test_path_refusal_identifies_only_the_affected_task(allocation, tmp_path, monkeypatch, submit, problem, code):
    job, ids, scheduler = allocation
    members = ids[:0:-1] if submit is submit_mps_job else ids[1:2]
    if problem == "normalized":
        path = tmp_path / "alias" / ".." / "local.log"
        monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                            lambda p, **kw: "local" if p == tmp_path / "local.log" else None)
    else:
        container = dict(image="example.sif", extra_flags="--nv")
        if problem == "configured":
            container["bind_paths"] = [str(tmp_path / "shared-missing")]
        (tmp_path / ".mdclaw_cluster.json").write_text(json.dumps({"container": container}))
        path = tmp_path / {"missing": "absent", "separator": "a,b", "configured": "."}[problem] / "run.log"

    def stage(node):
        return ["--node-id", node, "run_production", "--platform", "CUDA"]

    prefix = ["mdclaw", "--job-dir", job]
    second = ["run_segment_batch", "--node-ids", *members, "--platform", "CUDA"] if len(members) > 1 else stage(members[0])
    tasks = [
        dict(job_dir=job, node_id=ids[0], command=shlex.join(prefix + stage(ids[0]))),
        dict(job_dir=job, node_id=members[0], batch_node_ids=members,
             command=shlex.join([*prefix, "--log-file", str(path), *second])),
    ]
    before = [_node.read_node(job, node) for node in ids]
    result = submit(tasks, output_dir=job)
    assert result.get("code") == code, result
    assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert before == [_node.read_node(job, node) for node in ids]
    action = result["next_action"]
    if problem == "configured":
        assert "configure_container" in action and "tasks[" not in action
    else:
        assert submit.__name__ in action and "tasks[1].command" in action, action
        assert ", ".join(members) in action and ids[0] not in action
