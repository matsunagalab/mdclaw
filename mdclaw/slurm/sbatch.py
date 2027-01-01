"""SLURM Server - Generic SLURM job submission and management.

Provides tools for submitting, monitoring, and managing SLURM batch jobs.
These tools are MD-agnostic: they handle job scripts, submission, and log
retrieval for any workload (MD, structure prediction, analysis, etc.).

The job script content is written by Claude/user following skill instructions;
these tools only handle the SLURM layer.
"""

from __future__ import annotations

import os
import shlex
import tempfile
from pathlib import Path
from typing import Optional

from mdclaw._common import (
    get_module_loads,
)

from mdclaw.slurm.config import _build_singularity_command, _container_runtime_preamble
from mdclaw.slurm.execution import Execution, render_command


# A job whose afterok parent failed can never run, and a scheduler without
# kill_invalid_depend holds it as DependencyNeverSatisfied for ever, with
# everything queued behind it: the node stays "queued" and anything waiting on
# the chain waits for ever (MDDataBench campaign v2: 178 such jobs held 77
# attempts unscored, 2026-09-11). Asked per job, the scheduler cancels it
# instead, and node sync then records the node failed with the Slurm state.
_KILL_ON_INVALID_DEPENDENCY = ("#SBATCH --kill-on-invalid-dep=yes",)


def write_submission_script(directory: Path, content: str, intent: Optional[str]) -> Path:
    """Publish one closed, exclusive script per attempt, even without a DAG.

    The job name is a scheduler label. Another submitter can render the same
    label before either node reservation succeeds.
    """
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=f"mdclaw-{intent or 'job'}-",
                                     suffix=".sbatch", delete=False) as script:
        script.write(content)
        os.fchmod(script.fileno(), 0o500)
    return Path(script.name)


def _environment_setup(environment: Optional[str]) -> list[str]:
    """Only an explicit environment is a shell fragment. Module names are data."""
    if environment:
        return ["# Environment setup", environment.strip(), ""]
    modules = get_module_loads()
    if not modules:
        return []
    module_init = os.getenv("MDCLAW_MODULE_INIT", "/etc/profile.d/modules.sh")
    return ["# Environment setup", f"source {shlex.quote(module_init)}",
            *(f"module load {shlex.quote(m)}" for m in modules), ""]


def _sbatch_header(
    *, job_name, partition, cpus_per_task, gpus, gres, time_limit, memory, dependency,
    stdout_log, stderr_log, account, qos, comment, extra_sbatch, environment,
    nodes=1, ntasks=1, nodelist=None, array_spec=None,
) -> list[str]:
    """Print one directive per option and close the header before any shell input."""
    lines = ["#!/bin/bash"]

    def add(name, value):
        lines.append(f"#SBATCH --{name}={shlex.quote(str(value))}")

    add("job-name", job_name)
    if partition:
        add("partition", partition)
    add("nodes", nodes)
    add("ntasks", ntasks)
    add("cpus-per-task", cpus_per_task)
    if gres:
        add("gres", gres)
    elif gpus > 0:
        # Job total. Some sites reject per-node spellings because Slurm
        # chooses the placement.
        add("gpus", gpus)
    add("time", time_limit)
    if memory:
        add("mem", memory)
    if nodelist:
        add("nodelist", nodelist)
    if dependency:
        add("dependency", dependency)
        lines.extend(_KILL_ON_INVALID_DEPENDENCY)
    if array_spec:
        add("array", array_spec)
    add("output", stdout_log)
    add("error", stderr_log)
    if account:
        add("account", account)
    if qos:
        add("qos", qos)
    for line in (extra_sbatch or "").splitlines():
        line = line.strip()
        if line:
            lines.append(line if line.startswith("#SBATCH") else f"#SBATCH {line}")
    if comment:
        add("comment", comment)

    # Slurm reads directives up to the first executable line. Neither a
    # blank line nor a comment stops it from parsing the user's script.
    lines.extend([":", ""])
    lines.extend(_environment_setup(environment))
    return lines


