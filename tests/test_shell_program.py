"""Shell bodies contribute resource hints only when reached."""
import pytest

from mdclaw.slurm.script_check import check_script


@pytest.mark.parametrize("block, expected", [
    ("unused() {\nCMD --platform CUDA\n}\nCMD --platform CPU", {"cpu"}),
    ("function run {\nCMD --platform CUDA\n}\nrun", {"cuda"}),
    ("f ()\n{ CMD --platform CUDA; }\nf", {"cuda"}),
    ("f() ( CMD --platform CPU ); f; f() { CMD --platform CUDA; }; f", {"cpu", "cuda"}),
    ("OUT=$(CMD --platform CUDA\n)", {"cuda"}),
    ("coproc NAME { CMD --platform CUDA; }; wait", {"cuda"}),
    ("{ CMD --platform CPU; CMD --platform CUDA; }", {"cpu", "cuda"}),
    ("note='a\nCMD --platform CUDA\nb'\nCMD --platform CPU", {"cpu"}),
    ("cmd() { CMD --platform CUDA; }; out=$(cmd)", {"cuda"}),
    ("f() { CMD --platform CUDA; }; echo f", set()),
    ("f() { CMD --platform CUDA; }; ( f ); CMD --platform CPU", {"cuda", "cpu"}),
    ("# cmd\nCMD --platform CPU\n# comment\nCMD --platform CUDA", {"cpu", "cuda"}),
])
def test_program(block, expected):
    result = check_script(block.replace("CMD", "mdclaw --job-dir job --node-id prod_001 run_production"))
    assert not result.error and not result.unresolved_shell
    assert result.platforms == expected
    if block.startswith(("function", "f", "coproc", "cmd()")):
        assert not result.commands


@pytest.mark.parametrize("command", [
    "f() { f; mdclaw run_production --platform CUDA; }; f",
    "f() { mdclaw run_production --platform CUDA; ",
    "bash -c 'mdclaw run_production --platform CUDA'",
])
def test_unresolved_execution(command):
    assert check_script(command).unresolved_shell


@pytest.mark.parametrize("launcher, runs", [
    ("env echo", False), ("command -v", False), ("command -V", False),
    ("env TAG=/opt/mdclaw printf %s", False), ("env -u DEBUG", True),
    ("env TAG=/opt/mdclaw time -p", True), ("srun -n 1 env A=b", True),
    ("exec -a label", True), ("srun -n 1 echo", False),
    ("singularity exec --nv image.sif", True), ("command --", True),
])
def test_wrapped_executable(launcher, runs):
    result = check_script(f"{launcher} mdclaw run_production --platform CUDA")
    assert result.platforms == ({"cuda"} if runs else set())


@pytest.mark.parametrize("prefix", [
    "ids=(1 2 3)\necho \"${ids[1]}\"\n",
    "case \"$HOSTNAME\" in\n *) export N=1 ;;\nesac\n",
    "srun --mem 4G ", "srun -o job.log ", 'srun --chdir "$PWD" ',
    "srun --exclusive --gres=gpu:1 ", "srun --mem=4G ",
    "apptainer exec --overlay myfile.img --nv base.sif ",
])
def test_setup_and_wrapper_parameters(prefix):
    result = check_script(prefix + "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1")
    assert result.platforms == {"cuda"}
    assert [c.values["device_index"] for c in result.resource_commands] == ["0,1"]


@pytest.mark.parametrize("call", ["time f", "time -p f", "unset -v f; f", "case abc in abc) f ;; esac"])
def test_implicit_function_invocations(call):
    result = check_script("f() { mdclaw run_production --platform CUDA; }; " + call)
    assert result.platforms == {"cuda"}


@pytest.mark.parametrize("script", [
    "cat <<'TEXT'\nCMD\nTEXT",
    "cat <<TEXT\nCMD\nTEXT",
    "f() { CMD; }; if false; then f() { true; }; fi; f",
])
def test_no_grants_from_unverified_code(script):
    result = check_script(script.replace("CMD", "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA"))
    assert not result.commands
    assert result.unresolved_shell or result.platforms == {"cuda"}


