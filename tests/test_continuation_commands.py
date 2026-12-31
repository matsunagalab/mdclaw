"""The next command must parse and retain the caller's execution settings."""

import json
import shlex

import pytest

from mdclaw._envelope import status_line
from mdclaw.rounds import driver
from mdclaw.slurm.preflight import multi_gpu_preflight
from mdclaw.slurm.script_check import check_script


@pytest.mark.parametrize("form", ["flags", "equals", "json", "json_equals", "repeated_json"])
def test_device_retry_can_be_resubmitted(tmp_path, monkeypatch, form):
    monkeypatch.delenv("MDCLAW_ALLOW_MULTI_GPU", raising=False)
    args = ["python", "-m", "mdclaw._cli", "--job-dir", str(tmp_path / "my job"),
            "--node-id", "prod_001", "run_production"]
    options = {"platform": "CUDA", "simulation_time_ns": 2.5}
    if "json" in form:
        payload = json.dumps({**options, "device_index": "0,1"})
        if form == "repeated_json":
            args += ["--json-input", '{"simulation_time_ns": 5}']
        args += ["--json-input=" + payload] if form == "json_equals" else ["--json-input", payload]
    else:
        args += ["--platform", "CUDA", "--simulation-time-ns", "2.5"]
        args += ["--device-index=0,1"] if form == "equals" else ["--device-index", "0,1"]
    original = check_script(shlex.join(args))
    assert original.error is None
    refusal = multi_gpu_preflight(original)
    assert refusal["code"] == "multi_gpu_device_index"
    fixed, = shlex.split(refusal["next_action"].split("--script ", 1)[1])
    retry = check_script(fixed)
    assert retry.error is None
    assert multi_gpu_preflight(retry) is None
    command, = retry.commands
    assert command.prefix == args[:3]
    assert command.target_job_dir == args[4] and command.target_node_id == args[6]
    assert command.tool == "run_production"
    assert "device_index" not in command.explicit
    assert {key: command.values[key] for key in options} == options
    assert original.commands[0].values["device_index"] == "0,1"


@pytest.mark.parametrize("stop", ["max_rounds", "max_aggregate_ns", "policy"])
def test_rounds_continuation_preserves_budget(tmp_path, monkeypatch, stop):
    from mdclaw import _node
    from mdclaw.rounds import scheme
    from tests.pipeline_helpers import complete_node_with_placeholders
    from tests.test_rounds import _stop_policy

    job = str(tmp_path / "my job")
    eq = _node.create_node(job, "eq")["node_id"]
    complete_node_with_placeholders(job, eq, {"state": "artifacts/state.xml"})
    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "stop_policy", _stop_policy)
    spec = dict(scheme_id="rep", policy="stop_policy" if stop == "policy" else "replicas",
                stage_args={"simulation_time_ns": 5}, start={"node_ids": [eq], "n_replicas": 1})
    assert scheme.setup_rounds(job, spec)["success"]

    def submit(tasks, **kwargs):
        for task in tasks:
            complete_node_with_placeholders(job, task["node_id"], {"state": "artifacts/state.xml"})
        return {"success": True, "slurm_job_id": "321"}

    monkeypatch.setattr(driver, "_SUBMIT_MPS", submit)
    monkeypatch.setattr(driver, "_CHECK_JOB", lambda *_args, **_kwargs: {"success": True, "state": "COMPLETED"})
    monkeypatch.setattr(driver, "_POLICY_MODE", "inprocess")
    monkeypatch.chdir(tmp_path)
    options = dict(job_dir=str(tmp_path / "my job"), scheme_id="rep", executor="mps",
                   max_wall_hours=1, max_aggregate_ns=5, mps_max_jobs=2, mps_gpus=3,
                   mps_tasks_per_gpu=4, mps_time_limit="02:00:00", mps_segments_per_task=2,
                   mps_poll_seconds=15, slurm_output_dir="round logs")
    if stop == "max_rounds":
        options["max_rounds"] = 1
        options["max_aggregate_ns"] = 6  # leave time for the advertised continuation
    result = driver.run_rounds(**options)
    assert result["success"] and result["stopped_because"] == stop
    if stop in ("policy", "max_aggregate_ns"):
        assert result["next"]["action"] == "done" and "run_command" not in result["next"]
        assert status_line(result).endswith("next=done")
        return
    command = result["next"]["run_command"]
    assert command == result["next_action"] == status_line(result).split(" next=")[1]
    args = shlex.split(command)
    assert args[:2] == ["mdclaw", "run_rounds"]
    assert dict(zip(args[2::2], args[3::2])) == {
        "--" + key.replace("_", "-"): str(value) for key, value in options.items()
    }
