"""Test the execution boundary without running an MD tool or contacting Slurm."""
import json
import random
import re
import subprocess
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.execution import MdclawCommand, render_command
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


def _record(script, tmp_path):
    # Only our generated examples enter Bash. The recorder is independent
    # of the job's stdout/stderr redirects, including MPS task logs.
    prefix = """
mdclaw() { printf '%s\\0' mdclaw "$@" >> "$TRACE"; }
nvidia-cuda-mps-control() { :; }
mkdir() { :; }
rm() { :; }
"""
    trace = tmp_path / "trace"
    subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", prefix + script],
                   env={"PATH": "/dev/null", "TRACE": str(trace), "SLURM_ARRAY_TASK_ID": "0",
                        "SLURM_JOB_ID": "1", "TMPDIR": str(tmp_path)}, check=True, timeout=8)
    return tuple(trace.read_text().split("\0")[:-1])


def test_literal_round_trip(tmp_path):
    rng = random.Random(26)
    alphabet = " \t\n$*\\'\":;|> #±☃_-()!?[]=~@"
    values = ["".join(rng.choices(alphabet, k=rng.randrange(0, 48))) for _ in range(180)]
    cmd = MdclawCommand(("mdclaw", *values))
    assert _record(render_command(cmd), tmp_path) == cmd.argv


def _submit(kind, cmd, job, node):
    if kind == "single":
        return submit_job(cmd, job_dir=job, node_id=node, output_dir=job)
    submit = submit_array_job if kind == "array" else submit_mps_job
    return submit([dict(job_dir=job, node_id=node, command=cmd)], output_dir=job)


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("case", ["ok", "multi", "target", "bad", "nul"])
def test_generated_submission_never_parses_text(allocation, kind, case, monkeypatch, tmp_path):
    job, nodes, scheduler = allocation
    node = nodes[0]
    target = nodes[1] if case == "target" else node
    data = {"platform": "CUDA", "name": "x\n$(pwd)\t' ; echo mdclaw ..."}
    if case == "multi":
        data["device_index"] = "0,1"
    cmd = MdclawCommand(("mdclaw", "--job-dir", job, "--node-id", target,
                         "run_production", "--platform", "CPU", "--json-input",
                         {"bad": "[", "nul": "\x00"}.get(case, json.dumps(data))))
    before = _node.read_node(job, node)
    monkeypatch.setattr("mdclaw.slurm.script_check.shell_commands", lambda *_: pytest.fail("reparsed argv"))
    result = _submit(kind, cmd, job, node)
    if case == "ok":
        assert result["success"], result
        script, = scheduler.scripts
        assert "#SBATCH --gpus=1" in script
        assert _record(script, tmp_path) == cmd.argv
        report = result["condition_preflight"]
        assert (report if kind == "single" else report[0])["status"] == "checked"
    else:
        assert result["code"] == ("multi_gpu_device_index" if case == "multi" else "script_arguments_invalid")
        assert result["next_action"]
        assert not scheduler.scripts and not list(Path(job).glob("*.sbatch"))
        assert _node.read_node(job, node) == before


