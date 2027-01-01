"""Public external payloads use scheduler resources and preserve literal argv."""
import itertools
import json
from pathlib import Path
import subprocess

import pytest

from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_slurm_submit_uncertain import _Slurm


@pytest.fixture
def scheduler(monkeypatch, tmp_path):
    monkeypatch.setenv("MDCLAW_JOBS_FILE", str(tmp_path / "jobs.jsonl"))
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    return slurm


def submit(array, payload, **options):
    if array:
        return submit_array_job([{"external": payload}], **options)
    return submit_job(external=payload, **options)


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("gpus", [0, 2])
@pytest.mark.parametrize("container,environment", [(False, None), (True, None), (True, "export TAG=ok")])
def test_external_round_trip(scheduler, tmp_path, array, gpus, container, environment):
    # No scheduler, image or application is needed. The worker records its actual argument vector.
    exe = tmp_path / "arg writer"
    exe.write_text('#!/bin/bash\nprintf "%s\\0" "$@" > "$RECORD"\n')
    exe.chmod(0o700)
    if container:
        config = {"container": {"image": "test.sif", "runtime": "record_image", "extra_flags": "--nv"}}
        Path(".mdclaw_cluster.json").write_text(json.dumps(config))
    argv = ["--device-index", "0,1", "--platform", "cuda", "--node-id", "run_production",
            "--json-input", '{"platform":"CUDA"}', "--job-dir", "./mdclaw", "a b", "", "水",
            "a'b", '"', "$HOME", "${X}", "*.pdb", "a\n#SBATCH --gpus=9\nb", '$(touch marker)', '; :', '\\']
    Path("mdclaw").mkdir()
    external = {"executable": str(exe), "argv": argv.copy()}
    result = submit(array, external, gpus=gpus, environment=environment)
    assert result["success"], result
    script, = scheduler.scripts
    assert ("#SBATCH --gpus=2" in script) == bool(gpus)
    assert ("record_image" in script) == bool(container and not environment)
    assert not Path("record").exists()
    stub = 'record_image() { while [[ "$1" != test.sif ]]; do shift || exit 5; done; shift; exec -- "$@"; }\n'
    subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", stub + script], check=True, timeout=5,
                   env=dict(PATH="/dev/null", RECORD="record", SLURM_ARRAY_TASK_ID="0", SLURM_JOB_ID="17"))
    assert Path("record").read_bytes().decode().split("\0") == [*argv, ""]
    assert not Path("marker").exists()


