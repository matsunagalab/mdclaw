"""Every sbatch call must retain its own script through concurrent submissions."""

import itertools
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from mdclaw import _node
from mdclaw.slurm import mps, submit
from tests.test_execution_reservations import _local  # noqa: F401


def _send(folder, route, name, seed):
    job = str(folder / str(seed))
    node = _node.create_node(job, "prod")["node_id"]
    command = (f"mdclaw --job-dir {job} --node-id {node} run_production "
               f"--platform CUDA --random-seed {seed}")
    options = dict(output_dir=str(folder), job_name=name)
    if route == "single":
        result = submit.submit_job(command, job_dir=job, node_id=node, **options)
    else:
        send = mps.submit_mps_job if route == "mps" else submit.submit_array_job
        result = send(tasks=[dict(job_dir=job, node_id=node, command=command)], **options)
    assert result["success"], result
    path = Path(result["script_file"])
    meta = _node.read_node(job, node)["metadata"]
    assert meta["slurm_script_file"] == str(path)
    return path


@pytest.mark.parametrize("outer,inner", list(itertools.product(("single", "array", "mps"), repeat=2)))
@pytest.mark.parametrize("same_name", [True, False])
def test_overlapping_submissions_keep_payload_and_marker(tmp_path, monkeypatch, outer, inner, same_name):
    submissions = []

    def scheduler(cmd, **kwargs):
        assert cmd[0] == "sbatch"
        script = Path(cmd[1])
        payload = script.read_bytes()
        submissions.append((script, payload))
        job_id = 148000 + len(submissions)
        if len(submissions) == 1:
            _send(tmp_path, inner, "run" if same_name else "other", 22)
        return CompletedProcess(cmd, 0, f"Submitted batch job {job_id}\n", "")

    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    first = _send(tmp_path, outer, "run", 11)
    assert len(submissions) == 2
    assert first == submissions[0][0]
    for seed, (path, payload) in zip((11, 22), submissions):
        assert path.read_bytes() == payload
        assert f"--random-seed {seed}".encode() in payload
        assert b"--comment=" in payload


def test_unmanaged_submission_does_not_rewrite_existing_script(tmp_path, monkeypatch):
    original = tmp_path / "run.sbatch"
    original.write_text("#!/bin/sh\necho original\n")
    monkeypatch.setattr("mdclaw.slurm._base.run_command",
                        lambda cmd, **kw: CompletedProcess(cmd, 0, "Submitted batch job 7410\n", ""))
    result = submit.submit_job(script="echo second", output_dir=str(tmp_path), job_name="run")
    assert result["success"], result
    path = Path(result["script_file"])
    assert path != original and "echo second" in path.read_text()
    assert original.read_text() == "#!/bin/sh\necho original\n"