@pytest.mark.parametrize("call, platform, devices", [
    ("--platform CPU", "cpu", None),
    ("--platform CUDA --device-index 0,1", "cuda", "0,1"),
    ("""--json-input '{"platform":"CPU"}'""", "cpu", None),
])
def test_forwarded_options(call, platform, devices):
    result = check_script('f() { mdclaw run_production --platform CUDA "$@"; }; f ' + call)
    assert result.platforms == {platform}
    assert result.resource_commands[0].values.get("device_index") == devices


@pytest.mark.parametrize("middle", [
    "true | unset -f f", "unset -v f", "if true; then :; else f() { :; }; fi",
    "{ f() { :; }; } & wait",
])
def test_possible_calls_preserved(middle):
    result = check_script("f() { mdclaw run_production --platform CUDA; }; " + middle + "; f")
    assert result.platforms == {"cuda"}


@pytest.mark.parametrize("block", [
    "if false\nthen CMD\nfi", "if false; then\nCMD\nfi", "false ||\nCMD", "true &&\nCMD",
])
def test_control_flow_is_not_a_literal_stage(block):
    result = check_script(block.replace("CMD", "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA"))
    assert result.platforms == {"cuda"} and not result.commands


@pytest.mark.parametrize("launcher", ["srun --unknown-option arg", "srun --unknown-option"])
def test_ambiguous_launchers_cannot_hide_devices(launcher):
    from mdclaw.slurm.preflight import task_preflight

    result = task_preflight(f"{launcher} mdclaw run_production --device-index 0,1 --platform CUDA",
                            None, None, gpu_allocated=True)
    assert result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("block", [
    'md"claw" ARGS', "f() { mdclaw ARGS; }; false && f() { :; }; f",
    "f() { mdclaw ARGS; }; if false; then { f() { :; }; }; fi; f",
    "f() { mdclaw ARGS; }; true | { f() { :; }; }; f",
    "f() { mdclaw ARGS; }; g() { f() { :; }; }; if false; then g; fi; f",
    "f() { mdclaw ARGS; }; f=abc\nunset f\nf",
])
def test_function_scope_cannot_mask_device_list(block):
    from mdclaw.slurm.preflight import multi_gpu_preflight

    command = block.replace("ARGS", "--job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1")
    result = check_script(command)
    assert result.platforms == {"cuda"}
    assert multi_gpu_preflight(result)["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("call", [
    'argv=(CMD)\n"${argv[@]}"', 'args=(--platform CPU)\nCMD "${args[@]}"',
    'command eval "CMD"', 'env bash -c "CMD"',
])
def test_opaque_dispatch_never_yields_a_grant(call):
    script = call.replace("CMD", "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA")
    assert check_script(script).unresolved_shell


@pytest.mark.parametrize("runtime", ["apptainer", "singularity"])
def test_warned_container_option_preserves_the_cli(runtime):
    check = check_script(f"{runtime} exec -nv image.sif mdclaw run_production --platform CUDA")
    assert check.platforms == {"cuda"} and not check.unresolved_shell


@pytest.mark.parametrize("tail", ["| true", "|& true", "& wait", ">/dev/null | true"])
def test_defining_an_unused_function_outside_the_parent_is_not_a_call(tail):
    check = check_script("f() { :; }\nf() { mdclaw run_production --platform CUDA; } " + tail + "\nf")
    assert not check.platforms and not check.unresolved_shell


@pytest.mark.parametrize("setup", [
    "env -0 >/dev/null", "srun --version", "check() { :; }\ntrap 'echo $tmp' EXIT",
    "f() { CMD; }\ntrap f EXIT\ntrap - EXIT",
    "f() { CMD; }\nbuiltin trap f EXIT\nf() { :; }",
    "f() { :; }\ntrue | f() { CMD; }\nf",
])
def test_unrelated_setup_cannot_hide_a_literal_cpu_stage(setup):
    command = "mdclaw --job-dir job --node-id prod_001 run_production --platform "
    result = check_script(setup.replace("CMD", command + "CUDA") + "\n" + command + "CPU")
    assert result.platforms == {"cpu"} and not result.unresolved_shell


