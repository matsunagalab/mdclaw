"""Keep known launcher operands separate from workload and scheduler identity."""
import subprocess

import pytest

from mdclaw.slurm.preflight import submission_preflight
from mdclaw.slurm.submit import allocation_gpus

CMD = "mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA"


@pytest.mark.parametrize("line", [
    'srun --ntasks-per-node=2 python train.py --epochs "$EPOCHS"',
    'env OMP_NUM_THREADS="$SLURM_CPUS_PER_TASK" python train.py',
    'srun -n "$SLURM_NTASKS" python train.py',
])
def test_known_external_program(line):
    result = submission_preflight(line)
    assert not result["error"] and result["requests_gpu"] is False


@pytest.mark.parametrize("wrapper", [
    'srun -C a100', 'numactl -C 0', 'env FOO="$HOME"', 'srun --constraint a100',
])
def test_fixed_launcher_arguments(wrapper):
    result = submission_preflight(f"{wrapper} {CMD}")
    assert not result["error"] and result["requests_gpu"] is True


@pytest.mark.parametrize("launcher,operand", [
    ("timeout", "1"), ("srun -n", "1"), ("env X=", "x"),
    ("pixi", "run"), ("conda", "run"), ("uv", "run"),
])
@pytest.mark.parametrize("suffix", ["", " --device-index 0,1"])
@pytest.mark.parametrize("expansion", ['$ARGS', '"${EMPTY}"$ARGS'])
def test_split_launcher_operand_can_contain_the_whole_command(launcher, operand, suffix, expansion):
    # Only a recorder function is visible. The final lexical word expands
    # into both a launcher argument and an executable with its own argv.
    command = CMD + suffix
    name = launcher.split()[0]
    gap = "" if launcher.endswith("=") else " "
    script = f"ARGS='{operand} {command}'; {launcher}{gap}{expansion}"
    stub = name + r"""() { printf '%s\0' "$@"; }"""
    run = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", stub + "\n" + script],
                         check=True, env={"PATH": "/dev/null"}, capture_output=True, timeout=5)
    assert run.stdout.decode().split("\0")[-len(command.split())-1:-1] == command.split()
    for allocated in (False, True):
        result = submission_preflight(script, gpu_allocated=allocated)
        assert result["error"] and result["error"]["code"] == "script_arguments_invalid"
        assert result["requests_gpu"] is None and result["error"]["next_action"]


@pytest.mark.parametrize("operand,number", [
    ('"${@:1}"', "1"), ('"${@:1:30}"', "1"), ('"1$@"', "0"), ('"$@"0', "1"),
    ('"${@}0"', "1"), ('"${EMPTY:-$@}"', "1"),
])
def test_only_proven_scalar_expansions_occupy_one_launcher_word(operand, number):
    # Use an inert launcher. Even a quoted word can supply a full argv.
    script = f'f() {{ srun -n {operand}; }}; f {number} {CMD}'
    stub = r"""srun() { printf '%s\0' "$@"; }"""
    trace = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", stub + "\n" + script],
                           check=True, env={"PATH": "/dev/null"}, capture_output=True, timeout=5)
    assert trace.stdout.decode().split("\0")[2] == "mdclaw"
    for allocated in (False, True):
        result = submission_preflight(script, gpu_allocated=allocated)
        assert result["error"]["code"] == "script_arguments_invalid" and result["requests_gpu"] is None


def test_python_control_operand_cannot_supply_a_module():
    script = 'f() { python -W "${@:1}"; }; f ignore -m mdclaw._cli ' + CMD.split(" ", 1)[1]
    result = submission_preflight(script)
    assert result["error"]["code"] == "script_arguments_invalid" and result["requests_gpu"] is None


@pytest.mark.parametrize("launcher", [
    'srun -n "$SLURM_NTASKS"', 'env OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK}"', 'TAG="run label"',
])
def test_device_recovery_does_not_quote_expansions_as_literals(launcher):
    result = submission_preflight(f"{launcher} {CMD} --device-index 0,1")
    error = result["error"]
    assert error["code"] == "multi_gpu_device_index"
    assert not error.get("corrected_command") and "--device-index" in error["next_action"]
    assert not submission_preflight(f"{launcher} {CMD}")["error"]


@pytest.mark.parametrize("launcher", [
    'srun -n "$SLURM_NTASKS"', 'env OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK}"', 'TAG="run label"',
])
@pytest.mark.parametrize("json_input", [False, True])
def test_known_condition_repair_preserves_a_dynamic_launcher(tmp_path, launcher, json_input):
    from mdclaw import _node

    job = str(tmp_path / "job")
    node = _node.create_node(job, "prod", conditions={"simulation_time_ns": 2.0})["node_id"]
    before = _node.read_node(job, node)

    def check(duration):
        args = (f"""--json-input '{{"simulation_time_ns":{duration},"platform":"CUDA"}}'""" if json_input
                else f"--simulation-time-ns {duration} --platform CUDA")
        return submission_preflight(f"{launcher} mdclaw --job-dir {job} --node-id {node} run_production {args}",
                                    job, node)

    error = check(1)["error"]
    assert error["code"] == "node_execution_context_invalid"
    assert "--abandon" not in error["next_action"] and "create_node" not in error["next_action"]
    assert not error.get("corrected_command") and "simulation_time_ns" in error["next_action"]
    assert not check(2)["error"] and _node.read_node(job, node) == before


