"""Only fixed recorder fixtures run in Bash, never user input."""
import json
import random
import shlex
import subprocess
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.paths import command_path_arguments
from mdclaw.slurm.preflight import submission_preflight
from mdclaw.slurm.script_check import check_script
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation

_CMD = "mdclaw --job-dir j --node-id prod_001 run_production"
_CASES = ['set -- f\n"$@"', "declare -fr f\nunset -f f || :\nf", "readonly -f f\nunset -f f || :\nf"]


def _argv(script):
    stub = r'''mdclaw() { printf '%s\0' "$@"; }'''
    out = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", stub + "\n" + script],
                         check=True, timeout=5, env={"PATH": "/dev/null"}, capture_output=True)
    return out.stdout.decode().split("\0")[:-1]


@pytest.mark.parametrize("body", _CASES)
@pytest.mark.parametrize("multi", [False, True])
def test_state_dependent_call(body, multi):
    command = _CMD + " --platform CUDA" + (" --device-index 0,1" if multi else "")
    script = "f() { " + command + "; }\n" + body
    assert _argv(script) == command.split()[1:]
    check = check_script(script)
    assert check.unresolved_shell and not check.commands
    for assigned in (False, True):
        result = submission_preflight(script, gpu_allocated=assigned)
        assert result["error"]["code"] == "script_arguments_invalid"
        assert "mdclaw" in result["error"]["next_action"]


@pytest.mark.parametrize("body", _CASES[:2])
@pytest.mark.parametrize("kind", ["single", "array", "mps"])
def test_no_claim_for_opaque_dispatch(allocation, body, kind):
    job, ids, scheduler = allocation
    cmd = shlex.join(["mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production", "--platform", "CUDA"])
    script = "f() { " + cmd + " --device-index 0,1; }\n" + body
    before = _node.read_node(job, ids[0])
    if kind == "single":
        result = submit_job(script, job_dir=job, node_id=ids[0], gpus=1, output_dir=job)
    else:
        submit = submit_array_job if kind == "array" else submit_mps_job
        result = submit([dict(job_dir=job, node_id=ids[0], command=script)], output_dir=job, gpus=1)
    assert not result["success"] and result["next_action"]
    assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert _node.read_node(job, ids[0]) == before


@pytest.mark.parametrize("source", [
    'exe=md; "$exe"claw ARGS', 'env --split-string="mdclaw ARGS"',
    'mdclaw ARGS "$JSON"', 'mdclaw ARGS --device-index "$D"',
    'f() { mdclaw ARGS "$@"; }; shift; f', 'f() { mdclaw ARGS; }; new=f; "$new"',
    'f() { mdclaw ARGS; }; printf -v cmd f; "$cmd"', 'mdclaw ARGS --json-input "$J"',
    'f() { mdclaw ARGS; }; g() { f; }; eval g', 'time bash -c "mdclaw ARGS"',
    'x=1; mdclaw ARGS --device-index {0,1}', 'mdclaw ARGS $EXTRA',
    'xargs mdclaw ARGS', 'cd /tmp\nmdclaw ARGS', 'env -C /tmp mdclaw ARGS',
])
def test_unsupported_is_not_an_allocation_problem(source):
    script = source.replace("ARGS", _CMD.split(" ", 1)[1] + " --platform CUDA")
    for explicit in (False, True):
        result = submission_preflight(script, gpu_allocated=explicit)
        assert (result["error"] or {}).get("code") == "script_arguments_invalid"
        assert result["error"]["next_action"]


def test_inspection_has_no_side_effects(tmp_path):
    marker = tmp_path / "side-effect"
    result = submission_preflight(_CMD + f' --platform "$(touch {marker})"')
    assert result["error"] and not marker.exists()


@pytest.mark.parametrize("script", [
    "echo 'mdclaw --platform CUDA'", "# echo mdclaw\ntrue", 'python report.py --model "$NAME"',
    'trap "echo cleanup" EXIT\nfor x in *.csv; do wc -l "$x"; done',
    'f() { echo "$@"; }; f "mdclaw run_production --platform CUDA"',
    'cat <<EOF\nnormal report\nEOF', "g() { mdclaw run_production --platform CUDA; }; echo OK",
])
def test_non_executable_and_ordinary_scripts(script):
    result = submission_preflight(script)
    assert not result["error"] and not result["requests_gpu"]


def test_fixed_forms_are_invariant_under_representation():
    rng = random.Random(26)
    for _ in range(18):
        text = "".join(rng.choices(" a*'$(x) \\!>~;[]#β", k=13))
        gpu = rng.choice([True, False])
        values = {"name": text, "platform": "CUDA" if gpu else "CPU"}
        flags = ["--platform", "CPU" if gpu else "CUDA", "--json-input", json.dumps(values)]
        args = shlex.join(flags)
        base = _CMD + " " + args
        for script in (base, 'f() { ' + _CMD + ' "$@"; }; f ' + args,
                       "# job\n" + base + " 2>/dev/null", "unused() { echo CUDA; }; " + base):
            assert _argv(script) == _CMD.split()[1:] + flags
            checked = check_script(script)
            assert not checked.error and not checked.unresolved_shell
            assert checked.resource_commands[0].values["name"] == text
            result = submission_preflight(script)
            assert not result["error"] and result["requests_gpu"] == gpu


