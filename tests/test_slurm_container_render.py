"""Use Bash and a recording function in place of Slurm, CUDA and Singularity."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.config import (
    _build_singularity_command,
    container_bind_error,
    uncontained_mdclaw_warning,
)
from mdclaw.slurm.execution import Execution, MdclawCommand
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.sbatch import (
    _generate_array_sbatch_script,
    _generate_mps_sbatch_script,
    _generate_sbatch_script,
)
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


def test_wrapper_arguments_are_literal(tmp_path):
    runtime = str(tmp_path / "runtime's path")
    image = str(tmp_path / 'data $(printf expanded) "name".sif')
    flags = ["--nv", "--env", "TITLE=$HOME * ' !", "--no-home"]
    container = dict(runtime_resolved=runtime, image=image, extra_flags=shlex.join(flags))
    script = _build_singularity_command("mdclaw --list", container, str(tmp_path))
    args = shlex.split(script)
    assert args[:7] == [runtime, "exec", *flags, "--bind"]
    assert args[-3:] == [image, "mdclaw", "--list"]


@pytest.mark.parametrize("separator", [",", ":"])
def test_unrepresentable_bind_refused(tmp_path, separator):
    root = tmp_path / f"a{separator}b"
    root.mkdir()
    error = container_bind_error([("echo hi", str(root))], {})
    assert error["code"] == "invalid_parameter_value"
    assert error["next_action"]


def test_configured_mapping_is_one_bind(tmp_path):
    command = [("echo hi", str(tmp_path))]
    assert container_bind_error(command, {"bind_paths": [f"{tmp_path}:/work:ro"]}) is None
    bad = container_bind_error(command, {"bind_paths": [f"{tmp_path}:/work,/other"]})
    assert bad["code"] == "invalid_parameter_value"
    assert bad["next_action"]


def test_uncontained_generated_command_warning(monkeypatch):
    monkeypatch.setenv("SINGULARITY_CONTAINER", "example.sif")
    cmd = MdclawCommand(("mdclaw", "--list"))
    for command in (cmd, Execution(cmd, ())):
        assert "container_not_configured" in uncontained_mdclaw_warning([command], None, None)


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
def test_submit_binds_only_the_effective_output(allocation, tmp_path, kind):
    job, nodes, scheduler = allocation
    node = nodes[0]
    config = {"container": {"image": "example.sif", "extra_flags": "--nv"}}
    (tmp_path / ".mdclaw_cluster.json").write_text(json.dumps(config))
    shadow = tmp_path / "ignored:shadow"

    def submit(target):
        data = json.dumps({"platform": "CUDA", "output_dir": str(target)})
        cmd = MdclawCommand(("mdclaw", "--job-dir", job, "--node-id", node, "run_production",
                             "--output-dir", str(shadow), "--json-input", data))
        if kind == "single":
            return submit_job(cmd, job_dir=job, node_id=node, output_dir=job)
        dispatch = submit_array_job if kind == "array" else submit_mps_job
        return dispatch([dict(command=cmd, job_dir=job, node_id=node)], output_dir=job)

    before = _node.read_node(job, node)
    bad = tmp_path / "invalid,bind"
    error = submit(bad)
    assert error["code"] == "invalid_parameter_value" and error["next_action"], error["message"]
    assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert _node.read_node(job, node) == before and not bad.exists()

    target = tmp_path / "kept $HOME's"
    result = submit(target)
    assert result["success"], result
    script, = scheduler.scripts
    args = shlex.split(next(line for line in script.splitlines() if " --bind " in line))
    binds = args[args.index("--bind") + 1].split(",")
    assert str(target) in binds and target.is_dir()
    assert str(shadow) not in binds and not shadow.exists()


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("use_container", [True, False])
def test_wrapper_preserves_argv(tmp_path, monkeypatch, kind, use_container):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("mdclaw.slurm.sbatch.get_module_loads", lambda: [])
    output = tmp_path / 'out "$HOME" $(printf changed)'
    output.mkdir()
    job = str(tmp_path / "job's data\nprintf bad >> \"$TRACE\"\n#")
    source = str(tmp_path / "source ' $HOME")
    inputs = str(tmp_path / "input files")
    mapped = f"{inputs}:/app:ro"
    image = str(tmp_path / "the 'image' $HOME.sif")
    flags = ["--cleanenv", "--nv", "--env", "TITLE=$HOME * ' !"]
    container = dict(image=image, extra_flags=shlex.join(flags), source_mode="overlay",
                     source_root=source, bind_paths=[mapped])
    argv = ("mdclaw", "run_production", "--job-dir", job, "--json-input", '{"name":"a b"}',
            "", "first\nsecond", "single' $HOME * \" $(printf changed)")
    cmd = Execution(MdclawCommand(argv), (("--job-dir", job),))
    name = "test's $(printf changed)"
    common = dict(job_name=name, partition=None, cpus_per_task=1, gpus=1, gres=None,
                  time_limit="00:10:00", memory=None, dependency=None, output_dir=str(output),
                  account=None, qos=None, extra_sbatch=None, environment=None if use_container else ":",
                  stdout_log=str(output / "out"), stderr_log=str(output / "err"), container=container)
    tasks = [dict(command=cmd, job_dir=job, node_id="prod_001")]
    if kind == "single":
        script = _generate_sbatch_script(cmd, nodes=1, ntasks=1, nodelist=None, **common)
    elif kind == "array":
        script = _generate_array_sbatch_script(tasks, max_concurrent=None, **common)
    else:
        script = _generate_mps_sbatch_script(tasks, active_thread_percentage=50, **common)

    prefix = r"""