@pytest.mark.parametrize("call", [
    "trap 'live;' EXIT", "eval 'live; true'", "live() { :; } && true & wait\nlive",
    "trap live EXIT", "builtin trap live EXIT", "true | live() { :; }\nlive",
])
def test_dispatch_retains_the_active_function(call):
    result = check_script("live() { mdclaw run_production --platform CUDA; }\n" + call)
    assert result.platforms == {"cuda"} and not result.commands and not result.unresolved_shell


@pytest.mark.parametrize("call", ["trap 'CMD' EXIT", "builtin eval 'CMD'", "command eval 'CMD'"])
def test_opaque_shell_source_cannot_mask_a_command(call):
    assert check_script(call.replace("CMD", "mdclaw run_production --platform CUDA")).unresolved_shell


@pytest.mark.parametrize("cancel", ["false && trap - EXIT", "if false; then trap - EXIT; fi"])
def test_uncertain_reset_cannot_erase_a_possible_exit_action(cancel):
    script = "live() { mdclaw run_production --platform CUDA; }\ntrap live EXIT\n" + cancel
    check = check_script(script)
    assert check.platforms == {"cuda"} and not check.unresolved_shell


@pytest.mark.parametrize("body", ["echo mdclaw done", "echo /tmp/mdclaw.log"])
def test_interpreter_data_is_not_an_executable(body):
    check = check_script(f"trap '{body}' EXIT\nmdclaw run_production --platform CPU")
    assert check.platforms == {"cpu"} and not check.unresolved_shell


@pytest.mark.parametrize("call", ["bash -o pipefail -c 'CMD'", """bash -c '"$@"' _ CMD"""])
def test_opaque_shell_arguments_are_still_unresolved(call):
    assert check_script(call.replace("CMD", "mdclaw run_production --platform CUDA --device-index 0,1")).unresolved_shell


@pytest.mark.parametrize("wrapper", [
    "srun timeout 5", "env stdbuf -oL", "exec nice -n 5",
    "srun -n 1 timeout --kill-after 2 -s TERM 5m nice -n 1 stdbuf --output=L",
])
@pytest.mark.parametrize("split", [True, False])
def test_nested_launcher_chain_resolves_one_executable(wrapper, split):
    from mdclaw.slurm.preflight import multi_gpu_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA"
    check = check_script(wrapper + " " + cmd + (" --device-index 0,1" if split else ""))
    assert check.platforms == {"cuda"} and not check.unresolved_shell
    assert bool(multi_gpu_preflight(check)) == split
    assert not check_script(wrapper + " echo " + cmd).platforms


