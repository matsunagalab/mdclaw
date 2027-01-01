"""Resource projection sees executable argv, including nested shell commands."""

import pytest

from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.preflight import submission_preflight
from mdclaw.slurm.script_check import check_script
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import _assert_invalid_script, allocation as allocation


@pytest.mark.parametrize("kind", ["job", "array", "mps"])
@pytest.mark.parametrize("template", [
    "OUT=$(CMD --platform CUDA)",
    'OUT="$(CMD --platform CUDA | tee log)"',
    "{ CMD --platform CUDA; }",
    "CMD >$(printf out) --platform CUDA",
    "CMD 2> >(tee err >&2) --platform CUDA",
    'CMD >"$(printf "%s" out)" --platform CUDA',
    "OUT=$(CMD --platform CUDA --random-seed $(printf 1))",
    "OUT=$(CMD --platform CUDA --device-index 0,1)",
    """OUT=$(CMD --platform CUDA --json-input '{"platform":"CPU"}')""",
])
def test_submit_nested_command(allocation, kind, template):
    job, ids, slurm = allocation
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production"
    command = template.replace("CMD", cmd)

    def submit(script):
        if kind == "job":
            return submit_job(script, job_dir=job, node_id=ids[0], output_dir=job)
        task = dict(command=script, job_dir=job, node_id=ids[0])
        dispatch = submit_array_job if kind == "array" else submit_mps_job
        return dispatch(tasks=[task], output_dir=job)

    if "--random-seed" in template:
        _assert_invalid_script(allocation, submit, command)
        command = command.replace("$(printf 1)", "1")
    result = submit(command)
    if "device-index" in command:
        assert not slurm.scripts and result["code"] == "multi_gpu_device_index"
    elif "CPU" in command and kind == "mps":
        assert not slurm.scripts and result["code"] == "mps_task_requires_cuda_platform"
    else:
        assert result["success"], result
        assert len(slurm.scripts) == 1 and ("#SBATCH --gpus=1" in slurm.scripts[0]) == ("CPU" not in command)
        report = result["condition_preflight"]
        assert (report if kind == "job" else report[0])["status"] == "checked"


@pytest.mark.parametrize("line,platforms", [
    ("echo '$(mdclaw run_production --platform CUDA)'", set()),
    ('echo "\\$(mdclaw run_production --platform CUDA)"', set()),
    ("mdclaw run_production --random-seed $(printf ' --platform CPU') --platform CUDA", {"cuda"}),
    ("mdclaw run_production --platform CPU >$(mdclaw run_production --platform CUDA)", {"cuda", "cpu"}),
    ('OUT="$(printf "%s" "$(mdclaw run_production --platform CUDA)")"', {"cuda"}),
    ("out=`mdclaw run_production --platform CUDA`", {"cuda"}),
    ("mdclaw run_production --random-seed $((2+3)) --platform CUDA", {"cuda"}),
    ("mdclaw run_production --platform CUDA 2>&1", {"cuda"}),
])
def test_shell_projection(line, platforms):
    if "--random-seed" in line:
        assert check_script(line).unresolved_shell
        error = submission_preflight(line, gpu_allocated=True)["error"]
        assert error["code"] == "script_arguments_invalid" and error["next_action"]
        line = line.replace("$(printf ' --platform CPU')", "1").replace("$((2+3))", "5")
    assert check_script(line).platforms == platforms


@pytest.mark.parametrize("template", [
    "OUT=$(CMD --platform $(printf CUDA))",
    "OUT=$(CMD --platform CUDA --json-input \"$PAYLOAD\")",
    "CMD --platform CUDA >$(printf out",
])
def test_unresolved_nested_resource_requires_explicit_allocation(allocation, template):
    job, ids, _ = allocation
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production"
    command = template.replace("CMD", cmd)
    for gpus in (0, 1):
        _assert_invalid_script(allocation, submit_job, command, job_dir=job, node_id=ids[0],
                               output_dir=job, gpus=gpus)


@pytest.mark.parametrize("template", [
    "OUT=$(mdclaw>out run_production --platform CUDA)",
    "mdclaw>$(printf out) run_production --platform CUDA",
    "mdclaw run_production --platform CU" + chr(92) + "\nDA",
    "mdclaw run_production 2>&1>out --platform CUDA",
])
def test_shell_token_boundaries(template):
    assert check_script(template).platforms == {"cuda"}
