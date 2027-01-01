"""MPS checks each execution independently of lines mentioning the executable."""

from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.slurm.mps import submit_mps_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import _batch, allocation as allocation


_PATH = 'export PATH="/opt/mdclaw/bin:$PATH"'
_LOG = 'echo "run mdclaw-job on $HOSTNAME"'
_REQUIRES_CUDA = "mps_task_requires_cuda_platform"


def _command(job, node):
    return f"mdclaw --job-dir {job} --node-id {node} run_production --platform CUDA"


def _submit(allocation, command, *, refusal=None, members=None):
    job, ids, slurm = allocation
    task = dict(job_dir=job, node_id=ids[0], command=command)
    if members:
        task["batch_node_ids"] = members
    before = [_node.read_node(job, nid) for nid in ids]
    result = submit_mps_job(tasks=[task], output_dir=job)
    if refusal:
        assert not result["success"] and not slurm.scripts, result
        assert result["code"] == refusal, result
        if refusal == "script_arguments_invalid":
            assert result["next_action"] and not list(Path(job).glob("*.sbatch"))
        assert [_node.read_node(job, nid) for nid in ids] == before
    else:
        assert result["success"], result
        assert len(slurm.scripts) == 1 and "#SBATCH --gpus=1" in slurm.scripts[0]
        leader = _node.read_node(job, ids[0])
        assert leader["status"] == "queued"
        assert leader["metadata"]["slurm_registration"]["members"] == (members or ids[:1])
    return result


@pytest.mark.parametrize("template", [
    _PATH + "\nCMD",
    'export PATH="/opt/dynamics/bin:$PATH"\nCMD',
    _PATH + "; CMD",
    'source "$HOME/mdclaw-env/bin/activate"\nCMD',
    _LOG + "\nCMD",
    "CMD\n" + _LOG,
    "command -v mdclaw\nCMD",
    "env echo mdclaw run_production --platform CPU\nCMD",
    "env TAG=/opt/mdclaw CMD",
    "printf '%s\\n' 'mdclaw run_production --platform CPU'\nCMD",
    _PATH + "\nenv OMP_NUM_THREADS=1 CMD 2>&1 | tee mdclaw.log\n" + _LOG,
    _PATH + "\nsrun -n1 python3 -m mdclaw._cli ARGS >mdclaw.log",
], ids=["path", "control", "semicolon", "activate", "log-first", "log-last", "lookup",
        "env-echo", "env-value", "quoted-log", "pipeline", "module"])
def test_mps_ignores_non_executable_mentions(allocation, template):
    job, ids, _ = allocation
    cmd = _command(job, ids[0])
    result = _submit(allocation, template.replace("CMD", cmd).replace("ARGS", cmd.split(" ", 1)[1]))
    assert result["condition_preflight"][0]["status"] == "checked"


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("variant,refusal", [
    ("json-cuda", None),
    ("json-cpu", _REQUIRES_CUDA),
    ("unknown", _REQUIRES_CUDA),
    ("wrong-node", _REQUIRES_CUDA),
    ("multi-device", "multi_gpu_device_index"),
])
def test_mps_checks_each_command_on_one_line(allocation, before, variant, refusal):
    job, ids, _ = allocation
    good = _command(job, ids[0])
    other = {
        "json-cuda": good + """ --platform CPU --json-input '{"platform":"CUDA"}'""",
        "json-cpu": good + """ --json-input '{"platform":"CPU"}'""",
        "unknown": good + ' --json-input "$PAYLOAD"',
        "wrong-node": _command(job, ids[1]),
        "multi-device": good + " --device-index 0,1",
    }[variant]
    first, second = (other, good) if before else (good, other)
    _submit(allocation, f'if test -n "$FLAG"; then {first}; else {second}; fi',
            refusal="script_arguments_invalid")
    # Check the same CLI in isolation, without relying on which branch runs.
    if variant in ("unknown", "wrong-node"):
        refusal = "script_arguments_invalid"
    result = _submit(allocation, other, refusal=refusal)
    if refusal is None:
        assert result["condition_preflight"][0]["status"] == "checked"


@pytest.mark.parametrize("template,refusal", [
    ("BATCH", None),
    (_PATH + "\nBATCH\n" + _LOG, None),
    ("BATCH >out", "rounds_batch_invalid"),
    ("env echo BATCH", "rounds_batch_invalid"),
    ("( BATCH )", "rounds_batch_invalid"),
    ("BATCH; BATCH", "rounds_batch_invalid"),
    ("BATCH\nEXTRA >out", "rounds_batch_invalid"),
    (_PATH + "\nSWAPPED", "rounds_batch_invalid"),
])
def test_only_literal_batch_identifies_members(allocation, template, refusal):
    job, ids, _ = allocation
    members = ids[:2]
    command = (template.replace("BATCH", _batch(job, members))
               .replace("SWAPPED", _batch(job, members[::-1]))
               .replace("EXTRA", _command(job, members[0])))
    _submit(allocation, command, members=members, refusal=refusal)


@pytest.mark.parametrize("template", [
    _PATH + "\n" + _LOG,
    "echo CMD",
    "env echo CMD",
    "command -v mdclaw",
    _PATH + "\nCMD --platform CPU",
])
def test_mps_requires_runnable_cuda(allocation, template):
    job, ids, _ = allocation
    _submit(allocation, template.replace("CMD", _command(job, ids[0])), refusal=_REQUIRES_CUDA)


@pytest.mark.parametrize("reverse", [False, True])
def test_mps_tests_every_slot_before_reserving(allocation, reverse):
    job, ids, slurm = allocation
    tasks = [dict(job_dir=job, node_id=nid, command=_PATH + "\n" + _command(job, nid)) for nid in ids[:2]]
    tasks[1]["command"] += """ --json-input '{"platform":"CPU"}'"""
    if reverse:
        tasks.reverse()
    before = [_node.read_node(job, nid) for nid in ids]
    result = submit_mps_job(tasks=tasks, output_dir=job)
    assert not slurm.scripts and result["code"] == _REQUIRES_CUDA, result
    assert f"tasks[{0 if reverse else 1}]" in result["message"]
    assert [_node.read_node(job, nid) for nid in ids] == before