def _generate_sbatch_script(
    command: str | Execution,
    job_name: str,
    partition: Optional[str],
    nodes: int,
    ntasks: int,
    cpus_per_task: int,
    gpus: int,
    gres: Optional[str],
    time_limit: str,
    memory: Optional[str],
    nodelist: Optional[str],
    dependency: Optional[str],
    output_dir: str,
    account: Optional[str],
    qos: Optional[str],
    extra_sbatch: Optional[str],
    environment: Optional[str],
    stdout_log: str,
    stderr_log: str,
    container: Optional[dict] = None,
    comment: Optional[str] = None,
) -> str:
    """Generate a complete sbatch script string.

    Args:
        container: If provided and ``environment`` is None, the job command is
            wrapped with ``singularity exec``.  When ``environment`` is
            explicitly set, module-load based setup takes precedence over
            container execution.
        comment: The job's ``--comment`` (submit_job writes the submission's
            marker there, so the queue can be searched for a job whose
            sbatch answer was lost).
    """
    lines = _sbatch_header(
        job_name=job_name, partition=partition, cpus_per_task=cpus_per_task, gpus=gpus,
        gres=gres, time_limit=time_limit, memory=memory, dependency=dependency,
        stdout_log=stdout_log, stderr_log=stderr_log, account=account, qos=qos,
        comment=comment, extra_sbatch=extra_sbatch, environment=environment,
        nodes=nodes, ntasks=ntasks, nodelist=nodelist,
    )

    # Command — wrap with singularity if container is configured and no
    # explicit environment was provided (environment takes precedence)
    if container and not environment:
        lines.extend(_container_runtime_preamble(container))
        actual_command = _build_singularity_command(command, container, output_dir)
    else:
        actual_command = render_command(command)
    lines.append("# Job command")
    lines.append(actual_command)
    lines.append("")

    return "\n".join(lines)


def _generate_array_sbatch_script(
    tasks: list[dict],
    job_name: str,
    partition: Optional[str],
    cpus_per_task: int,
    gpus: int,
    gres: Optional[str],
    time_limit: str,
    memory: Optional[str],
    max_concurrent: Optional[int],
    dependency: Optional[str],
    output_dir: str,
    account: Optional[str],
    qos: Optional[str],
    extra_sbatch: Optional[str],
    environment: Optional[str],
    stdout_log: str,
    stderr_log: str,
    container: Optional[dict] = None,
    comment: Optional[str] = None,
) -> str:
    """Generate a sbatch script that dispatches one DAG node per array task.

    The dispatcher is a bash ``case`` statement keyed on
    ``$SLURM_ARRAY_TASK_ID``. Each case arm wraps the task's user-supplied
    command with a ``singularity exec`` call when a container is configured,
    using *only* the paths this specific task needs (its own ``job_dir``)
    plus user-configured binds. Tasks do not share bind sets — keeping each
    arm's bind list tight makes it obvious which job_dir each task touches
    and avoids accidental cross-job writes through the container.
    """
    n_tasks = len(tasks)
    last_idx = n_tasks - 1
    array_spec = f"0-{last_idx}"
    if max_concurrent is not None and max_concurrent > 0:
        array_spec = f"{array_spec}%{max_concurrent}"

    lines = _sbatch_header(
        job_name=job_name, partition=partition, cpus_per_task=cpus_per_task, gpus=gpus,
        gres=gres, time_limit=time_limit, memory=memory, dependency=dependency,
        stdout_log=stdout_log, stderr_log=stderr_log, account=account, qos=qos,
        comment=comment, extra_sbatch=extra_sbatch, environment=environment,
        array_spec=array_spec,
    )

    if container and not environment:
        lines.extend(_container_runtime_preamble(container))
    lines.append("# Array dispatch by SLURM_ARRAY_TASK_ID")
    lines.append('case "$SLURM_ARRAY_TASK_ID" in')
    for idx, task in enumerate(tasks):
        if container and not environment:
            cmd = _build_singularity_command(
                task["command"], container, output_dir=task["job_dir"] or output_dir,
            )
        else:
            cmd = render_command(task["command"])
        banner = (
            "printf '%s %s %s\\n' "
            '"[array_task=${SLURM_ARRAY_TASK_ID}]" '
            f"{shlex.quote('job_dir=' + str(task['job_dir']))} "
            f"{shlex.quote('node_id=' + str(task['node_id']))}"
        )
        lines.append(f"  {idx})")
        if task["job_dir"]:
            lines.append(f"    {banner}")
        lines.append(f"    {cmd}")
        lines.append("    ;;")
    lines.append("  *)")
    lines.append('    echo "Unknown SLURM_ARRAY_TASK_ID: $SLURM_ARRAY_TASK_ID" >&2')
    lines.append("    exit 1")
    lines.append("    ;;")
    lines.append("esac")
    lines.append("")

    return "\n".join(lines)


def _mps_task_log_paths(output_dir: str, job_name: str, slot: int) -> tuple[str, str]:
    """Per-slot log paths of an MPS-packed job, with ``%j`` for the job id.

    Written by the sbatch script through ``${SLURM_JOB_ID}`` and resolved by
    the submitter once the id is known, exactly like the job-level ``%j``
    logs. The ``.task<slot>`` infix keeps them apart from the wrapper's own
    ``<job_name>_<id>.out`` so a ``*_<id>.err`` search still finds the wrapper.
    """
    stem = str(Path(output_dir) / f"{job_name}_%j.task{slot}")
    return f"{stem}.out", f"{stem}.err"