@pytest.mark.parametrize("body", ["f() { CMD; }", "function f {\nCMD\n}"])
def test_eval_definition_cannot_be_lost_before_use(body):
    from mdclaw.slurm.preflight import task_preflight

    command = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    result = task_preflight("eval '" + body.replace("CMD", command) + "'\nf", None, None)
    assert result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("script", [
    "f() { CMD; }\ntrap f DEBUG\n:\ntrap - DEBUG",
    "f() { CMD; }\ntrap f ERR\nfalse\ntrap - ERR",
    "install() { trap f EXIT; }\ninstall\nf() { CMD; }",
    "f() { CMD; }\ntrap f EXIT\nexit 0\ntrap - EXIT",
    "f() { CMD; }\nexport -f f mdclaw\n/bin/bash -o pipefail -c f",
])
def test_deferred_and_exported_calls_remain_visible(script):
    from mdclaw.slurm.preflight import multi_gpu_preflight

    command = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    check = check_script(script.replace("CMD", command))
    assert check.platforms == {"cuda"} and not check.commands
    assert multi_gpu_preflight(check)["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("actions", [
    "trap f DEBUG\n:\ntrap - DEBUG\nf() { :; }",
    "trap f ERR\nfalse\ntrap - ERR\nunset -f f",
    "install() { trap f ERR; false; }\ninstall\nf() { :; }",
    "trap f EXIT\nbuiltin exit\ntrap - 0",
    "trap f EXIT\ncommand exit 0\ntrap - EXIT",
])
def test_trap_uses_binding_live_when_it_can_fire(actions):
    from mdclaw.slurm.preflight import multi_gpu_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    check = check_script("f() { " + cmd + "; }\n" + actions)
    assert multi_gpu_preflight(check)["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("body", ["echo /tmp/mdclaw.log", "export CACHE=/tmp/mdclaw"])
def test_eval_data_never_supplies_execution_evidence(body):
    check = check_script(f"eval '{body}'\nmdclaw run_production --platform CPU")
    assert check.platforms == {"cpu"} and not check.unresolved_shell


def test_indirect_function_binding_cannot_hide_an_alias():
    script = "f() { mdclaw run_production --platform CUDA; }\neval 'g() { f; }'\ng"
    assert check_script(script).unresolved_shell


@pytest.mark.parametrize("termination", ["set -e\nfalse", "set -o errexit\nfalse", "exit 3"])
def test_unreached_reset_after_shell_termination(termination):
    cmd = "mdclaw run_production --platform CUDA"
    result = check_script(f"f() {{ {cmd}; }}\ntrap f EXIT\n{termination}\ntrap - 0")
    assert result.platforms == {"cuda"}


@pytest.mark.parametrize("termination", [
    "true | false", "(exit 1)", "eval 'exit 0'", "v=$(false)",
    "stop() ( exit 1; )\nstop", "true && (false)", "{ false; }",
])
def test_termination_in_caller_before_reset(termination):
    from mdclaw.slurm.preflight import submission_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    script = f"set -e\nf() {{ {cmd}; }}\ntrap f EXIT\n{termination}\ntrap - EXIT"
    result = submission_preflight(script)
    assert result["requests_gpu"]
    assert result["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("launch, runs", [
    ("srun pixi run", True), ("env pixi run --frozen --no-install -e cuda118", True),
    ("srun pixi run echo", False), ("srun pixi list", False),
])
def test_environment_command_boundary(launch, runs):
    from mdclaw.slurm.preflight import submission_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    result = submission_preflight(f"{launch} {cmd}")
    assert result["requests_gpu"] == runs
    assert (result["error"] or {}).get("code") == ("multi_gpu_device_index" if runs else None)


@pytest.mark.parametrize("operation", [
    ': "$missing"', 'true "$missing"', "x='${missing:?}'", r'x=\$missing',
    ": /dev/null/*", "true /dev/null/*",
    ': "/dev/null/*"',
    "x=/dev/null/*", ": $?", ": [", ": /dev/null/?", ": /dev/null/[ab]",
    "(true)", "true | true", "eval 'x=1'", "eval ':'", "v=$(true)", "false &",
    "(false) &", "coproc { false; }", ": &", "v=1", "true",
    "< /dev/null/nope", "x=1 < /dev/null/nope", "trap - EXIT < /dev/null/nope", "x=${missing:?}",
    "(false)", "true | false", "eval 'exit 0'", "x=$(false)", "stop() ( false; )\nstop",
])
def test_exit_status_across_command_boundaries(operation):
    _compare_exit_handler(operation)


def _compare_exit_handler(operation, setup=""):
    _compare_resource_calls(f"set -eu\nshopt -s failglob\n{setup}f() {{ CMD; }}\ntrap f EXIT\n{operation}\ntrap - EXIT")


def _compare_resource_calls(body):
    import subprocess
    from mdclaw.slurm.preflight import submission_preflight

    command = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    script = body.replace("CMD", command)
    recorder = "mdclaw() { echo called; }\n"
    observed = subprocess.run(["bash", "--noprofile", "--norc", "-c", recorder + script],
                              env={"PATH": "/bin:/usr/bin"}, capture_output=True, text=True)
    assert observed.stdout in {"", "called\n"}
    result = submission_preflight(script)
    assert result["requests_gpu"] == bool(observed.stdout)
    assert (result["error"] or {}).get("code") == ("multi_gpu_device_index" if observed.stdout else None)


@pytest.mark.parametrize("wrapper", [
    "srun conda run -n production", "srun env -i conda run --no-capture-output --name gpu",
    "srun uv run", "env taskset -c 0", "srun numactl --localalloc", "srun pixi run",
])
def test_resource_checks_survive_environment_and_affinity_wrappers(wrapper):
    from mdclaw.slurm.preflight import submission_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform "
    gpu = submission_preflight(f"{wrapper} {cmd}CUDA --device-index 0,1")
    assert gpu["requests_gpu"] and gpu["error"]["code"] == "multi_gpu_device_index"
    cpu = submission_preflight(f"{wrapper} {cmd}CPU\n{cmd}CUDA", mps_members=["prod_001"])
    assert cpu["error"]["code"] == "mps_task_requires_cuda_platform"
    printed = submission_preflight(f"{wrapper} echo {cmd}CUDA")
    assert not printed["requests_gpu"] and not printed["error"]