@pytest.mark.parametrize("snippet", [
    'set -e; FUNC; f', 'set -euo pipefail # strict\nFUNC; f',
    'set -o pipefail\nFUNC; f | grep Finished', 'nvidia-smi\nFUNC; f',
])
def test_fixed_function_with_setup_and_output(snippet):
    result = submission_preflight(snippet.replace("FUNC", "f() { " + CMD + "; }"))
    assert not result["error"] and result["requests_gpu"] is True


@pytest.mark.parametrize("setup", [
    'S=SLURM_ARRAY_TASK_ID=1\nexport "$S"', 'export SLURM_ARRAY_TASK_ID+=1',
    'export -n SLURM_ARRAY_TASK_ID', 'export MDCLAW_MPS_SLOT=3',
])
def test_setup_has_a_literal_non_reserved_destination(setup):
    _, error = allocation_gpus(1, None, None, environment=setup)
    assert error and error["code"] == "script_arguments_invalid" and error["next_action"]


@pytest.mark.parametrize("prefix", [
    'env -u MDCLAW_MPS_SLOT', 'env --unset=SLURM_ARRAY_TASK_ID', 'env -uSLURM_JOB_ID',
    'S=SLURM_ARRAY_TASK_ID=1; export "$S";', 'export -n SLURM_ARRAY_TASK_ID;',
])
def test_identity_is_not_a_user_option(prefix):
    result = submission_preflight(f"{prefix} {CMD}", gpu_allocated=True)
    assert result["error"] and result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("option", ["-q other", "--depend=afterany:1", "--depen=afterok:2"])
def test_reserved_scheduler_abbreviations(option):
    assert allocation_gpus(1, None, option)[1]["code"] == "invalid_parameter_value"


@pytest.mark.parametrize("dispatch", [
    'python -m "$MODULE" $ARGS', 'srun -n 1 "$@"', 'bash -c "$RUN"', 'pixi run "' + CMD + '"',
    'python -m "$m" "${j}-dir" j "${n}-id" prod_001 run_production "${p}form" CUDA',
])
def test_opaque_dispatch_needs_no_literal_cli_marker(dispatch):
    result = submission_preflight(dispatch, gpu_allocated=True)
    assert result["error"] and result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("flag", ["--list", "--list-json", "--version", "--workflow"])
def test_information_flag_after_the_tool_is_not_a_cli_query(flag):
    cmd = "mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA "
    result = submission_preflight(cmd + flag)
    assert result["error"] and result["error"]["code"] == "script_arguments_invalid"
    assert not submission_preflight("mdclaw " + flag)["error"]


def test_linked_command_requires_its_scheduler_environment():
    from mdclaw.slurm.script_check import check_script

    assert check_script("env -i " + CMD, job_dir="j", node_id="prod_001").unresolved_shell


@pytest.mark.parametrize("dispatch", [
    'python -m "$MODULE" $ARGS', 'srun -n 1 "$@"', 'bash -c "$RUN"',
    'OMP_NUM_THREADS=2 "$RUN" $ARGS', 'TAG="two words" "$RUN" "$@"', 'A=1 B=2 "$RUN"',
])
@pytest.mark.parametrize("form", ['{} || exit 1', 'true && {}', 'if true; then {}; fi', '{}\ntrue || exit 2'])
def test_opaque_program_remains_opaque_when_composed(dispatch, form):
    result = submission_preflight(form.format(dispatch), gpu_allocated=True)
    assert result["error"]["code"] == "script_arguments_invalid" and result["requests_gpu"] is None


@pytest.mark.parametrize("option", ["--mem-per-cpu=1G", "--mem-per-gpu=3G", "--tres-per-task=gres/gpu:8",
                                    "--cpus-per-gpu=12", "--ntasks-per-node=24"])
def test_alternative_allocation_options_do_not_bypass_policy(option):
    assert allocation_gpus(1, None, option)[1]["code"] == "invalid_parameter_value"


@pytest.mark.parametrize("setup", ["SLURM_JOB_ID+=1;", "printf -v SLURM_ARRAY_TASK_ID %s 2;",
                                     "read MDCLAW_MPS_SLOT < slot.txt;", "srun --export=MDCLAW_MPS_SLOT=2"])
def test_linked_job_reserves_identity_names(setup):
    from mdclaw.slurm.script_check import check_script

    assert check_script(setup + " " + CMD, job_dir="j", node_id="prod_001").unresolved_shell