def test_batch_checks_follower_conditions(allocation):
    job, ids, scheduler = allocation
    follower = _node.create_node(job, "prod", conditions={"simulation_time_ns": 2},
                                 _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
    members = [ids[0], follower]
    command = MdclawCommand(("mdclaw", "run_segment_batch", "--job-dir", job, "--node-ids", *members,
                              "--stage-args", '{"simulation_time_ns":1}', "--platform", "CUDA"))
    tasks = [dict(job_dir=job, node_id=ids[0], command=command, batch_node_ids=members)]
    before = [_node.read_node(job, n) for n in members]
    result = submit_mps_job(tasks, output_dir=job)
    assert not scheduler.scripts and result["code"] == "node_execution_context_invalid", result
    assert [_node.read_node(job, n) for n in members] == before
    assert "inspect_rounds" in result["next_action"] and "run_rounds" in result["next_action"]
    assert "--abandon" not in result["next_action"] and "create_node" not in result["next_action"]


def test_batch_device_repair_keeps_the_execution_grant(allocation):
    from mdclaw.slurm.preflight import task_preflight

    job, ids, scheduler = allocation
    payload = {"node_ids": ids, "platform": "CUDA", "device_index": "0,1"}
    cmd = MdclawCommand(("mdclaw", "--job-dir", job, "run_segment_batch", "--json-input", json.dumps(payload)))
    task = dict(job_dir=job, node_id=ids[0], command=cmd, batch_node_ids=ids)
    result = submit_mps_job([task], output_dir=job)
    assert not scheduler.scripts and result["code"] == "multi_gpu_device_index", result
    action = result["next_action"]
    assert "submit_mps_job" in action and "tasks[0].command" in action and "--script" not in action
    retry = task_preflight(result["corrected_command"], job, ids[0], mps_members=ids)
    assert not retry["error"] and retry["requests_gpu"] is True


def test_packed_duration_must_be_representable(tmp_path):
    from mdclaw.slurm.preflight import task_preflight
    from tests.test_production_deadline import _prod_under_completed_eq

    job = str(_prod_under_completed_eq(tmp_path, ns_per_day=288))
    nid = _node.create_node(job, "prod", parent_node_ids=["eq_001"],
                            _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
    cmd = MdclawCommand(("mdclaw", "run_segment_batch", "--job-dir", job, "--node-ids", nid,
                         "--stage-args", '{"simulation_time_ns":1e308}', "--platform", "CUDA"))
    error = task_preflight(cmd, job, nid, mps_members=[nid], time_limit="00:20:00")["error"]
    assert error["code"] == "script_arguments_invalid" and error["next_action"]


def test_packed_time_refusal_preserves_the_scheme(tmp_path, monkeypatch):
    from tests.test_production_deadline import _prod_under_completed_eq

    job = str(_prod_under_completed_eq(tmp_path, ns_per_day=1))
    members = [_node.create_node(job, "prod", parent_node_ids=["eq_001"], conditions={"simulation_time_ns": 1},
                                 _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
               for _ in range(2)]
    command = MdclawCommand(("mdclaw", "run_segment_batch", "--job-dir", job, "--node-ids", *members,
                             "--stage-args", '{"simulation_time_ns":1}', "--platform", "CUDA"))
    task = dict(job_dir=job, node_id=members[0], command=command, batch_node_ids=members)
    before = [_node.read_node(job, n) for n in members]
    monkeypatch.setattr("mdclaw.slurm._base.run_command", lambda *a, **kw: pytest.fail("unexpected submission"))
    result = submit_mps_job([task], time_limit="00:30:00", output_dir=job)
    assert result["code"] == "production_exceeds_time_limit", result
    assert all(key in result["next_action"] for key in ("inspect_rounds", "run_rounds", "--mps-time-limit"))
    assert not any(key in json.dumps(result) for key in ("--abandon", "--continue-from", "create_node"))
    assert [_node.read_node(job, n) for n in members] == before
    assert not list(Path(job).glob("*.sbatch"))


def test_time_limit_is_for_one_serial_worker(tmp_path):
    from mdclaw.slurm.preflight import task_preflight
    from tests.test_production_deadline import _prod_under_completed_eq

    job = str(_prod_under_completed_eq(tmp_path, ns_per_day=288))
    members = [_node.create_node(job, "prod", parent_node_ids=["eq_001"],
                                 _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
               for _ in range(2)]

    def inspect(ids, limit):
        cmd = MdclawCommand(("mdclaw", "run_segment_batch", "--job-dir", job, "--node-ids", *ids,
                             "--stage-args", '{"simulation_time_ns":1}', "--platform", "CUDA"))
        return task_preflight(cmd, job, ids[0], mps_members=ids, time_limit=limit)

    assert not inspect(members[:1], "00:10:00")["error"]
    # Slurm interprets two fields without a day prefix as minutes:seconds.
    assert inspect(members, "10:00")["error"]["code"] == "production_exceeds_time_limit"
    for ids in (members, members[::-1], members[:1]):
        refused = inspect(ids, "00:10:00" if len(ids) == 2 else "00:07:00")["error"]
        assert refused and refused["code"] == "production_exceeds_time_limit"
        assert refused["time_budget"]["estimated_md_seconds"] == 300 * len(ids)
        assert "stops before" not in str(refused["hints"])
        suggested = re.search(r"--mps-time-limit ([\d:]+)", refused["next_action"])[1]
        retry = inspect(ids, suggested)
        assert not retry["error"]
        assert list(retry["condition_preflight"]["member_conditions"]) == ids
        assert not inspect(ids, "00:20:00")["error"]


@pytest.mark.parametrize("value,seconds", [
    ("10:00", 600), ("01:30", 90), ("10", 600), ("1-02", 93600),
    ("1-02:30", 95400), ("1-02:30:01", 95401), ("02:30:01", 9001),
])
def test_time_request_preserves_scheduler_units(value, seconds):
    from mdclaw.slurm.config import _validate_against_policy

    def excess(maximum):
        hours, rest = divmod(maximum, 3600)
        clock = f"{hours:02}:{rest // 60:02}:{rest % 60:02}"
        return _validate_against_policy(partition=None, nodes=1, cpus_per_task=1, gpus=1,
                                        time_limit=value, memory=None, policy={"max_time_limit": clock})

    assert not excess(seconds)
    assert excess(seconds - 1)[0]["code"] == "policy_time_exceeded"


def test_rounds_retries_the_same_pack_with_the_recommended_limit(tmp_path, monkeypatch):
    from mdclaw.rounds import driver, setup_rounds
    from tests.test_production_deadline import _prod_under_completed_eq

    job = str(_prod_under_completed_eq(tmp_path, ns_per_day=288))
    scheme = dict(scheme_id="rep", stage_args={"simulation_time_ns": 1},
                  start=dict(node_ids=["eq_001"], n_replicas=2), seed=10)
    assert setup_rounds(job, scheme)["success"]
    monkeypatch.setattr("mdclaw.slurm._base.run_command", lambda *a, **kw: pytest.fail("unexpected submission"))
    result = driver.run_rounds(job, "rep", max_rounds=1, executor="mps", mps_segments_per_task=2,
                               mps_time_limit="00:07:00", slurm_output_dir=str(tmp_path / "slurm"))
    assert result["code"] == "rounds_submit_failed"
    limit = re.search(r"--mps-time-limit ([\d:]+)", result["message"])[1]
    assert limit != "00:07:00" and f"--mps-time-limit {limit}" in result["next_action"]
    assert "--mps-segments-per-task 2" in result["next_action"] and "00:07:00" not in result["next_action"]


@pytest.mark.parametrize("kind", ["array", "mps"])
def test_task_input_change_after_validation_cannot_change_the_launch(allocation, kind, monkeypatch, tmp_path):
    from mdclaw.slurm import mps, submit

    job, ids, scheduler = allocation
    words = ["mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production", "--platform", "CUDA"]
    cmd = MdclawCommand(words)
    members = ids[:1]
    task = dict(job_dir=job, node_id=ids[0], command=cmd, batch_node_ids=members)
    original = submit.preflight_tasks

    def mutate(*args, **kwargs):
        decision = original(*args, **kwargs)
        words[-1] = "CPU"
        task.update(node_id=ids[1], command="false")
        members.append(ids[1])
        return decision

    monkeypatch.setattr(mps if kind == "mps" else submit, "preflight_tasks", mutate)
    dispatch = mps.submit_mps_job if kind == "mps" else submit.submit_array_job
    result = dispatch([task], output_dir=job)
    assert result["success"], result
    assert _record(scheduler.scripts[0], tmp_path) == cmd.argv
    assert cmd.argv[-1] == "CUDA"
    assert _node.read_node(job, ids[1])["status"] == "pending"
    assert _node.read_node(job, ids[0])["status"] == "queued"


def test_cli_paths_come_from_effective_payload(tmp_path):
    from mdclaw.slurm.paths import command_path_arguments
    from mdclaw.slurm.preflight import submission_preflight

    job = str(tmp_path / "job $data")
    target = str(tmp_path / "out *")
    cmd = MdclawCommand(("mdclaw", "--job-dir", job, "--node-id", "prod_001", "run_production",
                         "--output-dir", "ignored", "--json-input", json.dumps({"output_dir": target})))
    pre = submission_preflight(cmd)
    assert not pre["error"], pre
    assert set(command_path_arguments(pre["execution"])) == {
        ("--job-dir", Path(job)), ("--output-dir", Path(target))}


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("settings", [
    {"gres": "license:1"}, {"gres": "gpu:0", "gpus": 1},
    {"extra_sbatch": "--dependency=afterany:13"}, {"extra_sbatch": "--gres=none"},
    {"extra_sbatch": "--nodes=2"}, {"extra_sbatch": "-t00:02:00"},
])
def test_directives_cannot_override_the_execution(allocation, kind, settings):
    job, ids, scheduler = allocation
    cmd = MdclawCommand(("mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production", "--platform", "CUDA"))
    task = dict(job_dir=job, node_id=ids[0], command=cmd)
    if kind == "single":
        result = submit_job(cmd, job_dir=job, node_id=ids[0], output_dir=job, **settings)
    else:
        result = (submit_array_job if kind == "array" else submit_mps_job)([task], output_dir=job, **settings)
    assert not scheduler.scripts and result["code"] == "invalid_parameter_value"
    assert result["next_action"] and _node.read_node(job, ids[0])["status"] == "pending"


@pytest.mark.parametrize("metadata", [None, {"role": "policy", "scheme_id": "rep"}, "bad"])
def test_invalid_batch_member_cannot_obtain_a_grant(allocation, metadata):
    job, ids, scheduler = allocation
    follower = _node.create_node(job, "prod", _metadata={"scheme": metadata})["node_id"]
    members = [ids[0], follower]
    command = MdclawCommand(("mdclaw", "run_segment_batch", "--job-dir", job, "--node-ids", *members,
                              "--platform", "CUDA"))
    task = dict(command=command, job_dir=job, node_id=ids[0], batch_node_ids=members)
    result = submit_mps_job([task], output_dir=job)
    assert not scheduler.scripts and result["code"] == "rounds_batch_invalid"
    assert all(_node.read_node(job, n)["status"] == "pending" for n in members)


def test_stage_json_boolean_and_global_log_file(tmp_path):
    from mdclaw.slurm.paths import command_path_arguments
    from mdclaw.slurm.preflight import submission_preflight
    from mdclaw.slurm.script_check import check_script

    args = ("mdclaw", "--log-file", str(tmp_path / "log"), "--job-dir", "j", "--node-id", "prod_001",
            "run_production", "--json-input", '{"hmr":"false","platform":"CUDA"}')
    cmd = MdclawCommand(args)
    assert check_script(cmd).commands[0].values["hmr"] is False
    assert ("--log-file", tmp_path / "log") in command_path_arguments(submission_preflight(cmd)["execution"])


@pytest.mark.parametrize("count,gres,nodes,total", [
    (1, "gpu", 2, 2),
    (1, "gpu:2", 2, 4), (1, "gpu:3090:2", 2, 4), (3, None, 2, 3), (0, "gpu:a100:1,license:1", 1, 1),
])
def test_policy_gpu_total_matches_directive(count, gres, nodes, total):
    from mdclaw.slurm.submit import allocation_gpus

    assert allocation_gpus(count, gres, "--constraint=a100", nodes) == (total, None)


def test_json_path_nul_fails_before_writing(allocation):
    job, ids, scheduler = allocation
    cmd = MdclawCommand(("mdclaw", "--job-dir", job, "--node-id", ids[0], "run_production",
                         "--json-input", json.dumps({"plumed_file": "p\x00p", "platform": "CUDA"})))
    result = _submit("single", cmd, job, ids[0])
    assert not scheduler.scripts and result["code"] == "script_arguments_invalid"
    assert result["next_action"]