@pytest.mark.parametrize("source", [
    'install() { echo() { CMD; }; }; install; echo hello',
    'true | python() { :; }\npython -m mdclaw._cli ARGS',
    'true |\n python() { :; }\npython -m mdclaw._cli ARGS',
    'srun -D /tmp CMD', 'uv run --directory /tmp CMD', 'env OPTS=$EXTRA echo mdclaw ARGS',
    'bash -c "$RUN"\nCMD', 'mdclaw ARGS; trap exit EXIT',
])
def test_scope_and_launch_boundaries(source):
    script = source.replace("CMD", _CMD).replace("ARGS", _CMD.split(" ", 1)[1]) + " --platform CUDA"
    assert check_script(script).unresolved_shell


@pytest.mark.parametrize("name,args", [("set", "-e"), ("conda", "activate env"), ("cd", "/")])
def test_function_definitions_cannot_escape_a_static_call(name, args):
    command = _CMD + " --platform CUDA --device-index 0,1"
    script = f"install() {{ {name}() {{ {command}; }}; }}; install; {name} {args}"
    assert _argv(script) == command.split()[1:]
    for allocated in (False, True):
        result = submission_preflight(script, gpu_allocated=allocated)
        assert result["error"]["code"] == "script_arguments_invalid" and result["requests_gpu"] is None


@pytest.mark.parametrize("call", ["f | cat", "f & wait", "true | f"])
def test_fixed_call_in_pipeline(call):
    result = submission_preflight("f() { " + _CMD + " --platform CUDA; }\n" + call)
    assert not result["error"] and result["requests_gpu"]


@pytest.mark.parametrize("source", [
    'xargs python -m mdclaw._cli ARGS', 'command cd /tmp\nCMD',
    'python {-m,mdclaw._cli} ARGS', 'python {-B,-u} -m mdclaw._cli ARGS',
    "RUN='CMD'\ncommand eval '$RUN'", "RUN='CMD'\ncommand trap '$RUN' EXIT",
    "echo 'CMD' | env bash", "echo 'CMD' | xargs -I{} sh -c '{}'",
    r'mdclaw --job-dir "x\$y" --node-id prod_001 run_production --platform CUDA',
    'command "$RUN"', 'CMD --platform "$PLATFORM"',
])
def test_dispatch_must_be_fixed_before_allocation(source):
    cmd = _CMD + " --platform CUDA --device-index 0,1"
    script = source.replace("CMD", cmd).replace("ARGS", cmd.split(" ", 1)[1])
    for explicit in (False, True):
        result = submission_preflight(script, gpu_allocated=explicit)
        assert (result["error"] or {}).get("code") == "script_arguments_invalid"
        assert result["requests_gpu"] is None and result["error"]["next_action"]


@pytest.mark.parametrize("setup", ["cd elsewhere", "export SLURM_ARRAY_TASK_ID=0", _CMD + " --platform CUDA", "mdclaw() { :; }", 'eval "$RUN"'])
@pytest.mark.parametrize("kind", ["single", "array", "mps"])
def test_setup_cannot_supply_a_second_execution(allocation, setup, kind):
    job, ids, scheduler = allocation
    cmd = shlex.join(["mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production", "--platform", "CUDA"])
    kwargs = dict(environment=setup, output_dir=job, gpus=1)
    if kind == "single":
        result = submit_job(cmd, job_dir=job, node_id=ids[0], **kwargs)
    else:
        submit = submit_array_job if kind == "array" else submit_mps_job
        result = submit([dict(job_dir=job, node_id=ids[0], command=cmd)], **kwargs)
    assert result["code"] == "script_arguments_invalid" and result["next_action"]
    assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))


@pytest.mark.parametrize("stage,flags,code,gpu", [
    ({"platform": "CUDA"}, "", None, True),
    ({"platform": "CUDA"}, "--platform CPU", None, False),
    ({"platform": "CPU"}, "--platform CUDA", None, True),
    ({"platform": "CUDA", "device_index": "0,1"}, "", "multi_gpu_device_index", True),
    ({"platform": "CUDA", "device_index": "0,1"}, "--device-index 0", None, True),
])
def test_local_driver_uses_saved_resources(monkeypatch, stage, flags, code, gpu):
    monkeypatch.delenv("MDCLAW_ALLOW_MULTI_GPU", raising=False)
    monkeypatch.setattr("mdclaw.rounds.scheme.read_scheme", lambda *a: {"stage_args": stage})
    result = submission_preflight("mdclaw run_rounds --job-dir j --scheme-id rep " + flags)
    assert (result["error"] or {}).get("code") == code and result["requests_gpu"] is gpu