@pytest.mark.parametrize("operation", [
    "x=(/dev/null/*)", "x=($missing)", ": $*", ": $@", "x=(a b)",
    'x=("/dev/null/*")', "x=('$missing')", ': "$*"', ': "$@"',
])
def test_array_and_parameter_expansions_obey_the_same_exit_rules(operation):
    _compare_exit_handler(operation, setup="set -- '/dev/null/*'\n")


@pytest.mark.parametrize("elements", [
    "function foo", "time function foo", "case then do", "mdclaw run_production --platform CPU",
    "[0]=a [1]=b", "[0]=/dev/null/*", "[0]=$*", "[0]=$@", '[0]="$missing"',
    "a [1]=b /dev/null/*", "a\n[2]=/dev/null/*", "/dev/null/[ab] [1]=b",
])
def test_array_elements_are_data_with_their_own_expansions(elements):
    _compare_exit_handler(f"x=({elements})", setup="set -- '/dev/null/*'\n")


def test_array_values_cannot_define_a_function_or_obscure_the_next_command():
    from mdclaw.slurm.preflight import submission_preflight

    result = submission_preflight(
        "x=(function foo)\nmdclaw --job-dir job --node-id prod_001 run_production --platform CUDA"
    )
    assert result["requests_gpu"] and not result["error"]


@pytest.mark.parametrize("index", ["0", "1", "07", "08", "09", "9223372036854775808"])
def test_array_index_evaluation_can_terminate_the_shell(index):
    _compare_exit_handler(f"x=([{index}]=a)")


def test_an_array_word_is_not_a_shell_variable_assignment():
    from mdclaw.slurm.preflight import submission_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA --device-index 0,1"
    setup = f"set -eu\nshopt -s failglob\nf() {{ {cmd}; }}\ntrap f EXIT\n"
    # Bash versions differ on expansion of a name=value array element.
    # Observe the possible exit even when the local shell skips the glob.
    result = submission_preflight(setup + "x=(a name=/dev/null/*)\ntrap - EXIT")
    assert result["requests_gpu"] and result["error"]["code"] == "multi_gpu_device_index"
    _compare_exit_handler('x=(a name="/dev/null/*")')


@pytest.mark.parametrize("body", [
    "shopt -s lastpipe\ntrue | { f() { CMD; }; }\nf",
    "true | { f() { CMD; }; }\nf",
    "shopt -s lastpipe\n{ f() { CMD; }; } | true\nf",
    "shopt -s lastpipe\nshopt -u lastpipe\ntrue | { f() { CMD; }; }\nf",
    "f() { CMD; }\nreadonly -f f\nunset -f f\nf",
    "f() { CMD; }\nunset -f f\nf",
    "f() { CMD; }\nreadonly -f f\nf() { :; }\nf",
    "f() { CMD; }\n(readonly -f f)\nunset -f f\nf",
])
def test_shell_scope_owns_function_bindings(body):
    _compare_resource_calls(body)


def test_a_definite_function_removal_does_not_fire_an_exit_trap():
    _compare_exit_handler("g() { :; }\nunset -f g")


@pytest.mark.parametrize("option", [
    "shopt -s lastpipe\nset -m", "if false; then shopt -s lastpipe; fi", "false && shopt -s lastpipe",
])
@pytest.mark.parametrize("body", [
    "f() { CMD; }\ntrue | { trap f EXIT; }\ntrap - EXIT",
    "true | { mdclaw() { :; }; }\nCMD",
])
def test_a_pipeline_tail_may_still_exit_in_a_child(option, body):
    script = f"{option}\n{body}"
    _compare_resource_calls(script)
    assert not check_script(script.replace("CMD", "mdclaw run_production --platform CUDA")).commands