singularity() { printf '%s\0' "$@" >> "$TRACE"; }
mdclaw() { printf '%s\0' mdclaw "$@" >> "$TRACE"; }
nvidia-cuda-mps-control() { :; }
hostname() { :; }
mkdir() { printf '%s\0' "$@" > "$DIRS"; }
rm() { :; }
"""
    trace = tmp_path / "trace"
    dirs = tmp_path / "dirs"
    scratch = str(tmp_path / "scratch files")
    env = dict(PATH="/dev/null", TRACE=str(trace), DIRS=str(dirs), TMPDIR=scratch,
               SLURM_JOB_ID="123", SLURM_ARRAY_JOB_ID="101", SLURM_ARRAY_TASK_ID="0",
               CUDA_VISIBLE_DEVICES="3,4", HOME="expanded")
    shell = ["/bin/bash", "--noprofile", "--norc", "-c", prefix + script]
    if kind == "mps" and use_container:
        bad = subprocess.run(shell, env={**env, "TMPDIR": scratch + ",other"}, timeout=5)
        assert bad.returncode != 0 and not trace.exists() and not dirs.exists()
    subprocess.run(shell, env=env, check=True, timeout=5)
    expected = []
    pipe = f"{scratch}/mdclaw-mps-123/pipe"
    if use_container:
        binds = sorted({str(tmp_path), source, job, mapped} | ({str(output)} if kind == "single" else set()))
        if kind == "mps":
            binds.append(pipe)
        # The runtime consumes a CSV record, including the newline in the job name.
        fields = ['"' + item.replace('"', '""') + '"' if '"' in item else item for item in binds]
        expected = ["exec", *flags, "--bind", ",".join(fields),
                    "--env", "SLURM_JOB_ID=123", "--env", "SLURM_ARRAY_JOB_ID=101",
                    "--env", "SLURM_ARRAY_TASK_ID=0", "--env", "MDCLAW_MPS_SLOT=" + ("0" if kind == "mps" else "")]
        if kind == "mps":
            expected += ["--env", f"CUDA_MPS_PIPE_DIRECTORY={pipe}", "--env",
                         "CUDA_MPS_ACTIVE_THREAD_PERCENTAGE=50", "--env", "CUDA_VISIBLE_DEVICES=3"]
        expected += ["--env", f"PYTHONPATH={source}", image]
    assert trace.read_text().split("\0") == [*expected, *argv, ""]
    if kind == "mps":
        assert dirs.read_text().split("\0") == ["-p", pipe, f"{output}/{name}_123.mps", ""]
        assert (output / f"{name}_123.task0.out").is_file()
        assert (output / f"{name}_123.task0.err").is_file()
