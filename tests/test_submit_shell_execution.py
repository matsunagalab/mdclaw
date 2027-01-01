"""Compare real submission decisions with argv captured from fixed Bash examples."""

import argparse
import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.submit import submit_array_job, submit_job


@pytest.fixture
def sbatch(tmp_path, monkeypatch):
    scripts = []

    def record(argv, **kwargs):
        assert argv[0] == "sbatch"
        scripts.append(Path(argv[1]).read_text())
        return subprocess.CompletedProcess(argv, 0, "Submitted batch job 141980\n", "")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")
    monkeypatch.setenv("MDCLAW_SLURM_CONFIRM_SECONDS", "0")
    monkeypatch.delenv("MDCLAW_ALLOW_MULTI_GPU", raising=False)
    monkeypatch.setattr("mdclaw.slurm._base.check_external_tool", lambda name: name == "sbatch")
    monkeypatch.setattr("mdclaw.slurm._base.run_command", record)
    return scripts


def _task(job, snippet):
    node = _node.create_node(job, "prod")["node_id"]
    cmd = shlex.join(["mdclaw", "--job-dir", job, "--node-id", node, "run_production"])
    return dict(job_dir=job, node_id=node, command=snippet.replace("CMD", cmd))


def _executed_args(task):
    # Only test literals are run here. A shared trace file, independent of stdout,
    # also captures substitutions and coprocess calls. Check for exactly one call.
    trace = Path(task["job_dir"]) / (task["node_id"] + ".argv")
    trace.write_bytes(b"")
    stub = r'''mdclaw() { printf '%s\0' "$@" >> "$TRACE"; }'''
    subprocess.run(
        [shutil.which("bash"), "--noprofile", "--norc", "-c", stub + "\n" + task["command"]],
        env={"PATH": "", "TRACE": str(trace), "PLATFORM": "CUDA"},
        check=True, timeout=5,
    )
    *argv, end = trace.read_text().split("\0")
    assert end == "" and argv.count("run_production") == 1
    assert argv[:5] == ["--job-dir", task["job_dir"], "--node-id", task["node_id"], "run_production"]
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--platform")
    parser.add_argument("--device-index")
    parser.add_argument("--json-input", type=json.loads)
    args = vars(parser.parse_args(argv[5:]))
    # --json-input supplies the whole tool payload. Omitted tool parameters
    # use their defaults even when the corresponding flags were also given.
    payload = args.pop("json_input")
    if payload is not None:
        return {"platform": "auto", "device_index": None, **payload}
    return args


def _submit(kind, tasks, gpus=0):
    job = tasks[0]["job_dir"]
    if kind == "job":
        task, = tasks
        return submit_job(task["command"], job_dir=job, node_id=task["node_id"], output_dir=job, gpus=gpus)
    return submit_array_job(tasks=tasks, output_dir=job, gpus=gpus)


def _check_resources(kind, tasks, scripts, gpus=0, *, expected_status="checked"):
    calls = [_executed_args(task) for task in tasks]
    before = [_node.read_node(t["job_dir"], t["node_id"]) for t in tasks]
    result = _submit(kind, tasks, gpus)
    if any("," in (args["device_index"] or "") for args in calls):
        assert scripts == [] and not result["success"], result
        assert result["code"] == "multi_gpu_device_index"
        assert result["next_action"]
        assert [_node.read_node(t["job_dir"], t["node_id"]) for t in tasks] == before
    else:
        assert result["success"], result
        script, = scripts
        directives = [line for line in script.splitlines() if line.startswith(("#SBATCH --gpus", "#SBATCH --gres"))]
        gpu = gpus or any(args["platform"] == "CUDA" for args in calls)
        assert directives == (["#SBATCH --gpus=1"] if gpu else []), calls
        reports = result["condition_preflight"]
        if kind == "job":
            reports = [reports]
        assert [r["status"] for r in reports] == [expected_status] * len(tasks)


@pytest.mark.parametrize("kind", ["job", "array"])
@pytest.mark.parametrize("wrapper", [
    pytest.param("RUN", id="plain"),
    pytest.param('export PATH="/opt/mdclaw/bin:$PATH"\necho "mdclaw job"\nRUN', id="setup"),
    pytest.param("function run_md { RUN; }; run_md", id="function"),
    pytest.param("run_md() { RUN; }\nrun_md", id="posix"),
    pytest.param("function outer { inner; }; inner() { RUN; }; outer", id="forward-reference"),
    pytest.param("inner() { RUN; }; function outer { inner; }; outer", id="callee-first"),
    pytest.param("outer() { function inner { RUN; }; inner; }; outer", id="nested-definition"),
    pytest.param("function run_md { RUN; }; { run_md; }", id="brace"),
    pytest.param("run_md() { RUN; }; ( run_md )", id="subshell"),
    pytest.param('function run_md { RUN; }; result="$(run_md)"', id="substitution"),
    pytest.param("coproc { RUN; }; wait", id="coproc"),
    pytest.param("coproc WORKER { RUN; }; wait", id="named-coproc"),
    pytest.param("run_md() { RUN; }; coproc WORKER { run_md; }; wait", id="coproc-calls-function"),
])
@pytest.mark.parametrize("flags", [
    pytest.param("--platform CPU", id="cpu"),
    pytest.param("--platform CUDA", id="cuda"),
    pytest.param("""--platform CUDA --json-input '{"platform":"CPU"}'""", id="json-cpu"),
    pytest.param("""--json-input '{"platform":"CUDA"}' --platform CPU""", id="json-cuda"),
    pytest.param("--platform CUDA --device-index 0,1", id="multi"),
])
def test_executed_argv(tmp_path, sbatch, kind, wrapper, flags):
    task = _task(str(tmp_path), wrapper.replace("RUN", "CMD " + flags))
    _check_resources(kind, [task], sbatch)


