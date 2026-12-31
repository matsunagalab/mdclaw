"""Resource projection sees executable argv, including nested shell commands."""

import pytest

from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.script_check import check_script
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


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
    task = dict(command=command, job_dir=job, node_id=ids[0])
    if kind == "job":
        result = submit_job(command, job_dir=job, node_id=ids[0], output_dir=job)
    else:
        submit = submit_array_job if kind == "array" else submit_mps_job
        result = submit(tasks=[task], output_dir=job)
    if "device-index" in command:
        assert not slurm.scripts and result["code"] == "multi_gpu_device_index"
    elif "CPU" in command and kind == "mps":
        assert not slurm.scripts and result["code"] == "mps_task_requires_cuda_platform"
    else:
        assert result["success"], result
        assert len(slurm.scripts) == 1 and ("#SBATCH --gpus=1" in slurm.scripts[0]) == ("CPU" not in command)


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
    assert check_script(line).platforms == platforms


@pytest.mark.parametrize("template", [
    "OUT=$(CMD --platform $(printf CUDA))",
    "OUT=$(CMD --platform CUDA --json-input \"$PAYLOAD\")",
    "CMD --platform CUDA >$(printf out",
])
def test_unresolved_nested_resource_requires_explicit_allocation(allocation, template):
    job, ids, slurm = allocation
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production"
    command = template.replace("CMD", cmd)
    result = submit_job(command, job_dir=job, node_id=ids[0], output_dir=job)
    assert not slurm.scripts and result["code"] == "script_arguments_invalid"


@pytest.mark.parametrize("template", [
    "OUT=$(mdclaw>out run_production --platform CUDA)",
    "mdclaw>$(printf out) run_production --platform CUDA",
    "mdclaw run_production --platform CU" + chr(92) + "\nDA",
    "mdclaw run_production 2>&1>out --platform CUDA",
])
def test_shell_token_boundaries(template):
    assert check_script(template).platforms == {"cuda"}