def _mps_log_word(template: str) -> str:
    """Only the job id expands on the worker, even for paths containing $."""
    return '"${SLURM_JOB_ID:-$$}"'.join(shlex.quote(part) for part in template.split("%j"))


def _generate_mps_sbatch_script(
    tasks: list[dict],
    job_name: str,
    partition: Optional[str],
    cpus_per_task: int,
    gpus: int,
    gres: Optional[str],
    time_limit: str,
    memory: Optional[str],
    dependency: Optional[str],
    output_dir: str,
    account: Optional[str],
    qos: Optional[str],
    extra_sbatch: Optional[str],
    environment: Optional[str],
    stdout_log: str,
    stderr_log: str,
    active_thread_percentage: int,
    container: Optional[dict] = None,
    comment: Optional[str] = None,
) -> str:
    """Generate one sbatch script that runs every task concurrently under MPS.

    The job holds ``gpus`` whole GPUs. It starts a per-job NVIDIA MPS control
    daemon (private pipe directory under ``$TMPDIR``, so a second MPS job of
    the same user on the same node gets its own daemon), exports
    ``CUDA_MPS_ACTIVE_THREAD_PERCENTAGE`` (NVIDIA's ``200 / N`` rule), then
    launches each task in the background with its own stdout/stderr files,
    spreading tasks round-robin over the GPUs Slurm exposed through
    ``CUDA_VISIBLE_DEVICES``. It waits for all of them, stops the daemon,
    and exits non-zero if any task failed, so Slurm reports FAILED and
    ``check_job`` records the failure on the nodes that did not complete
    themselves (a node that already called ``complete_node`` keeps that
    status).

    With a container configured and no explicit ``environment``, each task
    is wrapped with ``singularity exec`` binding its own ``job_dir`` plus
    the MPS pipe directory (``$CUDA_MPS_PIPE_DIRECTORY``), which the CUDA
    client inside the container needs to reach the daemon on the host.
    """
    n_tasks = len(tasks)
    lines = _sbatch_header(
        job_name=job_name, partition=partition, cpus_per_task=cpus_per_task, gpus=gpus,
        gres=gres, time_limit=time_limit, memory=memory, dependency=dependency,
        stdout_log=stdout_log, stderr_log=stderr_log, account=account, qos=qos,
        comment=comment, extra_sbatch=extra_sbatch, environment=environment,
    )

    mps_log_dir = str(Path(output_dir) / f"{job_name}_%j.mps")
    lines.extend([
        f"# NVIDIA MPS: {n_tasks} OpenMM process(es) share the {gpus} GPU(s) of this job",
        'MDCLAW_MPS_TMP="${TMPDIR:-/tmp}"',
        'MDCLAW_MPS_ROOT="${MDCLAW_MPS_TMP%/}/mdclaw-mps-${SLURM_JOB_ID:-$$}"',
        'export CUDA_MPS_PIPE_DIRECTORY="${MDCLAW_MPS_ROOT}/pipe"',
    ])
    if container and not environment:
        # The worker alone knows TMPDIR and the job ID. Check the pipe
        # against the static plans before starting the daemon or any client.
        plans = [m for task in tasks for m in getattr(task["command"], "mounts", None) or ()]
        destinations = sorted({str(m.destination) for m in plans})
        blocked = sorted({str(m.destination) for m in plans if m.mode == "ro" or m.source != m.destination})
        lines.extend([
            'case "$CUDA_MPS_PIPE_DIRECTORY" in',
            r"""  [!/]*|*//*|*/./*|*/../*|*[,:\"]*|*$'\n'*|*$'\r'*) echo "[mdclaw mps] invalid pipe bind" >&2; exit 1 ;;""",
            "esac",
            f"for dest in {shlex.join(destinations)}; do",
            '  if [[ "$dest/" == "$CUDA_MPS_PIPE_DIRECTORY/"* ]]; then',
            '    echo "[mdclaw mps] bind at $dest conflicts with the MPS pipe" >&2; exit 1',
            '  fi',
            "done",
            f"for dest in {shlex.join(blocked)}; do",
            '  if [[ "$CUDA_MPS_PIPE_DIRECTORY/" == "${dest%/}/"* ]]; then',
            '    echo "[mdclaw mps] pipe shadowed by bind at $dest" >&2; exit 1',
            '  fi',
            "done",
        ])
    lines.extend([
        f"export CUDA_MPS_LOG_DIRECTORY={_mps_log_word(mps_log_dir)}",
        f"export CUDA_MPS_ACTIVE_THREAD_PERCENTAGE={active_thread_percentage}",
        'mkdir -p "$CUDA_MPS_PIPE_DIRECTORY" "$CUDA_MPS_LOG_DIRECTORY"',
        "if ! command -v nvidia-cuda-mps-control >/dev/null 2>&1; then",
        '  echo "[mdclaw mps] nvidia-cuda-mps-control not found on $(hostname); cannot start MPS" >&2',
        "  exit 1",
        "fi",
        "mdclaw_mps_stop() {",
        "  echo quit | nvidia-cuda-mps-control >/dev/null 2>&1 || true",
        '  rm -rf "$MDCLAW_MPS_ROOT"',
        "}",
        "mdclaw_mps_terminate() {",
        '  echo "[mdclaw mps] SIGTERM received; forwarding to tasks" >&2',
        '  kill -TERM "${MDCLAW_MPS_PIDS[@]}" 2>/dev/null',
        "  wait",
        "  mdclaw_mps_stop",
        "  exit 143",
        "}",
        "trap mdclaw_mps_stop EXIT",
        "trap mdclaw_mps_terminate TERM",
        "if ! nvidia-cuda-mps-control -d; then",
        '  echo "[mdclaw mps] failed to start the MPS control daemon on $(hostname)" >&2',
        "  exit 1",
        "fi",
        f'echo "[mdclaw mps] daemon started on $(hostname): tasks={n_tasks} gpus={gpus} '
        'active_thread_percentage=$CUDA_MPS_ACTIVE_THREAD_PERCENTAGE '
        'CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES:-unset}"',
        "IFS=',' read -r -a MDCLAW_MPS_DEVICES <<< \"${CUDA_VISIBLE_DEVICES:-}\"",
        "MDCLAW_MPS_PIDS=()",
        "MDCLAW_MPS_NODES=()",
        "",
        *(_container_runtime_preamble(container) if (container and not environment) else []),
        "# Tasks: one background process per DAG node, round-robin over the visible GPUs",
    ])

    for idx, task in enumerate(tasks):
        if container and not environment:
            cmd = _build_singularity_command(
                task["command"], container, output_dir=task["job_dir"],
                runtime_binds=["$CUDA_MPS_PIPE_DIRECTORY"],
                runtime_env=("CUDA_MPS_PIPE_DIRECTORY", "CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", "CUDA_VISIBLE_DEVICES"),
            )
        else:
            cmd = render_command(task["command"])
        task_stdout, task_stderr = _mps_task_log_paths(output_dir, job_name, idx)
        label = shlex.quote(f"job_dir={task['job_dir']} node_id={task['node_id']}")
        lines.extend([
            f"# slot {idx}: {task['job_dir']!r} {task['node_id']!r}",
            "(",
            f"  export MDCLAW_MPS_SLOT={idx}",
            "  if [ ${#MDCLAW_MPS_DEVICES[@]} -gt 0 ]; then",
            f'    export CUDA_VISIBLE_DEVICES="${{MDCLAW_MPS_DEVICES[$(({idx} % ${{#MDCLAW_MPS_DEVICES[@]}}))]}}"',
            "  fi",
            f"  {cmd}",
            f") > {_mps_log_word(task_stdout)} 2> {_mps_log_word(task_stderr)} &",
            f"MDCLAW_MPS_PIDS[{idx}]=$!",
            f"MDCLAW_MPS_NODES[{idx}]={label}",
            f'echo "[mdclaw mps] slot {idx} started pid=${{MDCLAW_MPS_PIDS[{idx}]}}: ${{MDCLAW_MPS_NODES[{idx}]}}"',
        ])

    lines.extend([
        "",
        "# Wait for every slot; any failure fails the job",
        "MDCLAW_MPS_STATUS=0",
        'for slot in "${!MDCLAW_MPS_PIDS[@]}"; do',
        '  if wait "${MDCLAW_MPS_PIDS[$slot]}"; then',
        '    echo "[mdclaw mps] slot $slot finished: ${MDCLAW_MPS_NODES[$slot]}"',
        "  else",
        "    rc=$?",
        '    echo "[mdclaw mps] slot $slot FAILED (exit $rc): ${MDCLAW_MPS_NODES[$slot]}" >&2',
        "    MDCLAW_MPS_STATUS=1",
        "  fi",
        "done",
        'echo "[mdclaw mps] all slots finished; status=$MDCLAW_MPS_STATUS"',
        "exit $MDCLAW_MPS_STATUS",
        "",
    ])

    return "\n".join(lines)