@pytest.mark.parametrize("setup", [
    "echo 'mdclaw ${args[@]}'", 'args=(1 2)\necho "mdclaw ${args[@]}"',
    'args=(1 2)\nexport mdclaw_args="${args[*]}"', "python -c 'print(\"mdclaw ${args[*]}\")'",
])
def test_array_text_in_setup_does_not_change_the_cli(setup):
    from mdclaw.slurm.preflight import submission_preflight

    cmd = "mdclaw --job-dir job --node-id prod_001 run_production --platform CUDA"
    for members in (None, ["prod_001"]):
        result = submission_preflight(f"{setup}\n{cmd}", mps_members=members)
        assert result["requests_gpu"] and not result["error"]
    for executable in ("mdclaw", "python -m mdclaw._cli"):
        assert check_script(executable + ' run_production "${args[@]}"').unresolved_shell


@pytest.mark.parametrize("launch", [
    'python3 "${opts[@]}" -m mdclaw._cli', 'python -m "${opts[@]}" mdclaw._cli',
    'srun "${opts[@]}" mdclaw', 'env "${opts[@]}" python3 -m mdclaw._cli',
    'srun --partition "${opts[@]}" echo mdclaw',
])
def test_dynamic_arity_cannot_hide_the_executable(launch):
    from mdclaw.slurm.preflight import submission_preflight

    script = 'opts=(-B)\n' + launch + ' run_production --platform CUDA --device-index 0,1'
    result = submission_preflight(script)
    assert (result["error"] or {}).get("code") == "script_arguments_invalid"


@pytest.mark.parametrize("launch", ['python -B -m mdclaw._cli', 'python "${empty[@]}" -m mdclaw._cli'])
def test_dynamic_vector_on_a_python_module_is_never_a_log(launch):
    from mdclaw.slurm.preflight import submission_preflight

    script = 'empty=()\nargs=(--platform CUDA)\n' + launch + ' run_production "${args[@]}"'
    result = submission_preflight(script)
    assert (result["error"] or {}).get("code") == "script_arguments_invalid"


@pytest.mark.parametrize("launch", [
    "python -mmdclaw._cli", "python -Bmmdclaw._cli", "python3.12 -m mdclaw._cli",
    'python -m "mdclaw.${mod[@]}"', 'python -m mdclaw._cli"${empty[@]}"',
    'python "${mdclaw_opts[@]}"',
])
def test_python_module_dispatch_cannot_hide_a_dynamic_vector(launch):
    from mdclaw.slurm.preflight import submission_preflight

    setup = "empty=()\nmod=(_cli)\nmdclaw_opts=(-m mdclaw._cli)\nopts=(--platform CUDA --device-index 0,1)"
    line = f"{launch} --job-dir job --node-id prod_001 run_production"
    for args in ('"${opts[@]}"', "--platform CUDA --device-index 0,1"):
        result = submission_preflight(f"{setup}\n{line} {args}")
        assert (result["error"] or {}).get("code") in {"script_arguments_invalid", "multi_gpu_device_index"}


@pytest.mark.parametrize("program", ["-c 'print(1)'", "-B -c 'print(1)'", "-m other", "report.py"])
def test_python_application_arguments_are_data(program):
    command = f'python {program} mdclaw._cli "${{args[@]}}"'
    check = check_script(command + "\nmdclaw run_production --platform CUDA")
    assert check.platforms == {"cuda"} and not check.unresolved_shell


@pytest.mark.parametrize("launch", [
    "python -mmdclaw._cli", "python -Bmmdclaw._cli", "python3.12 -m mdclaw._cli",
    "python -B -m mdclaw._cli", "env python -X dev -Wignore -m mdclaw._cli",
])
def test_static_python_module_dispatch_uses_the_same_resources(launch):
    from mdclaw.slurm.preflight import submission_preflight

    line = f"{launch} --job-dir job --node-id prod_001 run_production --platform CUDA"
    for members in (None, ["prod_001"]):
        result = submission_preflight(line, mps_members=members)
        assert not result["error"] and result["requests_gpu"]
        assert submission_preflight(line + " --device-index 0,1", mps_members=members)["error"]["code"] == (
            "multi_gpu_device_index"
        )


