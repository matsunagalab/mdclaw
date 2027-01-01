"""External argv are application data. The scheduler never runs this test's payloads."""
import json
import shlex
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.paths import command_path_arguments
from mdclaw.slurm.preflight import submission_preflight
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation

EXTERNAL = [
    'mkdir -p results && python train.py --platform cuda',
    'module load cuda && python train.py --platform cuda',
    'srun -w node python worker.py "$X"',
    'mkdir -p "$OUT" && python train.py --out "$OUT"',
    'source ~/venv/bin/activate && python train.py --platform cpu',
    'python --version && python train.py --platform cpu',
    'f() { worker --dest "$@"; }; f test',
    'mkdir -p results && python train.py --epochs 10',
    'mkdir -p results\npython train.py --platform cuda',
]
CMD = 'mdclaw --job-dir j --node-id prod_001 run_production --platform CUDA'


@pytest.mark.parametrize('script', EXTERNAL)
def test_external_program_has_no_implicit_stage(script):
    result = submission_preflight(script)
    assert result["error"] is None and result["requests_gpu"] is False


@pytest.mark.parametrize("join", [" && ", " || ", " &&\n", "; ", "\n", " | "])
@pytest.mark.parametrize("program", ["./fit", "python3 my_model.py", "srun --nodelist=n ./train",
                                     'srun -w "$HOST" env OMP_NUM_THREADS=2 ./worker'])
def test_external_options_are_data_for_every_boundary(join, program):
    pairs = [("--platform", "cuda"), ("--device-index", "0,1"), ("--job-dir", "dir name"),
             ("--node-id", "other"), ("--json-input", '{"platform":"CUDA"}')]
    for offset in range(len(pairs)):
        args = pairs[offset:] + pairs[:offset]
        spelling = shlex.join([word for pair in args for word in pair]) if offset % 2 else shlex.join(
            [f"{flag}={value}" for flag, value in args])
        text = 'mkdir -p "$OUT"' + join + program + " " + spelling
        result = submission_preflight(text)
        assert result["error"] is None and result["requests_gpu"] is False, text
        assert ("--job-dir", "dir name") in [(k, str(v)) for k, v in command_path_arguments(result["execution"])]


@pytest.mark.parametrize("program", [
    'f() { ./report --input-file "$@"; }; f "/tmp/input data"',
    'mkdir out && ./report --input-file="/tmp/input data";',
])
def test_checked_external_paths_survive_forwarding(program):
    result = submission_preflight(program)
    assert not result["error"]
    assert ("--input-file", "/tmp/input data") in [
        (k, str(v)) for k, v in command_path_arguments(result["execution"])]


@pytest.mark.parametrize("script", ['srun --unknown x tool', 'srun --unknown x tool "$DATA"',
                                     'mkdir x && "$RUN" --platform cuda', 'python -m "$MOD" --json-input x',
                                     'mkdir x && srun -w $HOST python train.py', 'f() { "$@"; }; f "$CMD"'])
def test_ambiguous_external_gets_external_guidance(script):
    for allocated in (False, True):
        result = submission_preflight(script, gpu_allocated=allocated)
        error = result["error"]
        assert error and error["code"] == "script_arguments_invalid" and result["requests_gpu"] is None
        assert "executable" in error["next_action"] and "script" in error["next_action"]
        assert "mdclaw" not in error["next_action"].lower() and "--json-input" not in str(error["hints"])


@pytest.mark.parametrize('script', [
    'true &&\n' + CMD, CMD + ' || echo done', 'echo x && f() { ' + CMD + '; }; f',
    'f() { "$@"; }; true || f ' + CMD, 'f() { shift; "$@"; }; f echo ' + CMD,
    'f() { ' + CMD + '; }; mapfile -C f -c 1 < input',
    'f() { ' + CMD + '; }; set -- f; "$@"', 'f() { ' + CMD + '; }; declare -fr f; unset -f f || :; f',
    'srun -w node ' + CMD + ' --device-index "$DEVICES"', 'worker ' + CMD,
    'worker ' + shlex.quote(CMD), 'worker --wrap=' + shlex.quote('python -m mdclaw._cli --list'),
])
def test_unknown_dispatch_cannot_supply_a_grant(script):
    for allocated in (True, False):
        result = submission_preflight(script, gpu_allocated=allocated)
        assert result["requests_gpu"] is None
        assert result["error"]["code"] == "script_arguments_invalid" and result["error"]["next_action"]