@pytest.mark.parametrize("kind", ["job", "array"])
@pytest.mark.parametrize("snippet", [
    "unused() { CMD --platform CUDA; }; CMD --platform CPU",
    "CMD --platform CPU; function unused { CMD --platform CUDA; }",
    "function unused { CMD --platform CPU; }; function live { CMD --platform CUDA; }; live",
    "live() { CMD --platform CPU; }; unused() { CMD --platform CUDA; }; live",
    "unused() { CMD --platform CUDA --device-index 0,1; }; echo unused; CMD --platform CUDA",
    "function unused { CMD --platform CUDA; }; echo 'mdclaw --platform CUDA'; CMD --platform CPU",
    "function live { CMD --platform CUDA --platform CPU; }; live",
    """coproc WORKER { CMD --platform CUDA --device-index 0 --json-input '{"device_index":"0,1"}'; }; wait""",
    """function live { CMD --platform CUDA --device-index 0,1 --json-input '{"device_index":"0"}'; }; live""",
])
def test_inactive_code_and_overrides(tmp_path, sbatch, kind, snippet):
    _check_resources(kind, [_task(str(tmp_path), snippet)], sbatch)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("devices", ["0", "0,1"])
def test_array_order(tmp_path, sbatch, reverse, devices):
    tasks = [
        _task(str(tmp_path), "unused() { CMD --platform CUDA; }; CMD --platform CPU"),
        _task(str(tmp_path), "coproc WORKER { CMD --platform CUDA --device-index " + devices + "; }; wait"),
    ]
    _check_resources("array", tasks[::-1] if reverse else tasks, sbatch)


@pytest.mark.parametrize("kind", ["job", "array"])
def test_explicit_gpu_does_not_waive_device_guard(tmp_path, sbatch, kind):
    task = _task(str(tmp_path), "function run_md { CMD --platform CUDA --device-index 0,1; }; run_md")
    _check_resources(kind, [task], sbatch, gpus=1)


@pytest.mark.parametrize("kind", ["job", "array"])
@pytest.mark.parametrize("snippet", [
    'function run_md { CMD --platform "$PLATFORM"; }; run_md',
    'coproc WORKER { CMD --platform "$PLATFORM"; }; wait',
])
def test_dynamic_platform_requires_allocation(tmp_path, sbatch, kind, snippet):
    task = _task(str(tmp_path), snippet)
    before = _node.read_node(task["job_dir"], task["node_id"])
    result = _submit(kind, [task])
    assert sbatch == [] and result["code"] == "script_arguments_invalid", result
    assert not result["success"] and result["next_action"]
    assert _node.read_node(task["job_dir"], task["node_id"]) == before
    assert _executed_args(task)["platform"] == "CUDA"
    retry = _submit(kind, [task], gpus=1)
    assert retry["code"] == "script_arguments_invalid" and retry["next_action"]
    assert not sbatch and _node.read_node(task["job_dir"], task["node_id"]) == before
    task["command"] = task["command"].replace('"$PLATFORM"', "CUDA")
    _check_resources(kind, [task], sbatch, gpus=1)


@pytest.mark.parametrize("kind", ["job", "array"])
@pytest.mark.parametrize("call", [
    "live() { :; } | true\nlive",
    "live() { :; } & wait\nlive",
    "live() { :; } >/dev/null | true\nlive",
    "live() { :; } |& true\nlive",
    "trap live EXIT",
    "builtin eval live",
    "export -f live mdclaw\n/bin/bash -c live",
    "if true; then live; fi",
    "while true; do live; break; done",
    "case x in x) live ;; esac",
    "true && live",
    "false || live",
])
@pytest.mark.parametrize("flags", ["--platform CUDA", "--platform CUDA --device-index 0,1"])
def test_independent_and_deferred_function_calls(tmp_path, sbatch, kind, call, flags):
    snippet = "live() { CMD " + flags + "; }\n" + call
    task = _task(str(tmp_path), snippet)
    # Bash really reaches this command, including the literal multi-device
    # value. Static preflight must refuse an uncertain call before any grant.
    devices = "0,1" if "--device-index" in flags else None
    assert _executed_args(task) == {"platform": "CUDA", "device_index": devices}
    before = _node.read_node(task["job_dir"], task["node_id"])
    for gpus in (0, 1):
        result = _submit(kind, [task], gpus=gpus)
        assert sbatch == [] and not result["success"], result
        assert result["code"] == "script_arguments_invalid" and result["next_action"], result
        assert not list(tmp_path.glob("*.sbatch"))
        assert _node.read_node(task["job_dir"], task["node_id"]) == before