@pytest.mark.parametrize("args", [
    "--version", "-BV", "--help", "--check-hash-based-pycs default report.py", "-c'print(\"mdclaw ${args[*]}\")'",
])
def test_python_setup_in_a_mdclaw_environment_is_not_a_launch(args):
    setup = f"env PYTHONPATH=/opt/mdclaw python {args}"
    check = check_script(setup + "\nmdclaw run_production --platform CUDA")
    assert check.platforms == {"cuda"} and not check.unresolved_shell


@pytest.mark.parametrize("launch", ["mdclaw", "python -m mdclaw._cli"])
@pytest.mark.parametrize("remove", [
    "unset -f NAME", "unset -f NAME;", "unset -f NAME || true", "builtin unset -f NAME",
    "command unset -f NAME", "unset NAME", "if true; then unset -f NAME; fi", "true && unset -f NAME",
    "{ unset -f NAME; }", "if false; then readonly -f NAME; fi\nunset -f NAME",
])
def test_removing_an_override_exposes_the_executable(launch, remove, tmp_path):
    import subprocess
    from mdclaw.slurm.preflight import submission_preflight

    name = launch.split()[0]
    recorder = tmp_path / name
    recorder.write_text("#!/bin/sh\necho called\n")
    recorder.chmod(0o700)
    script = f"{name}() {{ :; }}\n{remove.replace('NAME', name)}\n{launch} --job-dir j --node-id prod_001 run_production --platform CUDA"
    called = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", script], env={"PATH": str(tmp_path)},
                            text=True, capture_output=True, check=True)
    assert called.stdout == "called\n"
    assert submission_preflight(script)["requests_gpu"]
    assert submission_preflight(script + " --device-index 0,1")["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("remove", [
    "if false; then unset -f mdclaw; fi", "false && unset -f mdclaw", "unset mdclaw",
])
def test_a_possible_removal_cannot_grant_a_stage(remove):
    script = f"mdclaw() {{ :; }}\n{remove}\nmdclaw run_production --platform CUDA"
    check = check_script(script)
    assert not check.commands and check.platforms == {"cuda"}


@pytest.mark.parametrize("op", ["unset -f f;", "builtin unset -f f", "{ unset -f f; }"])
def test_definite_removal_has_no_lingering_body(op):
    _compare_resource_calls(f"f() {{ CMD; }}\n{op}\nf")


@pytest.mark.parametrize("launch", [
    'python -m "mdclaw.${mod[0]}"', 'python -m "mdclaw.${mod[@]:0}"',
    'python "${flags[@]:0}" -m mdclaw._cli', 'python "$opts" -m mdclaw._cli',
    'python -mmdclaw.$opts', 'python $empty -m mdclaw._cli',
])
def test_python_dispatch_requires_a_fixed_module_and_options(launch):
    setup = "mod=(_cli)\nflags=(-B)\nopts=-B\nempty="
    check = check_script(f"{setup}\n{launch} run_production --platform CUDA --device-index 0,1")
    assert check.unresolved_shell and not check.commands


def test_python_compatibility_flag_does_not_consume_program():
    script = "env PYTHONPATH=/opt/mdclaw python -tt -c 'print(1)'\npython -tt -m mdclaw._cli run_production --platform CUDA"
    check = check_script(script)
    assert not check.unresolved_shell and check.platforms == {"cuda"}


@pytest.mark.parametrize("launch", [
    'opts=(-m mdclaw._cli)\npython "${opts[@]}"',
    'mod=mdclaw._cli\npython -m "$mod"',
    'arg=-B\nopts=(--platform CUDA --device-index 0,1)\npython "$arg" -m mdclaw._cli',
])
def test_argument_vector_does_not_depend_on_the_spelling_of_the_variable(launch):
    from mdclaw.slurm.preflight import submission_preflight

    line = ' --job-dir j --node-id prod_001 run_production "${opts[@]}"'
    result = submission_preflight(launch + line)
    assert (result["error"] or {}).get("code") == "script_arguments_invalid"


def test_an_unset_override_exposes_cpu_to_mps():
    from mdclaw.slurm.preflight import submission_preflight

    cmd = " --job-dir j --node-id prod_001 run_production --platform "
    script = f"python() {{ :; }}\nunset -f python;\npython -m mdclaw._cli{cmd}CPU\nmdclaw{cmd}CUDA"
    assert submission_preflight(script, mps_members=["prod_001"])["error"]["code"] == "mps_task_requires_cuda_platform"