@pytest.mark.parametrize("stage", ["broken", [], None])
def test_driver_refuses_invalid_inherited_resource_settings(monkeypatch, stage):
    monkeypatch.setattr("mdclaw.rounds.scheme.read_scheme", lambda *a: {"stage_args": stage})
    result = submission_preflight("mdclaw run_rounds --job-dir j --scheme-id rep --platform CUDA")
    assert result["error"]["code"] == "script_arguments_invalid" and result["error"]["next_action"]
    assert result.get("requests_gpu") is None


@pytest.mark.parametrize("stage", ["broken", [], None, True])
def test_explicit_resources_cannot_mask_a_broken_scheme(monkeypatch, stage):
    from mdclaw.rounds import scheme

    monkeypatch.setattr(scheme, "read_scheme", lambda *a: {"stage_args": stage})
    monkeypatch.setattr(scheme, "scheme_state", lambda *a: {"rounds": [], "current_round": 0})
    result = submission_preflight(
        "mdclaw run_rounds --job-dir j --scheme-id rep --platform CUDA --device-index 0", gpu_allocated=True)
    inspection = scheme.inspect_rounds("j", "rep")
    assert not inspection["success"] and inspection["code"] and inspection["next_action"]
    assert result["error"]["code"] == "script_arguments_invalid" and result["error"]["next_action"]


@pytest.mark.parametrize("script", [
    'python3 script.py "$@"', 'printf "%s" "${@}"', 'f() { python worker.py "$@"; }; f "$@"',
    'cd "$SLURM_SUBMIT_DIR"; python train.py --data "$X"', 'set -euo pipefail; cd "$DIR"; echo ok',
])
def test_external_data_does_not_select_a_program(script):
    result = submission_preflight(script)
    assert result["error"] is None and result["requests_gpu"] is False


@pytest.mark.parametrize("script", [
    'cd "$SLURM_SUBMIT_DIR"; ' + _CMD, 'srun -n "$@"', 'python -W "$@"',
    'f() { "$@"; }; f "$@"', _CMD + ' "$@"',
])
def test_opaque_words_at_command_boundaries_remain_unknown(script):
    for allocated in (False, True):
        result = submission_preflight(script, gpu_allocated=allocated)
        assert result["error"]["code"] == "script_arguments_invalid"
        assert result["requests_gpu"] is None


@pytest.mark.parametrize("kind", ["array", "mps"])
def test_duplicate_slot_does_not_publish_a_script(allocation, kind):
    job, ids, scheduler = allocation
    task = dict(job_dir=job, node_id=ids[0],
                command=f"mdclaw --job-dir {job} --node-id {ids[0]} run_production --platform CUDA")
    submit = submit_array_job if kind == "array" else submit_mps_job
    result = submit([task, task], output_dir=job)
    assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert result["code"] == "script_arguments_invalid" and result["next_action"]


@pytest.mark.parametrize("payload", ["null", "1e400", "NaN"])
def test_duration_must_be_finite(allocation, payload):
    job, ids, scheduler = allocation
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production"
    cmd += " --json-input " + shlex.quote('{"simulation_time_ns":' + payload + '}')
    result = submit_job(cmd, job_dir=job, node_id=ids[0], output_dir=job)
    assert not scheduler.scripts and result["code"] == "script_arguments_invalid" and result["next_action"]


@pytest.mark.parametrize("command", ["sudo singularity exec a.sif cat x", "true && apptainer exec a.sif cat x"])
def test_container_guard_survives_unsupported_syntax(command):
    assert submit_job(command)["code"] == "container_command_in_script"


@pytest.mark.parametrize("script", [
    "srun --ntasks-per-node=2 python report.py",
    "srun --gpus-per-node=1 python train.py",
])
def test_ordinary_non_mdclaw_launcher(script):
    result = submission_preflight(script)
    assert not result["error"] and result["requests_gpu"] is False


def test_literal_function_with_standard_prologue():
    result = submission_preflight(
        "set -euo pipefail\nf() { mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA; }\nf")
    assert not result["error"] and result["requests_gpu"] is True


def test_wrapper_cannot_change_array_slot():
    result = submission_preflight(
        "env SLURM_ARRAY_TASK_ID=0 mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA")
    assert result["error"] and result["error"]["code"] == "script_arguments_invalid"


def test_mixed_program_keeps_external_input_paths():
    result = submission_preflight(
        "python report.py --input-file '/shared/project/report 1.csv'\n"
        "mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA")
    assert not result["error"]
    assert ("--input-file", "/shared/project/report 1.csv") in [
        (flag, str(value)) for flag, value in command_path_arguments(result["execution"])]


def test_conditional_execution_cannot_hide_a_computed_command():
    result = submission_preflight('if true; then "$RUN"; fi', gpu_allocated=True)
    assert result["error"]["code"] == "script_arguments_invalid" and result["requests_gpu"] is None


def test_distinct_scheduler_options_are_not_overrides():
    from mdclaw.slurm.submit import allocation_gpus

    assert allocation_gpus(1, None, "--gres-flags=enforce-binding\n--time-min=00:05:00") == (1, None)
