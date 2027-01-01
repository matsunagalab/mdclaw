"""Slurm requests and execution rights survive shell expansion and interruption."""

import json
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw._tool_meta import node_tool
from mdclaw.rounds.batch import run_segment_batch
from mdclaw.rounds.scheme import _TOOL_OVERRIDES
from mdclaw.slurm import mps
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests import test_submission_contract as submission
from tests.test_execution_reservations import _local  # noqa: F401

allocation = submission.allocation


def _task(job, node, args="--platform CUDA"):
    command = f"mdclaw --job-dir {job} --node-id {node} run_production {args}"
    return dict(command=command, job_dir=job, node_id=node)


def _packed_tasks(job, ids):
    return [dict(command=submission._batch(job, ids[:2]), job_dir=job, node_id=ids[0], batch_node_ids=ids[:2]),
            _task(job, ids[2])]


def _submit(kind, job, node, args, **options):
    task = _task(job, node, args)
    if kind == "job":
        return submit_job(script=task["command"], job_dir=job, node_id=node, output_dir=job, **options)
    submit = submit_array_job if kind == "array" else mps.submit_mps_job
    return submit(tasks=[task], output_dir=job, **options)


@pytest.mark.parametrize("kind", ["job", "array", "mps"])
@pytest.mark.parametrize("arguments,gpu", [
    ('--platform CUDA --simulation-time-ns "$NS"', True),
    ('--random-seed="$SEED" --platform=CUDA', True),
    ("--platform CUDA 2>err.log", True),
    ("--platform CUDA 2>>err.log", True),
    ("--platform CUDA --simulation-time-ns 1 >out.log 2>&1", True),
    ('--platform CUDA --random-seed "$SEED" --platform=CPU', False),
    ("""--platform CUDA --random-seed "$SEED" --json-input '{"platform":"CPU"}'""", False),
    ("""--platform CPU --random-seed "$SEED" --json-input '{"platform":"CUDA"}'""", True),
])
def test_shell_resource_selection(allocation, kind, arguments, gpu):
    job, ids, slurm = allocation
    if "$" in arguments:
        submission._assert_invalid_script(allocation, _submit, kind, job, ids[0], arguments)
        # Keep the same resource and JSON precedence checks with literal numbers.
        arguments = arguments.replace("$SEED", "42").replace("$NS", "1")
    result = _submit(kind, job, ids[0], arguments)
    if kind == "mps" and not gpu:
        assert not slurm.scripts and result["code"] == "mps_task_requires_cuda_platform"
    else:
        assert result["success"], result
        assert len(slurm.scripts) == 1
        assert ("#SBATCH --gpus=1" in slurm.scripts[0]) == gpu
        report = result["condition_preflight"]
        assert (report if kind == "job" else report[0])["status"] == "checked"


@pytest.mark.parametrize("kind", ["job", "array"])
@pytest.mark.parametrize("arguments", ['--platform "$PLATFORM"', '--platform CUDA --json-input "$PAYLOAD"'])
def test_dynamic_platform_requires_resource_decision(allocation, kind, arguments):
    job, ids, slurm = allocation
    submission._assert_invalid_script(allocation, _submit, kind, job, ids[0], arguments)
    assert _node.read_node(job, ids[0])["status"] == "pending"
    submission._assert_invalid_script(allocation, _submit, kind, job, ids[0], arguments, gpus=1)
    arguments = arguments.replace('"$PLATFORM"', "CUDA")
    if "$PAYLOAD" in arguments:
        arguments = """--platform CUDA --json-input '{"platform":"CUDA"}'"""
    assert _submit(kind, job, ids[0], arguments, gpus=1)["success"]
    assert "#SBATCH --gpus=1" in slurm.scripts[0]


def test_device_index_guard_does_not_require_numeric_expansion(allocation):
    job, ids, slurm = allocation
    args = '--platform CUDA --simulation-time-ns "$NS" --device-index 0,1'
    submission._assert_invalid_script(allocation, _submit, "job", job, ids[0], args)
    result = _submit("job", job, ids[0], args.replace("$NS", "1"))
    assert not slurm.scripts and result["code"] == "multi_gpu_device_index"


@pytest.mark.parametrize("interrupt", ["before", "after", "second", "none"])
def test_committed_mps_workers_survive_tracker_interruption(allocation, monkeypatch, interrupt):
    job, ids, _ = allocation
    tasks = _packed_tasks(job, ids)
    append = mps._append_job_record

    def publish(record):
        if interrupt == "before" or (interrupt == "second" and record["mps_slot"] == 1):
            raise KeyboardInterrupt
        warnings = append(record)
        if interrupt == "after":
            raise KeyboardInterrupt
        return warnings

    monkeypatch.setattr(mps, "_append_job_record", publish)
    if interrupt == "none":
        assert mps.submit_mps_job(tasks=tasks, output_dir=job)["success"]
    else:
        with pytest.raises(KeyboardInterrupt):
            mps.submit_mps_job(tasks=tasks, output_dir=job)
    calls = []

    @node_tool(node_type="prod")
    def stage(job_dir, node_id, **kwargs):
        _node.begin_node(job_dir, node_id)
        calls.append(node_id)
        _node.complete_node(job_dir, node_id, artifacts={})
        return {"success": True}

    monkeypatch.setitem(_TOOL_OVERRIDES, "run_production", stage)
    monkeypatch.setenv("SLURM_JOB_ID", "141980")
    monkeypatch.setenv("MDCLAW_MPS_SLOT", "0")
    assert run_segment_batch(job, ids[:2], platform="CUDA")["success"]
    monkeypatch.setenv("MDCLAW_MPS_SLOT", "1")
    stage(job, ids[2])
    assert calls == ids