@pytest.mark.parametrize("end", ["return 0", "true && return", "{ return; }", "if true; then return; fi"])
@pytest.mark.parametrize("effect", ["unset -f f", "f() { :; }"])
def test_return_preserves_a_possible_caller_binding(end, effect):
    _compare_resource_calls(f"f() {{ CMD; }}\ncleanup() {{ {end}; {effect}; }}\ncleanup\nf")


@pytest.mark.parametrize("end", ["(return 0)", "g", "{ g; }"])
def test_return_is_local_to_its_function_or_subshell(end):
    _compare_resource_calls(f"g() {{ return; }}\nf() {{ CMD; }}\ncleanup() {{ {end}; unset -f f; }}\ncleanup\nf")


@pytest.mark.parametrize("filename", ['"/dev/${dev}"', 'report-$id.py', './"$script"'])
def test_fixed_python_script_prefix_cannot_turn_into_an_option(filename):
    _compare_resource_calls(f"dev=null\nid=1\nscript=a.py\npython {filename}\nCMD")


@pytest.mark.parametrize("option, value", [("-W", "ignore"), ("-X", "dev"), ("--check-hash-based-pycs", "default")])
@pytest.mark.parametrize("variable", ["opts", "mdclaw_opts"])
def test_option_operands_cannot_supply_extra_python_arguments(option, value, variable):
    from mdclaw.slurm.preflight import submission_preflight

    script = f'{variable}=({value} -m mdclaw._cli --job-dir j --node-id prod_001)\npython {option} "${{{variable}[@]}}"'
    cmd = script + " run_production --platform CUDA --device-index 0,1"
    assert (submission_preflight(cmd)["error"] or {}).get("code") == "script_arguments_invalid"


@pytest.mark.parametrize("flag, argument", [
    ("-W", "ignore"), ("-W ", "ignore"), ("-X", "dev"), ("-X ", "dev"), ("--check-hash-based-pycs ", "default"),
])
def test_python_control_values_share_one_static_boundary(flag, argument):
    import subprocess
    from mdclaw.slurm.preflight import submission_preflight

    setup = f"opts='{argument} -m mdclaw._cli --job-dir j --node-id prod_001'"
    script = f"{setup}\npython {flag}$opts run_production --platform CUDA --device-index 0,1"
    record = 'python() { printf "%s\\n" "$@"; }\n'
    words = subprocess.check_output(["bash", "--noprofile", "--norc", "-c", record + script], text=True).splitlines()
    assert words[words.index("-m") + 1] == "mdclaw._cli"
    assert (submission_preflight(script)["error"] or {}).get("code") == "script_arguments_invalid"
    literal = script.splitlines()[1].replace("$opts", setup.split("'")[1])
    assert submission_preflight(literal)["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("prefix", ["command --", "command -p", "command -p --", "builtin command --"])
def test_command_prefix_is_shared_with_builtin_effects(prefix):
    from mdclaw.slurm.preflight import submission_preflight

    _compare_resource_calls(f"f() {{ CMD; }}\ncleanup() {{ {prefix} return 0; unset -f f; }}\ncleanup\nf")
    script = f"python() {{ :; }}\n{prefix} unset -f python\npython -m mdclaw._cli"
    cmd = script + " --job-dir j --node-id prod_001 run_production --platform CUDA"
    assert submission_preflight(cmd)["requests_gpu"]
    assert submission_preflight(cmd + " --device-index 0,1")["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("prefix", ["command -v", "command -V", "command -p -v", "command -p -V"])
def test_command_lookup_cannot_remove_the_override(prefix):
    check = check_script(f"mdclaw() {{ :; }}\n{prefix} unset -f mdclaw\nmdclaw run_production --platform CUDA")
    assert not check.platforms and not check.commands


@pytest.mark.parametrize("option", ['-W "$opt"', '-X "$opt"', '--check-hash-based-pycs "$opt"', '-Wignore'])
def test_one_quoted_option_value_cannot_change_python_dispatch(option):
    script = f'opt=ignore\npython {option} -c "print(1)"\nmdclaw run_production --platform CUDA'
    result = check_script(script)
    assert not result.unresolved_shell and result.platforms == {"cuda"}