# Literal operands from the name-collision corpus. A dollar sign is data.
COLLISIONS = [
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw", "$OTHER"],
    ["-m", "zipfile", "-c", "archive.zip", "$OTHER", "./mdclaw"],
    ["-m", "zipfile", "-c", "archive.zip", "./tests", "$OTHER"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw", "$ROOT/data"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw", "tests/*.py"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw/_cli.py", "./mdclaw/shell.py"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw/*.py"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw", "run_production"],
    ["-m", "zipfile", "-c", "archive.zip", "./mdclaw", "./run_production"],
    ["-m", "train", "--model", "mdclaw", "$INPUT", "--platform", "cuda"],
    ["-m", "train", "--job-dir", "./mdclaw", "--platform", "cuda", "--input-file", "$INPUT"],
    ["-m", "train", "--job-dir", "./mdclaw", "--platform", "cuda", "--input-file", "train.json"],
    ["-m", "train", "--input-file", "$INPUT", "--job-dir", "./mdclaw", "--platform", "cuda"],
]


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("argv", COLLISIONS)
def test_external_module_data(scheduler, array, argv):
    result = submit(array, {"executable": "python", "argv": argv})
    assert result["success"], result
    assert "#SBATCH --gpus" not in scheduler.scripts[0]


@pytest.mark.parametrize("array", [False, True])
def test_all_permutations(scheduler, array):
    # Project names and values may coincide with the CLI and its tools.
    pairs = [("--job-dir", "./mdclaw"), ("--platform", "cuda"), ("--input-file", "$INPUT"),
             ("--node-id", "run_production"), ("--device-index", "0,1"), ("--json-input", "{}")]
    tasks = [{"external": {"executable": "python", "argv": ["-m", "train", *itertools.chain(*order)]}}
             for order in itertools.permutations(pairs if array else pairs[:3])]
    if array:
        result = submit_array_job(tasks)
        assert result["success"] and len(result["tasks"]) == len(tasks), result
    else:
        for task in tasks:
            assert submit_job(**task)["success"]
    assert all("#SBATCH --gpus" not in script for script in scheduler.scripts)


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("payload", [
    {}, [], "echo", {"executable": "", "argv": []}, {"executable": "worker", "argv": "x"},
    {"executable": "worker", "argv": [1]}, {"executable": "worker", "argv": ["x\0"]},
    {"executable": "worker", "argv": [], "script": "x"},
    {"executable": "/opt/bin/mdclaw", "argv": ["run_production"]},
    {"executable": "python", "argv": ["-B", "-m", "mdclaw._cli"]},
    {"executable": "python3.13t", "argv": ["-m", "mdclaw._cli"]},
    {"executable": "python3.12-dbg", "argv": ["-m", "mdclaw._cli"]},
    {"executable": "python3.12", "argv": ["-ummdclaw._cli"]},
    {"executable": "python", "argv": ["-W", "ignore", "-mmdclaw._cli"]},
    {"executable": "python", "argv": ["./mdclaw/_cli.py"]},
    {"executable": "bash", "argv": ["-c", "mdclaw run_production"]},
    {"executable": "env", "argv": ["mdclaw"]}, {"executable": "srun", "argv": ["-n", "1", "mdclaw"]},
    {"executable": "singularity", "argv": ["exec", "test.sif", "mdclaw"]},
])
def test_refusal_is_before_submission(scheduler, array, payload):
    result = submit(array, payload, gpus=2)
    assert result["code"] in {"script_arguments_invalid", "container_command_in_script"}
    assert result["next_action"] and not scheduler.scripts and not list(Path.cwd().glob("*.sbatch"))


def test_exclusive_forms_and_no_stage_grant(scheduler):
    ext = {"executable": "worker", "argv": []}
    task = dict(job_dir=str(Path.cwd()), node_id="prod_001")
    for result in [
        submit_job(), submit_job("echo hi", external=ext), submit_job(external=ext, **task),
        submit_array_job([dict(external=ext, **task)]),
        submit_array_job([{"external": ext}, dict(command="echo hi", **task)]),
        submit_mps_job([{"external": ext}]),
    ]:
        assert not result["success"] and result["code"] and result["next_action"], result
    assert not scheduler.scripts and not list(Path.cwd().glob("*.sbatch"))


@pytest.mark.parametrize("array", [False, True])
def test_external_resources_and_paths_still_checked(scheduler, monkeypatch, array):
    payload = {"executable": "worker", "argv": ["--input-file", "/tmp/in$X.pdb"]}
    monkeypatch.delenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS")
    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                        lambda p, **kw: "local" if str(p) == "/tmp/in$X.pdb" else None)
    result = submit(array, payload)
    assert result["code"] == "submission_path_not_shared"
    if array:
        assert "tasks[0].external" in result["next_action"]
    assert not submit(array, payload, gpus=-1)["success"]
    assert not submit(array, payload, environment="echo bad")["success"]
    assert not scheduler.scripts

@pytest.mark.parametrize("array", [False, True])
def test_no_directory_inferred_from_application_data(scheduler, array):
    config = {"container": {"image": "test.sif", "runtime": "record_image"}}
    Path(".mdclaw_cluster.json").write_text(json.dumps(config))
    result = submit(array, {"executable": "solver", "argv": ["--target-dir", "absent"]})
    assert result["code"] == "container_bind_missing"
    assert not Path("absent").exists() and not scheduler.scripts