def test_partial_registration_interrupt_revokes_all_slots(allocation, monkeypatch):
    job, ids, _ = allocation
    tasks = _packed_tasks(job, ids)
    stamp = mps._stamp_slurm_on_node

    def interrupt(*args, **kwargs):
        if kwargs["mps_slot"] == 1:
            raise KeyboardInterrupt
        return stamp(*args, **kwargs)

    monkeypatch.setattr(mps, "_stamp_slurm_on_node", interrupt)
    with pytest.raises(KeyboardInterrupt):
        mps.submit_mps_job(tasks=tasks, output_dir=job)
    for nid in ids:
        data = _node.read_node(job, nid)
        assert data["status"] == "pending" and "slurm_job_id" not in data["metadata"]
        assert "141980" in data["metadata"]["cleared_slurm_job_ids"]


@pytest.mark.parametrize("slot", ["0", "1", "untagged", "unregistered", "damaged", "foreign"])
def test_direct_mps_task_has_exact_slot_authority(allocation, monkeypatch, slot):
    job, ids, _ = allocation
    result = mps.submit_mps_job(tasks=[_task(job, nid) for nid in ids[:2]], output_dir=job)
    assert result["success"]
    monkeypatch.setenv("SLURM_JOB_ID", result["slurm_job_id"])
    if slot != "untagged":
        monkeypatch.setenv("MDCLAW_MPS_SLOT", "1" if slot == "1" else "0")
    target = ids[2] if slot == "foreign" else ids[0]
    if slot in ("unregistered", "damaged"):
        path = Path(job, "nodes", target, "node.json")
        data = json.loads(path.read_text())
        if slot == "damaged":
            data["metadata"]["slurm_registration"]["members"] = ids[:2]
        else:
            data["metadata"].pop("slurm_registration")
        path.write_text(json.dumps(data))
    before = _node.read_node(job, target)
    if slot in ("0", "untagged"):
        _node.begin_node(job, target)
        _node.complete_node(job, target, artifacts={})
        assert _node.read_node(job, target)["status"] == "completed"
    else:
        with pytest.raises(_node.NodeAlreadyRunningError):
            _node.begin_node(job, target)
        assert _node.read_node(job, target) == before


@pytest.mark.parametrize("prefix,arguments", [
    ("2>&1 ", "--platform CUDA"),
    ("2>err ", "--platform CUDA"),
    ("", "--platform 2>err CUDA"),
    ("", "--platform CUDA --device-index 0 >&2"),
    ("", '--platform CUDA --device-index "0">err'),
])
def test_descriptor_position_does_not_change_resources(allocation, prefix, arguments):
    job, ids, slurm = allocation
    task = _task(job, ids[0], arguments)
    result = submit_job(script=prefix + task["command"], job_dir=job, node_id=ids[0], output_dir=job)
    assert result["success"] and "#SBATCH --gpus=1" in slurm.scripts[0]


@pytest.mark.parametrize("launcher", ["mdclaw", '"mdclaw"', "srun python -m mdclaw._cli", "if true; then mdclaw"])
@pytest.mark.parametrize("suffix,gpu", [
    ("--random-seed $(printf 42) --platform CUDA", True),
    ("""--platform CUDA --random-seed $(printf 42) --json-input '{"platform":"CPU"}'""", False),
    ("""--platform CPU --random-seed $(printf 42) --json-input '{"platform":"CUDA"}'""", True),
    ("--platform CUDA 2>err", True),
])
def test_shell_projection_keeps_full_command_and_json_precedence(allocation, launcher, suffix, gpu):
    job, ids, slurm = allocation
    command = _task(job, ids[0], suffix)["command"].replace("mdclaw ", launcher + " ", 1)
    if launcher.startswith("if "):
        command += "; fi"
    if launcher.startswith("if ") or "$(" in suffix:
        submission._assert_invalid_script(allocation, submit_job, script=command, job_dir=job,
                                          node_id=ids[0], output_dir=job)
        command = command.removeprefix("if true; then ").removesuffix("; fi").replace("$(printf 42)", "42")
    result = submit_job(script=command, job_dir=job, node_id=ids[0], output_dir=job)
    assert result["success"], result
    assert ("#SBATCH --gpus=1" in slurm.scripts[0]) == gpu
    assert result["condition_preflight"]["status"] == "checked"


@pytest.mark.parametrize("mask", ["3", ""])
def test_mps_cleanenv_forwards_worker_runtime_values(tmp_path, mask):
    import subprocess

    from mdclaw.slurm.sbatch import _generate_mps_sbatch_script

    script = _generate_mps_sbatch_script(
        [dict(command="mdclaw --help", node_id="prod_001", job_dir=str(tmp_path))],
        "test", None, 1, 2, None, "01:00:00", None, None, str(tmp_path), None,
        None, None, None, "out", "err", 50,
        container=dict(image="example.sif", extra_flags="--cleanenv --nv"))
    wrapper, = (line for line in script.splitlines() if "singularity exec " in line)
    # Use the actual shell expansion with a stub that only records argv.
    command = 'singularity() { printf "%s\\n" "$@"; }\n' + wrapper
    env = {"CUDA_MPS_PIPE_DIRECTORY": "/tmp/pipe", "CUDA_MPS_ACTIVE_THREAD_PERCENTAGE": "50",
           "MDCLAW_MPS_SLOT": "0"}
    if mask:
        env["CUDA_VISIBLE_DEVICES"] = mask
    args = subprocess.check_output(["bash", "-eu", "-c", command], env=env, text=True).splitlines()
    assert set(f"{k}={v}" for k, v in env.items()) <= set(args)
    assert "CUDA_VISIBLE_DEVICES=" not in args