@pytest.mark.parametrize("reverse", [False, True])
def test_only_the_effective_stage_selects_devices(reverse):
    def preflight(flags):
        parts = ['train --node-id arbitrary --device-index 0,1 --platform cuda', CMD + ' ' + flags]
        if reverse:
            parts.reverse()
        return submission_preflight("\n".join(parts))
    assert preflight("")["requests_gpu"] is True
    cpu = preflight("""--json-input '{"platform": "CPU"}'""")
    assert not cpu["error"] and cpu["requests_gpu"] is False
    assert preflight("--device-index 0,1")["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("script", EXTERNAL)
def test_external_submission_retains_the_payload(allocation, kind, script):
    job, ids, scheduler = allocation
    task = dict(job_dir=job, node_id=ids[0], command=script)
    if kind == "single":
        result = submit_job(script, job_dir=job, node_id=ids[0], output_dir=job)
    elif kind == "array":
        result = submit_array_job([task], output_dir=job)
    else:
        result = submit_mps_job([task], output_dir=job)
        assert result["code"] == "mps_task_requires_cuda_platform"
        assert "submit_array_job" in result["next_action"] and "--json-input" not in result["next_action"]
        assert not scheduler.scripts and _node.read_node(job, ids[0])["status"] == "pending"
        return
    assert result["success"] and len(scheduler.scripts) == 1, result
    assert script in scheduler.scripts[0] and "#SBATCH --gpus=" not in scheduler.scripts[0]


@pytest.mark.parametrize("submit", [submit_array_job, submit_mps_job])
@pytest.mark.parametrize("problem", ["cli", "condition", "dynamic", "devices", "external", "placeholder"])
def test_repairs_keep_the_task_and_node(allocation, submit, problem):
    job, ids, scheduler = allocation
    # A rounds segment has its own recovery route. A standalone node can
    # instead accept an edit of its stage arguments on the same task.
    if problem == "condition":
        ids = [ids[0], _node.create_node(job, "prod", conditions={"simulation_time_ns": 2.0})["node_id"]]
    commands = [shlex.join(["mdclaw", "--job-dir", job, "--node-id", nid, "run_production", "--platform", "CUDA"])
                for nid in ids[:2]]
    commands[1] += {"cli": " --gpus 1", "condition": " --simulation-time-ns 1",
                    "devices": " --device-index 0,1", "dynamic": ' --platform "$GPU"',
                    "external": "", "placeholder": " ..."}[problem]
    if problem == "external":
        commands[1] = 'srun --unknown "$N" fit --platform cuda'
    tasks = [dict(command=c, job_dir=job, node_id=n) for c, n in zip(commands, ids)]
    before = [_node.read_node(job, n) for n in ids]
    result = submit(tasks, output_dir=job)
    assert not result["success"] and not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
    assert [_node.read_node(job, n) for n in ids] == before
    action = result["next_action"]
    assert all(token in action for token in ("tasks[1].command", ids[1], submit.__name__)), action
    assert "--script" not in json.dumps(result)
    if problem in {"cli", "condition", "devices"}:
        assert result["corrected_command"] and "corrected_command" in action
    if problem == "external":
        assert "mdclaw" not in action.lower() and "--json-input" not in action


def test_rejected_batch_preserves_member_order(allocation):
    job, ids, scheduler = allocation
    cmd = shlex.join(["mdclaw", "--job-dir", job, "run_segment_batch", "--node-ids", *ids,
                      "--platform", "CUDA", "--device-index", "0,1"])
    task = dict(command=cmd, job_dir=job, node_id=ids[0], batch_node_ids=ids)
    result = submit_mps_job([task], output_dir=job)
    assert result["code"] == "multi_gpu_device_index" and not scheduler.scripts
    action = result["next_action"]
    assert [action.index(n) for n in ids] == sorted(action.index(n) for n in ids)
    assert "tasks[0].command" in action and "--script" not in action


@pytest.mark.parametrize("text", [
    "bash bin/" + CMD, "srun -w node bash bin/" + CMD, 'bash +c "' + CMD + '"',
    'bash /dev/stdin <<< "' + CMD + '"', 'bash /dev/fd/0 <<< "' + CMD + '"',
    'false && handler() { echo "$@"; }; handler ' + CMD,
    'f() { ' + CMD + '; }; g() { mapfile -Cf -c 1; }; g < input',
    'f() { ' + CMD + '; }; g() { readarray -Cf -c 1; }; g < input',
    'for SLURM_JOB_ID in x; do echo --platform cuda; done',
    'for arg in x; do export SLURM_JOB_ID=99; echo --platform cuda; done',
])
def test_uncertain_program_or_scheduler_identity_is_refused(text):
    from mdclaw.slurm.script_check import check_script
    assert check_script(text, job_dir="j", node_id="prod_001").unresolved_shell


@pytest.mark.parametrize("text", [
    'if test -s log; then cat log; fi', 'for f in *.txt; do printf "%s\\n" "$f"; done',
    'echo "\\$(mdclaw run_production --platform CUDA)"', './fit --output-dir /scratch/mdclaw-job',
])
def test_data_only_commands_remain_external(text):
    result = submission_preflight(text)
    assert not result["error"] and result["requests_gpu"] is False


@pytest.mark.parametrize("text", ["grep --file /tmp/patterns data", "grep --file=/tmp/patterns data",
                                  "for arg in x; do grep --file /tmp/patterns data; done"])
def test_path_options_of_data_commands_are_checked(text):
    result = submission_preflight(text)
    assert not result["error"]
    assert ("--file", Path("/tmp/patterns")) in command_path_arguments(result["execution"])


@pytest.mark.parametrize("text,cli", [
    ('srun --unknown x fit --output-dir /tmp/mdclaw', False),
    ('md"claw" run_production --platform "$GPU"', True),
])
def test_advice_uses_the_execution_target(text, cli):
    error = submission_preflight(text)["error"]
    assert ("--json-input" in error["next_action"]) is cli


def test_help_is_not_an_external_application(allocation):
    job, ids, scheduler = allocation
    result = submit_mps_job([dict(command="mdclaw --help", job_dir=job, node_id=ids[0])], output_dir=job)
    assert result["code"] == "mps_task_requires_cuda_platform" and not scheduler.scripts
    assert "external" not in result["message"] and "CUDA" in result["next_action"]


def test_external_placeholder_recovery_has_no_stage_defaults():
    error = submission_preflight("./train --arg ...")["error"]
    assert error["code"] == "script_placeholder_unfilled"
    assert "mdclaw" not in json.dumps(error).lower() and "defaults" not in json.dumps(error).lower()


@pytest.mark.parametrize("wrapper", [
    "mpirun -np 1 python -mmdclaw._cli ", "find . -exec python -ummdclaw._cli ",
    'mpirun -np 1 bash -c "echo start;mdclaw ', 'bash /./dev/stdin <<< "mdclaw ',
    'bash /tmp/../dev/stdin <<< "mdclaw ', 'srun -w node bash //proc/self/fd/0 <<< "mdclaw ',
])
def test_opaque_child_execution_is_never_application_data(wrapper):
    cmd = wrapper + CMD.split(" ", 1)[1] + ' --device-index 0,1' + ('"' if '"' in wrapper else '')
    for explicit in (True, False):
        r = submission_preflight(cmd, gpu_allocated=explicit)
        assert r["requests_gpu"] is None and r["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("child", ["train --platform CUDA", CMD])
def test_launcher_files_remain_visible_alongside_child_paths(child):
    r = submission_preflight("singularity exec --env-file /tmp/vars image.sif " + child)
    assert not r["error"]
    assert ("--env-file", Path("/tmp/vars")) in command_path_arguments(r["execution"])


def test_external_home_path_keeps_shell_meaning():
    from mdclaw.slurm.submit import submission_paths
    r = submission_preflight("./fit --job-dir ~/project")
    assert ("--job-dir", Path.home() / "project", True) in submission_paths(r["execution"], Path.cwd(), [])


@pytest.mark.parametrize("body", [CMD, CMD.replace("mdclaw", "python -m mdclaw._cli")])
def test_uncertain_stage_guidance_does_not_depend_on_line_breaks(body):
    for space in [" ", "\n"]:
        error = submission_preflight("if true; then" + space + body + "; fi")["error"]
        assert error["code"] == "script_arguments_invalid" and "--json-input" in error["next_action"]



@pytest.mark.parametrize("submit", [submit_array_job, submit_mps_job])
@pytest.mark.parametrize("blocker", ["parent", "container", "path"])
def test_task_context_survives_shared_checks(allocation, submit, blocker, monkeypatch):
    job, ids, scheduler = allocation
    if blocker == "parent":
        eq = _node.create_node(job, "eq")["node_id"]
        ids[1] = _node.create_node(job, "prod", parent_node_ids=[eq],
                                   _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
    tasks = [dict(job_dir=job, node_id=nid,
                  command=shlex.join(["mdclaw", "--job-dir", job, "--node-id", nid,
                                      "run_production", "--platform", "CUDA"])) for nid in ids[:2]]
    if blocker != "parent":
        tasks[1]["command"] = "singularity exec --env-file /tmp/local image.sif " + tasks[1]["command"]
    if blocker == "path":
        monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                            lambda p, **kw: "local" if str(p) == "/tmp/local" else None)
    result = submit(tasks, output_dir=job, allow_container_command=(blocker == "path"))
    assert result["code"] == {"parent": "parent_not_submitted", "container": "container_command_in_script",
                              "path": "submission_path_not_shared"}[blocker]
    assert not scheduler.scripts and _node.read_node(job, ids[1])["status"] == "pending"
    action = result.get("next_action", "")
    assert "--script" not in action and submit.__name__ in action and ids[1] in action and "tasks[1]" in action
    if blocker == "parent":
        assert eq in action


@pytest.mark.parametrize("prefix", ["", "true && ", "srun -w node "])
@pytest.mark.parametrize("program", [
    "python -m cProfile -m mdclaw._cli", "python -m arbitrary --module mdclaw._cli",
    "python ./mdclaw/_cli.py", "python -c 'from mdclaw._cli import main; main()'",
    'python - <<< "from mdclaw._cli import main; main()"',
    '. /dev/stdin <<< "mdclaw run_production --platform CUDA"',
])
def test_an_interpreter_program_is_not_a_data_argument(prefix, program):
    for allocated in (True, False):
        command = prefix + program + " " + CMD.split(" ", 1)[1] + " --device-index 0,1"
        result = submission_preflight(command, gpu_allocated=allocated)
        assert result["requests_gpu"] is None and result["error"]["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("head,tail", [("if test -s ready; then", "fi"), ("for f in a b; do", "done")])
@pytest.mark.parametrize("body", ["./train --device-index 0,1", "python train.py --platform cuda",
                                  "srun -w node worker", '"$RUN"', CMD])
def test_conditional_body_uses_the_same_program_boundary(head, tail, body):
    for separator in (" ", "\n"):
        r = submission_preflight(head + separator + body + "; " + tail)
        if body in {'"$RUN"', CMD}:
            assert r["error"]["code"] == "script_arguments_invalid" and r["requests_gpu"] is None
        else:
            assert not r["error"] and r["requests_gpu"] is False



@pytest.mark.parametrize("program", ["python -m train", "./fit", "srun -w node ./fit"])
@pytest.mark.parametrize("data", [
    "--job-dir ./mdclaw-study", "--node-id mdclaw_prod", "--node-id=mdclaw-prod",
    """--json-input '{"name":"mdclaw_results"}'""",
])
def test_project_names_in_application_values_are_data(program, data):
    r = submission_preflight(program + " " + data + " --platform cuda")
    assert not r["error"] and r["requests_gpu"] is False


@pytest.mark.parametrize("program", ["./mdclaw/_cli.p[y]", '"/dev/fd/$fd"', "/dev/fd/[0]", './"$file"'])
@pytest.mark.parametrize("launch", ["python", "srun -w node python", "true && python"])
def test_computed_program_cannot_select_a_stage(launch, program):
    command = launch + " " + program + " " + CMD.split(" ", 1)[1] + " --device-index 0,1"
    r = submission_preflight(command, gpu_allocated=True)
    assert r["error"]["code"] == "script_arguments_invalid" and r["requests_gpu"] is None



@pytest.mark.parametrize("launcher", ["mdclaw", "python -m mdclaw._cli"])
@pytest.mark.parametrize("query", ["--list", "--workflow", "--list-json", "--list-json run_production"])
@pytest.mark.parametrize("extra", ["", "\n./worker --platform cuda", "\n" + CMD])
def test_resource_free_queries_still_open_the_effective_log(launcher, query, extra):
    r = submission_preflight(f"{launcher} --log-file old.log --log-file=/tmp/active.log {query}{extra}")
    assert not r["error"]
    paths = command_path_arguments(r["execution"])
    assert ("--log-file", Path("/tmp/active.log")) in paths
    assert ("--log-file", Path("old.log")) not in paths
    assert r["requests_gpu"] is (extra == "\n" + CMD)


@pytest.mark.parametrize("app", [
    "python -m zipfile -c archive.zip ./mdclaw", "python -m train --model mdclaw",
    "python -m train --job-dir ./mdclaw", "python -m train --job-dir './mdclaw/output file'",
    """python -m train --json-input '{"label":"mdclaw"}'""",
    "python -m train --node-id mdclaw --platform cuda --device-index 0,1",
    "python -m train --node-id mdclaw._cli --platform cuda --device-index 0,1",
])
def test_an_application_value_can_name_the_project(app):
    r = submission_preflight(app)
    assert not r["error"] and r["requests_gpu"] is False


@pytest.mark.parametrize("app", ["python -m runner --no-python ", "python -m runner --exec "])
def test_a_forwarded_cli_is_not_just_an_application_value(app):
    r = submission_preflight(app + CMD + " --device-index 0,1")
    assert r["error"]["code"] == "script_arguments_invalid" and r["requests_gpu"] is None



@pytest.mark.parametrize("program,args", [
    ("python -m zipfile -c archive.zip", ["./mdclaw", "./tests", "./docs"]),
    ("python -m train", ["--job-dir ./mdclaw", "--node-id train", "--platform cuda"]),
    ("python -m train", ["--model mdclaw", "--output results", "data"]),
    ("srun -w n python -m train", ["--channel mdclaw", "--log-file=out.log", "--list"]),
])
def test_module_input_order_does_not_select_the_program(program, args):
    from itertools import permutations

    for order in permutations(args):
        r = submission_preflight(program + " " + " ".join(order))
        assert not r["error"] and r["requests_gpu"] is False


@pytest.mark.parametrize("condition", ["test -s file", "[ -s file ]"])
@pytest.mark.parametrize("form", ["{} && ", "if {}; then "])
def test_literal_file_test_is_not_a_glob(condition, form):
    for app in ("./train --platform cuda", CMD, '"$RUN"'):
        r = submission_preflight(form.format(condition) + app + ("; fi" if form.startswith("if") else ""))
        if app.startswith("./"):
            assert not r["error"] and r["requests_gpu"] is False
        else:
            assert r["error"]["code"] == "script_arguments_invalid" and r["requests_gpu"] is None


@pytest.mark.parametrize("options", ["--hint=nomultithread", "--kill-on-bad-exit=1", "--exclusive=user"])
def test_attached_placement_value_cannot_consume_the_program(options):
    prefix = "srun " + options + " "
    assert not submission_preflight(prefix + "./train --platform cuda")["error"]
    assert submission_preflight(prefix + CMD)["requests_gpu"] is True
    assert submission_preflight(prefix + CMD + " --device-index 0,1")["error"]["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("child", [
    'mdclaw --job-dir j --node-id prod_001 "$TOOL" --platform cuda',
    'mdclaw --job-dir j --node-id prod_001 "${args[@]}"',
    '-m "$MODULE" --job-dir j --node-id prod_001 run_production --platform CUDA',
])
def test_uncertain_forwarding_does_not_establish_an_external_application(child):
    r = submission_preflight("python -m runner " + child, gpu_allocated=True)
    assert r["error"]["code"] == "script_arguments_invalid" and r["requests_gpu"] is None


@pytest.mark.parametrize("prefix", ["python -m runner", "srun -w n python -m train"])
@pytest.mark.parametrize("value", [
    '--node-id run_production', '--node-id=run_production', '--node-id "$SLURM_ARRAY_TASK_ID"',
    '--input-file "$INPUT"', '--seed "$SEED"', '--json-input {}', "--json-input '{}'",
])
def test_external_data_is_not_a_nested_cli_position(prefix, value):
    for data in (value + " --job-dir ./mdclaw", "--job-dir ./mdclaw " + value):
        result = submission_preflight(prefix + " " + data + " --platform cuda --device-index 0,1")
        assert not result["error"] and result["requests_gpu"] is False


@pytest.mark.parametrize("args", [
    '-c modules.zip "$OTHER" mdclaw', '-c "$OUTPUT" ./mdclaw ./tests', '-c "$OUTPUT" ./tests ./mdclaw',
])
def test_archive_inputs_are_not_program_options(args):
    result = submission_preflight("python -m zipfile " + args)
    assert not result["error"] and result["requests_gpu"] is False