@pytest.mark.parametrize("array", [False, True])
def test_explicit_executable_must_be_visible(scheduler, array, monkeypatch):
    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                        lambda p, **kw: "local" if str(p) == "/tmp/solver" else None)
    result = submit(array, {"executable": "/tmp/solver", "argv": []})
    assert result["code"] == "submission_path_not_shared" and not scheduler.scripts
    assert "executable" in result["next_action"]


def test_uncheckable_path_returns_validation_error(scheduler, monkeypatch):
    def unreadable(path, **kwargs):
        if path.name == "too_long":
            raise OSError("File name too long")

    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason", unreadable)
    result = submit_job(external={"executable": "solver", "argv": ["--input-file", "too_long"]})
    assert result["code"] == "submission_path_not_shared" and result["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("submitter", ["submit_job", "submit_array_job", "submit_mps_job"])
def test_manual_refusal_explains_literal_alternative(scheduler, submitter):
    from mdclaw.slurm.preflight import task_preflight

    opts = {}
    if submitter != "submit_job":
        opts["field_name"] = "tasks[2].command"
    if submitter == "submit_mps_job":
        opts["mps_members"] = ["prod_001", "prod_002"]
    error = task_preflight('srun --unknown "$ARGS" tool', None, None, **opts)["error"]
    action = error["next_action"]
    assert error["code"] == "script_arguments_invalid" and not error.get("corrected_command")
    assert '"executable"' in action and '"argv"' in action and "literal" in action
    assert "mdclaw" not in action.lower()
    if submitter == "submit_job":
        assert "--external" in action
    else:
        assert "submit_array_job" in action and "tasks[2].external" in action and "--script" not in action
        assert submitter in action
    assert not scheduler.scripts


@pytest.mark.parametrize("script", [
    'python -m train --model mdclaw data --input-file "$INPUT"',
    'python -m train --model mdclaw data --node-id run_production',
    """python -c 'print("mdclaw", 42)'""",
    """python -c 'print ("mdclaw")'""",
])
def test_fixed_manual_data_stays_external(script):
    from mdclaw.slurm.preflight import submission_preflight

    result = submission_preflight(script)
    assert not result["error"] and result["requests_gpu"] is False


@pytest.mark.parametrize("suffix", [" && /bin/true", " > /tmp/echo"])
def test_command_string_is_not_classified_by_its_last_path(suffix):
    from mdclaw.slurm.preflight import submission_preflight

    stage = "mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    result = submission_preflight(f'pixi run "{stage}{suffix}"', gpu_allocated=True)
    assert result["requests_gpu"] is None and result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("array", [False, True])
def test_unreadable_bind_is_a_validation_error(scheduler, array):
    config = {"container": {"image": "test.sif", "runtime": "record_image"}}
    Path(".mdclaw_cluster.json").write_text(json.dumps(config))
    result = submit(array, {"executable": "solver", "argv": ["--target-dir", "x" * 512]})
    assert result["code"] == "container_bind_missing" and result["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("array", [False, True])
def test_visible_python_entry_point_is_never_external(scheduler, array):
    request = {"executable": "pypy3", "argv": ["-m", "mdclaw._cli", "run_production", "--platform", "CUDA"]}
    result = submit(array, request, gpus=2)
    assert result["code"] == "script_arguments_invalid" and not scheduler.scripts


@pytest.mark.parametrize("exe", ["python3.12d", "python3.13td", "/opt/bin/python3.14t", "pypy3.11"])
def test_versioned_interpreters_share_the_same_program_boundary(exe, scheduler):
    stage = {"executable": exe, "argv": ["-m", "mdclaw._cli", "run_production", "--platform", "CUDA"]}
    assert submit(False, stage, gpus=1)["code"] == "script_arguments_invalid"
    assert not scheduler.scripts
    external = {"executable": exe, "argv": ["-m", "myprogram", "--name", "mdclaw._cli"]}
    assert submit(False, external)["success"]
