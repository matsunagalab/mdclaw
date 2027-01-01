"""Observe the host and image boundaries with fixed Bash fixtures and a fake scheduler."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.config import _validate_sbatch_directive_values
from mdclaw.slurm.execution import MdclawCommand
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


def _submit(allocation, kind, command, **options):
    job, ids, _ = allocation
    if kind == "single":
        return submit_job(command, job_dir=job, node_id=ids[0], output_dir=job, **options)
    dispatch = submit_mps_job if kind == "mps" else submit_array_job
    task = dict(job_dir=job, node_id=ids[0], command=command)
    return dispatch([task], output_dir=job, **options)


def _argv(allocation):
    job, ids, _ = allocation
    return ["mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production", "--platform", "CUDA"]


# Record the exact payload handed to the configured runtime and where mdclaw
# actually ran. The only child shell runs a fixed test script.
_RECORDER = r"""
mdclaw() { printf '%s\0' "$SCOPE" "$@" >> "$CALLS"; }
export -f mdclaw
record_image() {
    while (( $# )) && [[ $1 != test.sif ]]; do shift; done
    shift || return 90
    printf '%s\0' "$@" >> "$PAYLOAD"
    case "$1" in
        bash) shift; SCOPE=image /bin/bash "$@" ;;
        mdclaw) SCOPE=image "$@" ;;
        *) return 91 ;;
    esac
}
nvidia-cuda-mps-control() { :; }
hostname() { :; }
mkdir() { :; }
rm() { :; }
"""


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("template", [
    "CMD", "structured", "run_stage() { CMD; }; run_stage",
    "export X='from image'\nCMD", "CMD > \"$SCOPE.log\"", "CMD | true",
])
def test_container_owns_entire_program(allocation, tmp_path, kind, template):
    config = {"container": {"image": "test.sif", "runtime": "record_image", "extra_flags": "--nv"}}
    (tmp_path / ".mdclaw_cluster.json").write_text(json.dumps(config))
    argv = _argv(allocation)
    if template != "CMD":
        argv += ["--json-input", json.dumps({"platform": "CUDA", "name": "run's $HOME ; #1"})]
    command = (MdclawCommand(tuple(argv)) if template == "structured"
               else template.replace("CMD", shlex.join(argv)))
    result = _submit(allocation, kind, command)
    assert result["success"], result
    script, = allocation[2].scripts
    payload, calls = tmp_path / "payload", tmp_path / "calls"
    env = dict(PATH="/dev/null", PAYLOAD=str(payload), CALLS=str(calls), SCOPE="host",
               SLURM_ARRAY_TASK_ID="0", SLURM_JOB_ID="1234", TMPDIR=str(tmp_path))
    subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", _RECORDER + script],
                   env=env, check=True, timeout=5)
    expected = argv if template in ("CMD", "structured") else ["bash", "-c", command]
    assert payload.read_text().split("\0") == [*expected, ""]
    assert calls.read_text().split("\0") == ["image", *argv[1:], ""]
    if ">" in template:
        assert (tmp_path / "image.log").is_file() and not (tmp_path / "host.log").exists()


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("environment", [None, "#SBATCH --gpus=8\nexport X=1"])
def test_scheduler_header_ends_before_manual_input(allocation, kind, environment):
    command = "#SBATCH --gpus=7\n" + shlex.join(_argv(allocation))
    result = _submit(allocation, kind, command, environment=environment,
                     job_name="name with spaces", extra_sbatch="--constraint=a100")
    assert result["success"], result
    script, = allocation[2].scripts
    header, separator, body = script.partition("\n:\n")
    assert separator and "#SBATCH --gpus=7" in body
    if environment:
        assert environment in body
    assert all(not line or line.startswith("#") for line in header.splitlines())
    fields = [shlex.split(line)[1:] for line in header.splitlines() if line.startswith("#SBATCH ")]
    assert ["--constraint=a100"] in fields and ["--job-name=name with spaces"] in fields
    assert [field for field in fields if field[0].startswith("--gpus=")] == [["--gpus=1"]]


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
def test_directive_value_cannot_add_an_option(allocation, kind):
    job, ids, scheduler = allocation
    before = _node.read_node(job, ids[0])
    result = _submit(allocation, kind, shlex.join(_argv(allocation)), partition="gpu --gpus=4")
    assert not result["success"] and result["code"] == "sbatch_directive_injection"
    assert result["next_action"] and not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert _node.read_node(job, ids[0]) == before


@pytest.mark.parametrize("field", [
    "partition", "account", "qos", "nodelist", "gres", "memory", "time_limit", "dependency",
])
def test_scheduler_options_require_single_values(field):
    error = _validate_sbatch_directive_values({field: "value\t--gpus=4"})
    assert error["code"] == "sbatch_directive_injection" and error["context"]["field"] == field
    assert error["next_action"]
