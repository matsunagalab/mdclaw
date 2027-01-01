"""SLURM Server - Generic SLURM job submission and management.

Provides tools for submitting, monitoring, and managing SLURM batch jobs.
These tools are MD-agnostic: they handle job scripts, submission, and log
retrieval for any workload (MD, structure prediction, analysis, etc.).

Automatic jobs supply argv. Handwritten payloads use a bounded shell adapter.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import (
    create_tool_not_available_error,
    create_validation_error,
    create_validation_error_from_guardrails,
    ensure_directory,
    generate_job_id,
    guardrail_messages,
    get_timeout,
    split_guardrail_results,
    tail_for_agent,
)

from mdclaw._tool_meta import tool_parameter_examples
from mdclaw.slurm import _base
from mdclaw.slurm.config import validate_container_flags
from mdclaw.slurm._base import _SUBMITTED_BATCH_JOB_RE
from mdclaw.slurm.config import container_bind_error, ensure_gpu_passthrough, normalize_partition, resolve_container_runtime, resolve_container_source, uncontained_mdclaw_warning, _get_container_config, _get_policy, _is_partition_allowed, _load_cluster_config, _resolve_job_command, _validate_against_policy, _validate_sbatch_directive_values
from mdclaw.slurm.node_sync import _clear_slurm_submission_intent, _mark_slurm_submission_uncertain, _reserve_slurm_submission_on_node, _rollback_slurm_stamp_on_node, _stamp_slurm_on_node, _try_scancel_submitted_job, _validate_node_ready_for_slurm_submit, find_marked_job, sbatch_outcome_uncertain, submission_marker
from mdclaw.slurm.execution import Execution, MdclawCommand, external_execution
from mdclaw.slurm.preflight import task_advice
from mdclaw.slurm.sbatch import _generate_array_sbatch_script, _generate_sbatch_script, write_submission_script
from mdclaw.slurm.tracker import _append_job_record


def _external_error(field, reason, *, issue="invalid_external"):
    error = create_validation_error(field, reason, code="script_arguments_invalid", context_extra={"issue": issue})
    error["next_action"] = f"Correct {field}. {reason}"
    return error


def _authority_error(field):
    return _external_error(
        field, "External execution cannot own a DAG node. Keep the original job_dir, node_id, "
        "stage command and dependencies on the DAG submission. Submit independent work separately.",
        issue="external_dag_conflict")


def _payload(field, command, allow_container_command):
    """Snapshot handwritten input before checking wrapper policy and CLI."""
    from mdclaw.slurm.script_check import ManualScript

    if isinstance(command, MdclawCommand):
        return command, None, None
    if not isinstance(command, str) or "\0" in command:
        return None, create_validation_error(field, "Pass a shell script without NUL bytes.",
                                             code="script_arguments_invalid"), None
    source = ManualScript(command)
    if not source.containers:
        return source, None, None
    offending, uses_single_hyphen_nv = source.containers[0]
    if not allow_container_command:
        return None, create_validation_error(
            field,
            f"container runtime command '{offending}' is not allowed in the submitted payload",
            expected="a payload command without its own container runtime wrapper",
            actual=f"offending token: {offending}",
            hints=[
                "Pass only the payload command because configure_container supplies "
                "the container image and execution flags.",
                "For a deliberate custom invocation, pass --allow-container-command.",
            ],
            code="container_command_in_script",
        ), None

    if uses_single_hyphen_nv:
        return source, None, (
            f"Allowed custom container command '{offending}', but it contains '-nv' "
            "(single hyphen); Singularity/Apptainer GPU passthrough uses '--nv'."
        )
    return source, None, None


def _script_file(script: str) -> Optional[str]:
    """The path when ``script`` names an existing file (a long inline command
    is not a path: ``is_file`` raises ENAMETOOLONG on some systems)."""
    try:
        return str(Path(script)) if Path(script).is_file() else None
    except (OSError, ValueError):
        return None


def submission_paths(command: str | Execution, out_dir: Path, job_dirs: list[str], *, host=True) -> list[tuple[str, object, bool]]:
    """``(role, path, must_exist)`` of every path the job reads or writes."""
    from mdclaw.slurm.paths import command_path_arguments, literal_path

    items: list[tuple[str, object, bool]] = [("output_dir", out_dir, False),
                                             ("working directory", Path.cwd(), True)]
    items += [("job_dir", jd, True) for jd in job_dirs if jd]
    external = isinstance(command, Execution) and command.external_argv
    if external and host and "/" in command.source[0]:
        items.append(("external.executable", Path(command.source[0]).absolute(), False))
    if external and command.declared_paths is not None:
        items.extend((f"external.paths[{i}]", path, True) for i, path in enumerate(command.declared_paths))
        return items
    for flag, value in command_path_arguments(command):
        path = literal_path(value)
        if path is not None:
            required = flag in {"--job-dir", "--study-dir"} and not external
            items.append((flag, path, required))
    return items


def allocation_gpus(gpus, gres, extra_sbatch, nodes=1, *, environment=None):
    """Resolve the directive Slurm will actually use, including GRES precedence."""
    from mdclaw.slurm.shell import validate_environment

    if environment:
        try:
            if not isinstance(environment, str) or "\0" in environment:
                raise ValueError("Invalid setup text")
            validate_environment(environment)
        except ValueError as exc:
            error = create_validation_error("environment", f"Invalid setup: {exc}", code="script_arguments_invalid")
            error["next_action"] = ("Use one module load, export, or activation command per line in environment. "
                                    "Put the workload in external, script or the corresponding task field.")
            return 0, error
    # Extra options must not replace the target, parent's dependency or allocation.
    reserved = ("gres", "gpus", "dependency", "array", "wrap", "chdir", "comment", "nodes",
                "time", "ntasks", "cpus-per-task", "mem", "partition", "account", "qos", "nodelist")
    options = re.findall(r"""(?:^|[\s'"])(--?[a-zA-Z][\w-]*)""", extra_sbatch or "")
    families = ("--gpus-", "--tres-", "--cpus-", "--mem-per-", "--ntasks-")
    if any((opt.startswith(families) or any(key.startswith(opt[2:]) for key in reserved))
           if opt.startswith("--") else opt[1] in "GdaDNtncpAwq" for opt in options):
        return 0, create_validation_error(
            "extra_sbatch", "Use the submission parameters for resources and dependencies. "
            "Keep the dispatch, working directory and submission marker unchanged.",
            code="invalid_parameter_value")
    if gres:
        # GRES is per node. --gpus, policy and MPS sizing use job totals.
        gpus = 0
        for item in gres.split(","):
            if item.split(":", 1)[0] != "gpu":
                continue
            match = re.fullmatch(r"gpu(?::(?:[\w.-]+:)?(\d{1,9}))?", item)
            if not match:
                return 0, create_validation_error("gres", "Use gpu, gpu:COUNT or gpu:MODEL:COUNT.",
                                                  code="invalid_parameter_value")
            gpus += int(match[1] or 1) * nodes
    if gpus < 0:
        return 0, create_validation_error("gpus", "Use a nonnegative GPU count.", code="invalid_parameter_value")
    return gpus, None


def require_gpu(gpus, gres, result):
    """An explicit GRES wins over --gpus, even when it supplies no GPU."""
    if gpus:
        return gpus, None
    if gres:
        error = create_validation_error("gres", "This execution requires a positive GPU allocation.",
                                        code="invalid_parameter_value")
        error["next_action"] = "Include gpu:1 in --gres or omit --gres and use --gpus 1."
        return 0, error
    result["warnings"].append("Auto-set --gpus 1 because the run command requests a GPU platform (CUDA/OpenCL).")
    return 1, None


@tool_parameter_examples(external=[{"executable": "python", "argv": ["-m", "train"], "paths": []}])
def submit_job(
    script: Optional[str] = None,
    job_name: Optional[str] = None,
    partition: Optional[str] = None,
    nodes: int = 1,
    ntasks: int = 1,
    cpus_per_task: int = 1,
    gpus: int = 0,
    gres: Optional[str] = None,
    time_limit: str = "24:00:00",
    memory: Optional[str] = None,
    nodelist: Optional[str] = None,
    dependency: Optional[str] = None,
    output_dir: Optional[str] = None,
    account: Optional[str] = None,
    qos: Optional[str] = None,
    extra_sbatch: Optional[str] = None,
    environment: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
    allow_container_command: bool = False,
    external: Optional[dict] = None,
) -> dict:
    """Submit one SLURM job with exactly one of external or script.

    Prefer external for a standalone application.
    For example, mdclaw submit_job --external '{"executable":"python","argv":["-m","train"],"paths":[]}' --gpus 1
    Use script for a direct MDClaw stage or a fixed shell program.

    Args:
        external: External application as {"executable":"./solver","argv":["a b"],"paths":[]}.
            Declare all required shared files and directories in paths, or [] for none.
            Omitting paths selects legacy path inference from options before --.
            Supply a literal string list with no shell expansion, even for $HOME or *.
            Set Slurm resources explicitly. Omit script, job_dir and node_id.
            Use the application itself without a launcher or inline interpreter.
        script: Path to a script file, or a command string to execute.
            Every literal ``mdclaw`` line is parsed by the CLI's own parser
            before sbatch: an argument it would refuse is answered with
            ``script_arguments_invalid`` (argparse's message, near-miss
            suggestions and the corrected command when unambiguous), text
            left from an example (``...``, ``<job_dir>``) with
            ``script_placeholder_unfilled``. A submission linked to a DAG
            node is also refused when the node's parents are of a type its
            stage cannot hang from, a parent has failed, the literal
            command's tool runs on another stage
            (``node_execution_context_invalid``), or the declared conditions
            of a run_minimization / run_equilibration / run_production node
            do not match what the command will use (same code, with the
            corrected command); see condition_preflight in the result.
            Use direct invocations or simple fixed function calls. Dynamic
            MDClaw dispatch is refused even with an explicit allocation.
            If the path exists as a file, it is wrapped with SBATCH headers.
            Otherwise, a complete script is generated from the command string.
        job_name: Job name (default: mdclaw_<random>).
        partition: SLURM partition. If None, uses first partition from
            .mdclaw_cluster.json.
        nodes: Number of nodes (default: 1).
        ntasks: Number of tasks (default: 1).
        cpus_per_task: CPUs per task (default: 1).
        gpus: Total GPUs for the job via --gpus (default: 0 = no GPU).
            If left at 0 (and gres is unset) but an MDClaw stage requests a GPU
            OpenMM platform (--platform CUDA/OpenCL), this is auto-set to 1 and
            a warning is emitted, so a CUDA run never lands on a CPU-only node.
        gres: GRES specification (e.g., "gpu:a100:1", "gpu:2"). Overrides
            gpus if both are set. Maps to --gres in sbatch. Setting gres
            suppresses the --platform-driven GPU autodetection.
        time_limit: Wall time in HH:MM:SS or D-HH:MM:SS (default: 24:00:00).
        memory: Memory per node (e.g., "64G"). None = SLURM default.
        nodelist: Specific node(s) to run on (e.g., "gpu01", "gpu[01-03]").
            Maps to -w/--nodelist in sbatch.
        dependency: Job dependency specification (e.g., "afterok:12345").
            Maps to --dependency in sbatch. Common patterns:
            - "afterok:JOB_ID": start after JOB_ID completes successfully
            - "afterany:JOB_ID": start after JOB_ID finishes (any exit code)
            For a DAG node, an unfinished parent queued as a Slurm job is
            added as ``afterok:<its job>`` when missing (``dependency_added``
            in the result); a parent that was never submitted
            (``parent_not_submitted``), a job of a non-ancestor node
            (``dependency_not_parent_job``) and an afterok on a job that
            already failed or was cancelled (``dependency_unsatisfiable``)
            are refused.
        output_dir: Directory for logs and generated script. Default: cwd.
            It, the working directory, the job directory and the script's
            path arguments must be visible from a compute node: a path under
            /tmp, /var/tmp, /dev/shm or on a memory filesystem is refused
            (``submission_path_not_shared``; ``MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS=1``
            lifts it on a single-machine Slurm), and a container bind
            source that does not exist with ``container_bind_missing``.
        account: SLURM account/project.
        qos: Quality of service.
        extra_sbatch: Additional #SBATCH lines (newline-separated).
        environment: One module load, export or activation per line.
            Inserted before the main command. If None, auto-inserts from
            MDCLAW_MODULE_LOADS if set.
        job_dir: Optional path to a schema-v3 job directory. When provided
            together with ``node_id``, the SLURM job ID is stamped on that
            node's ``node.json`` metadata and the node's status is advanced
            to ``queued``. On stamping failure the submitter attempts to cancel
            the allocation. Check the warnings and Slurm state before retrying.
        node_id: Optional node ID within ``job_dir`` whose ``node.json``
            receives the SLURM metadata.
        allow_container_command: Permit a deliberate container runtime command
            in ``script``. By default it is refused because
            ``configure_container`` owns the container wrapper and flags.

    Returns:
        dict with:
          - success: bool
          - slurm_job_id: str - SLURM job ID
          - job_name: str
          - script_file: str - Path to generated/used sbatch script
          - stdout_log: str - Path to stdout log
          - stderr_log: str - Path to stderr log
          - output_dir: str
          - job_dir: str | None - echoed from input
          - node_id: str | None - echoed from input
          - errors: list[str]
          - warnings: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "slurm_job_id": None,
        "job_name": None,
        "script_file": None,
        "stdout_log": None,
        "stderr_log": None,
        "output_dir": None,
        "job_dir": job_dir,
        "node_id": node_id,
        "errors": [],
        "warnings": [],
    }

    if external is not None and (job_dir is not None or node_id is not None):
        return {**result, **_authority_error("external")}
    if (script is None) == (external is None):
        return {**result, **_external_error("external", "Provide exactly one of script or external.")}

    if node_id and not job_dir:
        return {
            **result,
            **create_validation_error(
                "node_id",
                "node_id requires job_dir",
                actual=f"node_id={node_id!r} without job_dir",
                expected="both job_dir and node_id, or neither",
                hints=["Pass --job-dir together with --node-id."],
            ),
        }
    if job_dir and node_id:
        node_error = _validate_node_ready_for_slurm_submit(job_dir, node_id)
        if node_error:
            return {**result, **node_error}

    from mdclaw.slurm.dependency import unsatisfiable_without_node
    from mdclaw.slurm.preflight import submission_preflight
    from mdclaw.slurm.script_check import find_placeholders, placeholder_error

    if dependency and find_placeholders(dependency):
        return {**result, **placeholder_error("dependency", find_placeholders(dependency))}
    gpus, error = allocation_gpus(gpus, gres, extra_sbatch, nodes, environment=environment)
    if error:
        return {**result, **error}
    script_file = _script_file(script) if isinstance(script, str) else None
    if external is not None:
        try:
            command = external_execution(external)
        except ValueError as exc:
            return {**result, **_external_error("external", str(exc))}
    else:
        command = _resolve_job_command(script_file) if script_file else script
        command, error, warning = _payload("script", command, allow_container_command)
        if error:
            return {**result, **error}
        if warning:
            result["message"] = warning
            result["warnings"].append(warning)
    preflight = submission_preflight(command, job_dir, node_id, time_limit=time_limit,
                                     dependency=dependency, script_file=script_file)
    if preflight["condition_preflight"] is not None:
        result["condition_preflight"] = preflight["condition_preflight"]
    if preflight["error"]:
        return {**result, **preflight["error"]}
    result["warnings"].extend(preflight["warnings"])
    if preflight["dependency_added"]:
        result["dependency_added"] = preflight["dependency_added"]
    if preflight["requests_gpu"]:
        gpus, error = require_gpu(gpus, gres, result)
        if error:
            return {**result, **error}
    command = preflight["execution"]
    dependency = preflight["dependency"]
    if dependency and not (job_dir and node_id):
        dependency_error = unsatisfiable_without_node(dependency)
        if dependency_error:
            return {**result, **dependency_error}
    if dependency:
        result["dependency"] = dependency
    if not _base.check_external_tool("sbatch"):
        return {**result, **create_tool_not_available_error(
            "sbatch", "SLURM is not installed or not in PATH."
        )}

    # Defaults
    if not job_name:
        job_name = f"mdclaw_{generate_job_id(6)}"
    result["job_name"] = job_name

    config = _load_cluster_config()
    container = _get_container_config(config)
    out_dir = Path(output_dir) if output_dir else Path.cwd()
    from mdclaw.slurm.paths import check_paths

    path_error = check_paths(submission_paths(command, out_dir, [job_dir],
                                              host=not container or bool(environment)))
    if path_error:
        return {**result, **path_error}
    ensure_directory(out_dir)
    out_dir = out_dir.resolve()
    result["output_dir"] = str(out_dir)

    # Load policy and apply defaults
    policy = _get_policy(config)
    defaults = policy.get("defaults", {})
    partition = normalize_partition(partition, result["warnings"])

    # Apply policy defaults (only when user didn't specify)
    if not partition and defaults.get("partition"):
        partition = defaults["partition"]
        result["warnings"].append(f"Using policy default partition: {partition}")
    if not account and defaults.get("account"):
        account = defaults["account"]
        result["warnings"].append(f"Using policy default account: {account}")
    if not qos and defaults.get("qos"):
        qos = defaults["qos"]
        result["warnings"].append(f"Using policy default qos: {qos}")

    # Auto-select partition from cluster config (if still not set)
    if not partition:
        if config and config.get("partitions"):
            # Filter by policy
            available = [
                p for p in config["partitions"]
                if _is_partition_allowed(p["name"], policy)
            ]
            if not available:
                available = config["partitions"]
            # Prefer a GPU partition if gpus > 0
            if gpus > 0:
                for p in available:
                    if p.get("gpus_per_node", 0) > 0:
                        partition = p["name"]
                        break
            if not partition and available:
                partition = available[0]["name"]
            if partition:
                result["warnings"].append(f"Auto-selected partition: {partition}")

    # Validate against policy
    if policy:
        policy_results = _validate_against_policy(
            partition=partition,
            gpus=gpus,
            cpus_per_task=cpus_per_task,
            nodes=nodes,
            time_limit=time_limit,
            memory=memory,
            policy=policy,
        )
        blocking_results, warning_results = split_guardrail_results(policy_results)
        result["warnings"].extend(guardrail_messages(warning_results))
        if blocking_results:
            return {
                **result,
                **create_validation_error_from_guardrails(
                    "policy",
                    policy_results,
                    summary="; ".join(guardrail_messages(blocking_results)),
                    actual=(
                        f"partition={partition}, gpus={gpus}, cpus_per_task={cpus_per_task}, "
                        f"nodes={nodes}, time_limit={time_limit}, memory={memory}"
                    ),
                ),
            }

    # Log file paths
    stdout_log = str(out_dir / f"{job_name}_%j.out")
    stderr_log = str(out_dir / f"{job_name}_%j.err")
    result["stdout_log"] = stdout_log
    result["stderr_log"] = stderr_log

    directive_error = _validate_sbatch_directive_values({
        "job_name": job_name,
        "partition": partition,
        "gres": gres,
        "time_limit": time_limit,
        "memory": memory,
        "nodelist": nodelist,
        "dependency": dependency,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "account": account,
        "qos": qos,
    })
    if directive_error:
        return {**result, **directive_error}

    # Container config — used when environment is not explicitly provided
    # (``command`` was resolved above, before GPU-platform autodetection).
    # Same gate the sbatch generator uses: an explicit environment takes
    # precedence over container execution, so there is no container to resolve
    # a source root for.
    if container and not environment:
        flags_error = validate_container_flags(container)
        if flags_error:
            return {**result, **flags_error}
        container_error = resolve_container_source(container)
        if container_error:
            return {**result, **container_error}
        runtime_error = resolve_container_runtime(container, warnings=result.setdefault("warnings", []),
                                                  notes=result.setdefault("notes", []))
        if runtime_error:
            return {**result, **runtime_error}
        ensure_gpu_passthrough(container, gpus, gres, result["warnings"])
        bind_error = container_bind_error([(command, str(out_dir))], container, result["warnings"])
        if bind_error:
            return {**result, **bind_error}
    if not result.get("notes"):
        result.pop("notes", None)
    uncontained = uncontained_mdclaw_warning([command], container, environment)
    if uncontained:
        result.setdefault("warnings", []).append(uncontained)

    # The marker written into the job's --comment: when sbatch's answer is
    # lost, the queue says whether the job exists.
    submission_intent_id: Optional[str] = None
    marker: Optional[str] = None
    if command.external_argv or (job_dir and node_id):
        submission_intent_id = uuid.uuid4().hex
        marker = submission_marker(submission_intent_id)

    sbatch_content = _generate_sbatch_script(
        command=command,
        job_name=job_name,
        partition=partition,
        nodes=nodes,
        ntasks=ntasks,
        cpus_per_task=cpus_per_task,
        gpus=gpus,
        gres=gres,
        time_limit=time_limit,
        memory=memory,
        nodelist=nodelist,
        dependency=dependency,
        output_dir=str(out_dir),
        account=account,
        qos=qos,
        extra_sbatch=extra_sbatch,
        environment=environment,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        container=container,
        comment=marker,
    )

    # Write the sbatch script
    script_file = write_submission_script(out_dir, sbatch_content, submission_intent_id)
    result["script_file"] = str(script_file)

    if job_dir and node_id:
        reserve_error, _prior_status = _reserve_slurm_submission_on_node(
            str(Path(job_dir).resolve()),
            node_id,
            submission_intent_id,
            kind="single",
            details={
                "slurm_submission_job_name": job_name,
                "slurm_submission_script_file": str(script_file),
                "slurm_submission_stdout_log": stdout_log,
                "slurm_submission_stderr_log": stderr_log,
            },
        )
        if reserve_error:
            return {**result, **reserve_error}

    # Submit
    timeout = get_timeout("slurm")
    reserved = [(str(Path(job_dir).resolve()), node_id)] if job_dir and node_id else []
    slurm_job_id = _submit_sbatch(script_file, result, timeout, submission_intent_id, reserved)

    if slurm_job_id:
        result["slurm_job_id"] = slurm_job_id

        # Resolve %j in log paths
        result["stdout_log"] = stdout_log.replace("%j", slurm_job_id)
        result["stderr_log"] = stderr_log.replace("%j", slurm_job_id)

        # Save metadata
        metadata = {
            "slurm_job_id": slurm_job_id,
            "job_name": job_name,
            "script_file": str(script_file),
            "stdout_log": result["stdout_log"],
            "stderr_log": result["stderr_log"],
            "output_dir": str(out_dir),
            "partition": partition,
            "gpus": gpus,
            "time_limit": time_limit,
        }
        meta_path = out_dir / "job_metadata.json"
        try:
            meta_path.write_text(json.dumps(metadata, indent=2))
        except OSError as e:
            result["warnings"].append(f"Could not save metadata: {e}")

        # Stamp the DAG node (optional; best-effort).
        # For a single submit_job, parent = child = slurm_job_id, so a
        # downstream caller can still read a stable `slurm_parent_job_id`
        # off the node and build an `afterok:<id>` dependency against it.
        if job_dir and node_id:
            stamp_err = _stamp_slurm_on_node(
                str(Path(job_dir).resolve()),
                node_id,
                slurm_job_id,
                script_file=str(script_file),
                stdout_log=result["stdout_log"],
                stderr_log=result["stderr_log"],
                parent_job_id=slurm_job_id,
                submission_intent_id=submission_intent_id,
            )
            if stamp_err:
                result["errors"].append(stamp_err)
                rollback_warning = _try_scancel_submitted_job(
                    slurm_job_id, timeout
                )
                if rollback_warning:
                    result["warnings"].append(rollback_warning)
                if submission_intent_id:
                    _clear_slurm_submission_intent(
                        str(Path(job_dir).resolve()),
                        node_id,
                        submission_intent_id,
                        submitted_job_id=slurm_job_id,
                    )
                return result

        # Track in JSONL (includes node linkage when provided)
        tracker_record = {
            "job_id": slurm_job_id,
            "job_name": job_name,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "status": "SUBMITTED",
            "partition": partition,
            "gpus": gpus,
            "time_limit": time_limit,
            **command.record(script),
            "script_file": str(script_file),
            "output_dir": str(out_dir),
            "stdout_log": result["stdout_log"],
            "stderr_log": result["stderr_log"],
        }
        if dependency:
            tracker_record["dependency"] = dependency
        if job_dir:
            tracker_record["job_dir"] = str(Path(job_dir).resolve())
        if node_id:
            tracker_record["node_id"] = node_id
        result["warnings"].extend(_append_job_record(tracker_record) or [])

        result["success"] = True

    # A lost answer keeps its reservation (check_job settles it); every other
    # failure frees the node for a corrected submission.
    if reserved and not result["success"] and result.get("code") != "slurm_submit_uncertain":
        _clear_slurm_submission_intent(
            str(Path(job_dir).resolve()),
            node_id,
            submission_intent_id,
        )

    return result


def _sbatch_error_detail(exc: Exception, timeout) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"sbatch timed out after {timeout}s"
    text = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or str(exc)
    return tail_for_agent(str(text)).strip()


@dataclass
class _SchedulerReply:
    """Keep controller evidence in the scope responsible for registration."""

    output: str | bytes | None = None
    marker_job: str | None = None

    def match(self):
        output = self.output or ""
        return _SUBMITTED_BATCH_JOB_RE.match(output.decode(errors="replace") if isinstance(output, bytes) else output)

    @property
    def job_id(self):
        match = self.match()
        if match:
            return match.group(1)
        parent = (self.marker_job or "").split("_", 1)[0]
        return parent if parent.isdigit() else None


def _submit_sbatch(script_file: Path, result: dict, timeout: int, intent: Optional[str],
                   reserved: list[tuple[str, str]], *, group: bool = False,
                   reply: Optional[_SchedulerReply] = None) -> Optional[str]:
    """Resolve an sbatch reply for one scheduler request and all its node reservations.

    The job comment identifies the submission. The array index or MPS slot
    already stored under each node lock identifies the task within it.
    """
    shared = reply is not None
    if not shared:
        reply = _SchedulerReply()
    try:
        return _resolve_sbatch(script_file, result, timeout, intent, reserved, group, reply)
    except BaseException as exc:
        # Interrupting the submitter (including a queue lookup) says
        # nothing about whether Slurm already accepted the script.
        if shared and reply.job_id:
            raise
        if intent and result.get("code") != "slurm_submit_uncertain":
            _retain_submission(result, reserved, intent, f"{type(exc).__name__}: {exc}")
            if isinstance(exc, OSError):
                return None
            # Preserve cancellation semantics and the marker even without a DAG.
            exc.add_note(result["next_action"])
        raise


def _resolve_sbatch(script_file, result, timeout, intent, reserved, group, reply):
    error = None
    try:
        reply.output = _base.run_command(["sbatch", str(script_file)], timeout=timeout).stdout
    except (FileNotFoundError, PermissionError) as exc:
        # exec failed before sbatch could send the request.
        result["code"] = "slurm_submit_failed"
        result["errors"].append(f"Cannot launch sbatch: {exc}")
        return None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        error = exc
        reply.output = exc.stdout
    match = reply.match()
    if match:
        if error:
            result["warnings"].append(f"sbatch reported job {match.group(1)} before exiting: {error}")
        return match.group(1)
    if error:
        detail = _sbatch_error_detail(error, timeout)
        rejected = (isinstance(error, subprocess.CalledProcessError) and error.returncode > 0
                    and not sbatch_outcome_uncertain(detail))
        if rejected or not intent:
            result["code"] = "slurm_submit_failed"
            result["errors"].append(f"sbatch failed: {detail}")
            return None
    else:
        detail = f"Could not parse sbatch output: {reply.output}"
        if not intent:
            result["code"] = "slurm_submit_failed"
            result["errors"].append(detail)
            return None

    # A worker may already be waiting. For a group, try one immediate
    # lookup, then let each task or check_job confirm its own identity.
    reply.marker_job, _ = find_marked_job(submission_marker(intent), wait_seconds=0 if group else None)
    if parent := reply.job_id:
        result["warnings"].append(
            f"sbatch answered '{detail}', but the queue holds job {parent} with this submission's marker."
        )
        return parent

    _retain_submission(result, reserved, intent, detail)
    return None


def _retain_submission(result, reserved, intent, detail):
    """Preserve every task until a worker or check_job confirms its marker."""
    checks = [f"mdclaw check_job --job-dir {shlex.quote(job)} --node-id {shlex.quote(node)}"
              for job, node in reserved]
    if not checks:
        checks.append(f"Look up comment {submission_marker(intent)} with squeue --me -o '%i %k' "
                      "and check accounting before retrying. Do not submit a duplicate.")
    message = f"{detail}. Slurm may hold the job. {checks[0]}"
    if reserved:
        message += " All nodes keep their reservations. Check each task before resubmitting."
    result.update(code="slurm_submit_uncertain", message=message, next_action=checks[0],
                  submission_intent_id=intent, hints=checks)
    result["errors"].append(message)
    for job, node in reserved:
        try:
            _mark_slurm_submission_uncertain(job, node, intent, detail)
        except (OSError, ValueError) as exc:
            result["warnings"].append(f"Could not annotate reservation for {job}/{node}: {exc}")


# ---------------------------------------------------------------------------
# Job array submission (multi-node DAG)
# ---------------------------------------------------------------------------


@tool_parameter_examples(tasks=[[{"external": {"executable": "./solver", "argv": ["a b"], "paths": []}},
                                 {"external": {"executable": "./solver", "argv": ["c"], "paths": []}}]])
def submit_array_job(
    tasks: list[dict],
    job_name: Optional[str] = None,
    partition: Optional[str] = None,
    cpus_per_task: int = 1,
    gpus: int = 0,
    gres: Optional[str] = None,
    time_limit: str = "24:00:00",
    memory: Optional[str] = None,
    max_concurrent: Optional[int] = None,
    dependency: Optional[str] = None,
    output_dir: Optional[str] = None,
    account: Optional[str] = None,
    qos: Optional[str] = None,
    extra_sbatch: Optional[str] = None,
    environment: Optional[str] = None,
    allow_container_command: bool = False,
) -> dict:
    """Submit a SLURM array of independent external applications or DAG tasks.

    Use one form throughout the array. For an external array, for example,
    mdclaw submit_array_job --tasks '[{"external":{"executable":"./solver","argv":["a b"],"paths":[]}}]' --gpus 1
    Each external entry has only the external field. Arguments are literal.
    Specify resources explicitly and track the resulting jobs by Slurm ID.

    For DAG tasks, fan out N independent workflow nodes
    (for example, N production replicates from the same equilibration, or
    N eq nodes from N different systems) as a single sbatch submission with
    ``#SBATCH --array=0-N-1``.

    Each DAG task dict MUST carry:
      - ``job_dir`` (str): absolute path to the job directory (schema v3)
      - ``node_id`` (str): the node this array task is responsible for
      - ``command`` (str): the shell command to execute for this task.
        Typically a ``mdclaw --job-dir <jd> --node-id <nid> <tool> ...``
        invocation. The command is wrapped with ``singularity exec`` when
        a container is configured (matches ``submit_job`` behaviour), with
        that task's ``job_dir`` as the primary bind path.

    Policy validation (partition / gpus / cpus / time / memory) runs exactly
    as in ``submit_job``. The ``--array`` spec appends ``%<max_concurrent>``
    when that argument is given so the scheduler caps simultaneously-running
    tasks.

    On success, every DAG task's ``node.json`` is stamped with:
      - ``slurm_job_id`` = ``<parent_id>_<array_task_id>`` (matches
        ``squeue``/``sacct`` child-id form)
      - ``slurm_array_task_id`` (int)
      - standard script_file / stdout_log / stderr_log paths

    Args:
        tasks: Non-empty list of external objects such as
            [{"external":{"executable":"./solver","argv":["a b"],"paths":[]}}] or a list
            of DAG tasks with job_dir, node_id and command. Keep the forms separate.
            Each external task declares existing shared paths or [] for none.
            Omitting paths selects legacy option inference for that task.
        job_name: Base job name. SLURM adds ``_<task>`` to child jobs'
            display names (the array "parent" keeps the base name).
        partition: SLURM partition.
        cpus_per_task: CPUs per task.
        gpus: GPUs per task. Set explicitly for external tasks. With zero GPUs
            and no gres, an MDClaw stage requesting CUDA or OpenCL sets one
            GPU per task for the whole array with a warning.
        gres: Resource specification per task. Takes precedence over gpus.
        time_limit: Time limit per task.
        memory: Memory per node per task.
        max_concurrent: Upper bound on simultaneously-running array tasks
            (maps to ``--array=0-N%M``). Useful when you want to submit
            many tasks but only let K run at once.
        dependency: Job dependency spec (applied to the parent array).
        output_dir: Directory for logs and the generated sbatch script.
            Log files use ``%A_%a`` so each task lands in its own file.
        account: Slurm account.
        qos: Slurm quality of service.
        extra_sbatch: Additional scheduler directives as in submit_job.
        environment: Explicit environment setup as in submit_job. Overrides the image.
        allow_container_command: Permit deliberate container runtime commands
            in command strings only. By default they are refused because
            ``configure_container`` owns the container wrapper and flags.

    Returns:
        dict with:
          - success: bool
          - parent_job_id: str — SLURM id of the array parent (also returned
            as ``slurm_job_id``; ``--dependency afterok:<id>`` on it waits
            for every task)
          - array_spec: str — e.g. ``"0-2"`` or ``"0-9%3"``
          - tasks: list[dict] — per-task {array_task_id, slurm_job_id,
            job_dir, node_id, stdout_log, stderr_log}
          - script_file: str
          - output_dir: str
          - errors: list[str]
          - warnings: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "parent_job_id": None,
        # Same id under the name submit_job uses, so "--dependency
        # afterok:<slurm_job_id>" reads the same field for both tools.
        "slurm_job_id": None,
        "array_spec": None,
        "tasks": [],
        "script_file": None,
        "output_dir": None,
        "errors": [],
        "warnings": [],
    }

    gpus, error = allocation_gpus(gpus, gres, extra_sbatch, environment=environment)
    if error:
        return {**result, **error}
    normalized_tasks, invalid = normalize_tasks(tasks, result, allow_container_command)
    if invalid:
        return {**result, **invalid}

    if not _base.check_external_tool("sbatch"):
        return {**result, **create_tool_not_available_error(
            "sbatch", "SLURM is not installed or not in PATH."
        )}

    # Resolve job_dirs to absolute and check node.json existence
    task_errors, requests_gpu = preflight_tasks(normalized_tasks, result, time_limit=time_limit, dependency=dependency)
    if task_errors:
        return {**result, **task_errors}
    if requests_gpu:
        gpus, error = require_gpu(gpus, gres, result)
        if error:
            return {**result, **error}
    dependency = result.get("dependency", dependency)
    if not job_name:
        job_name = f"mdclaw_array_{generate_job_id(6)}"
    result["output_dir"] = None

    config = _load_cluster_config()
    container = _get_container_config(config)
    out_dir = Path(output_dir) if output_dir else Path.cwd()
    path_error = tasks_path_error(normalized_tasks, out_dir, host=not container or bool(environment))
    if path_error:
        return {**result, **path_error}
    ensure_directory(out_dir)
    out_dir = out_dir.resolve()
    result["output_dir"] = str(out_dir)

    # Load policy + defaults (same path as submit_job).
    policy = _get_policy(config)
    defaults = policy.get("defaults", {})
    partition = normalize_partition(partition, result["warnings"])

    if not partition and defaults.get("partition"):
        partition = defaults["partition"]
        result["warnings"].append(f"Using policy default partition: {partition}")
    if not account and defaults.get("account"):
        account = defaults["account"]
    if not qos and defaults.get("qos"):
        qos = defaults["qos"]

    if not partition and config and config.get("partitions"):
        available = [
            p for p in config["partitions"]
            if _is_partition_allowed(p["name"], policy)
        ] or config["partitions"]
        if gpus > 0:
            for p in available:
                if p.get("gpus_per_node", 0) > 0:
                    partition = p["name"]
                    break
        if not partition and available:
            partition = available[0]["name"]
        if partition:
            result["warnings"].append(f"Auto-selected partition: {partition}")

    if policy:
        policy_results = _validate_against_policy(
            partition=partition,
            gpus=gpus,
            cpus_per_task=cpus_per_task,
            nodes=1,
            time_limit=time_limit,
            memory=memory,
            policy=policy,
        )
        blocking, warning_res = split_guardrail_results(policy_results)
        result["warnings"].extend(guardrail_messages(warning_res))
        if blocking:
            return {
                **result,
                **create_validation_error_from_guardrails(
                    "policy",
                    policy_results,
                    summary="; ".join(guardrail_messages(blocking)),
                    actual=(
                        f"partition={partition}, gpus={gpus}, "
                        f"cpus_per_task={cpus_per_task}, time_limit={time_limit}, "
                        f"memory={memory}"
                    ),
                ),
            }

    # Log paths use SLURM's %A (array parent) and %a (task id) substitutions.
    stdout_log = str(out_dir / f"{job_name}_%A_%a.out")
    stderr_log = str(out_dir / f"{job_name}_%A_%a.err")

    directive_error = _validate_sbatch_directive_values({
        "job_name": job_name,
        "partition": partition,
        "gres": gres,
        "time_limit": time_limit,
        "memory": memory,
        "dependency": dependency,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "account": account,
        "qos": qos,
    })
    if directive_error:
        return {**result, **directive_error}

    # Same gate the sbatch generator uses: an explicit environment takes
    # precedence over container execution, so there is no container to resolve
    # a source root for.
    if container and not environment:
        flags_error = validate_container_flags(container)
        if flags_error:
            return {**result, **flags_error}
        container_error = resolve_container_source(container)
        if container_error:
            return {**result, **container_error}
        runtime_error = resolve_container_runtime(container, warnings=result.setdefault("warnings", []),
                                                  notes=result.setdefault("notes", []))
        if runtime_error:
            return {**result, **runtime_error}
        ensure_gpu_passthrough(container, gpus, gres, result["warnings"])
        bind_error = tasks_bind_error(normalized_tasks, container, result["warnings"], out_dir=out_dir)
        if bind_error:
            return {**result, **bind_error}
    if not result.get("notes"):
        result.pop("notes", None)
    uncontained = uncontained_mdclaw_warning(
        [t["command"] for t in normalized_tasks], container, environment)
    if uncontained:
        result.setdefault("warnings", []).append(uncontained)

    intent_id = uuid.uuid4().hex
    sbatch_content = _generate_array_sbatch_script(
        comment=submission_marker(intent_id),
        tasks=normalized_tasks,
        job_name=job_name,
        partition=partition,
        cpus_per_task=cpus_per_task,
        gpus=gpus,
        gres=gres,
        time_limit=time_limit,
        memory=memory,
        max_concurrent=max_concurrent,
        dependency=dependency,
        output_dir=str(out_dir),
        account=account,
        qos=qos,
        extra_sbatch=extra_sbatch,
        environment=environment,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        container=container,
    )

    script_file = write_submission_script(out_dir, sbatch_content, intent_id)
    result["script_file"] = str(script_file)

    last_idx = len(normalized_tasks) - 1
    array_spec = f"0-{last_idx}"
    if max_concurrent is not None and max_concurrent > 0:
        array_spec = f"{array_spec}%{max_concurrent}"
    result["array_spec"] = array_spec

    submission_intents: list[tuple[str, str, str, str]] = []
    for idx, task in enumerate(normalized_tasks):
        if not task["batch_node_ids"]:
            continue
        reserve_error, prior_status = _reserve_slurm_submission_on_node(
            task["job_dir"],
            task["node_id"],
            intent_id,
            kind="array",
            array_task_id=idx,
            details={
                "slurm_submission_job_name": job_name,
                "slurm_submission_script_file": str(script_file),
                "slurm_submission_stdout_log": stdout_log,
                "slurm_submission_stderr_log": stderr_log,
            },
        )
        if reserve_error:
            for jd, nid, prior_intent, _prior_status in submission_intents:
                _clear_slurm_submission_intent(jd, nid, prior_intent)
            return {**result, **reserve_error}
        submission_intents.append((
            task["job_dir"],
            task["node_id"],
            intent_id,
            prior_status or "pending",
        ))

    timeout = get_timeout("slurm")
    try:
        parent_id = _submit_sbatch(script_file, result, timeout, intent_id,
                                   [(jd, nid) for jd, nid, _, _ in submission_intents], group=True)
        if not parent_id:
            return result
        result["parent_job_id"] = parent_id
        result["slurm_job_id"] = parent_id

        # Per-task bookkeeping
        tracker_records: list[dict[str, Any]] = []
        stamped_nodes: list[tuple[str, str, str, str]] = []
        for idx, task in enumerate(normalized_tasks):
            child_job_id = f"{parent_id}_{idx}"
            task_stdout = stdout_log.replace("%A", parent_id).replace("%a", str(idx))
            task_stderr = stderr_log.replace("%A", parent_id).replace("%a", str(idx))

            tracker_records.append({
                "job_id": child_job_id,
                "job_name": job_name,
                "submitted_at": datetime.now(timezone.utc).isoformat(),
                "status": "SUBMITTED",
                "partition": partition,
                "gpus": gpus,
                "time_limit": time_limit,
                **task["command"].record(),
                **({"dependency": dependency} if dependency else {}),
                "script_file": str(script_file),
                "stdout_log": task_stdout,
                "stderr_log": task_stderr,
                "output_dir": str(out_dir),
                "parent_job_id": parent_id,
                "array_task_id": idx,
                "job_dir": task["job_dir"],
                "node_id": task["node_id"],
            })

            if task["batch_node_ids"]:
                _jd, _nid, intent_id, prior_status = submission_intents[idx]
                stamp_err = _stamp_slurm_on_node(
                    task["job_dir"],
                    task["node_id"],
                    child_job_id,
                    script_file=str(script_file),
                    stdout_log=task_stdout,
                    stderr_log=task_stderr,
                    array_task_id=idx,
                    parent_job_id=parent_id,
                    submission_intent_id=intent_id,
                )
                if stamp_err:
                    result["errors"].append(stamp_err)
                    rollback_warning = _try_scancel_submitted_job(parent_id, timeout)
                    if rollback_warning:
                        result["warnings"].append(rollback_warning)
                    for (
                        stamped_jd,
                        stamped_nid,
                        stamped_job_id,
                        stamped_prior_status,
                    ) in reversed(stamped_nodes):
                        node_rollback_warning = _rollback_slurm_stamp_on_node(
                            stamped_jd,
                            stamped_nid,
                            stamped_job_id,
                            stamped_prior_status,
                        )
                        if node_rollback_warning:
                            result["warnings"].append(node_rollback_warning)
                    return result
                stamped_nodes.append((
                    task["job_dir"],
                    task["node_id"],
                    child_job_id,
                    prior_status,
                ))

            result["tasks"].append({
                "array_task_id": idx,
                "slurm_job_id": child_job_id,
                "job_dir": task["job_dir"],
                "node_id": task["node_id"],
                "stdout_log": task_stdout,
                "stderr_log": task_stderr,
            })

        for tracker_record in tracker_records:
            result["warnings"].extend(_append_job_record(tracker_record) or [])

        # Save parent metadata (useful for check_job_log fallbacks)
        meta_path = out_dir / "job_metadata.json"
        try:
            meta_path.write_text(json.dumps({
                "parent_job_id": parent_id,
                "job_name": job_name,
                "script_file": str(script_file),
                "partition": partition,
                "gpus": gpus,
                "time_limit": time_limit,
                "array_spec": array_spec,
                "tasks": result["tasks"],
            }, indent=2))
        except OSError as e:
            result["warnings"].append(f"Could not save array metadata: {e}")

        result["success"] = True
    finally:
        if not result["success"] and (result.get("parent_job_id") or result.get("code") == "slurm_submit_failed"):
            for jd, nid, intent_id, _prior_status in submission_intents:
                _clear_slurm_submission_intent(
                    jd, nid, intent_id, submitted_job_id=result.get("parent_job_id"),
                )

    return result


def _array_composition_error(external, dag, mps):
    """Report original slots, before splitting would change task IDs and dependencies."""
    message = "MPS requires verified CUDA stages." if mps else "External and DAG tasks need separate arrays."
    error = create_validation_error(
        "tasks", message, code="mps_task_requires_cuda_platform" if mps else "script_arguments_invalid",
        context_extra={"issue": "external_mps" if mps else "mixed_array",
                       "external_indices": external, "dag_indices": dag})
    action = f"Submit external slots {external} separately with submit_array_job and explicit resources."
    if dag:
        target = "submit_mps_job preserving batch_node_ids order" if mps else "a separate submit_array_job"
        action += (f" Keep DAG slots {dag} in {target} with the original job_dir, node_id and command. "
                   "Map each original index to its new zero-based slot and preserve dependencies "
                   "by updating array IDs and task references. Do not resubmit if an index-based "
                   "dependency cannot be preserved.")
    error["next_action"] = action
    return error


def _task_forms(tasks, mps):
    """Classify the whole array before inspecting any path, command or node."""
    external, dag = [], []
    for idx, task in enumerate(tasks):
        field = f"tasks[{idx}]"
        if "external" in task:
            if task.keys() & {"job_dir", "node_id", "batch_node_ids", "command"}:
                return False, _authority_error(field)
            if len(task) != 1:
                return False, _external_error(field, "The task must contain only its external object.")
            external.append(idx)
        elif all(task.get(key) for key in ("job_dir", "node_id", "command")):
            dag.append(idx)
        else:
            error = create_validation_error(
                field, "Incomplete task definition.", code="script_arguments_invalid",
                context_extra={"issue": "invalid_task"})
            error["next_action"] = (f"Restore {field} in its original form. A DAG task needs job_dir, "
                                    "node_id and command. An independent task needs its external object.")
            return False, error
    if external and (dag or mps):
        return False, _array_composition_error(external, dag, mps)
    return bool(external), None


def normalize_tasks(tasks, result, allow_container_command, *, mps=False):
    """Own one snapshot of every task, from validation to registration."""
    if not isinstance(tasks, list) or not tasks:
        return [], create_validation_error("tasks", "tasks must be a non-empty list",
                                           expected="list of task objects")
    tasks = [dict(t) if isinstance(t, dict) else {} for t in tasks]
    external, error = _task_forms(tasks, mps)
    if error:
        return [], error
    normalized = []
    if external:
        for idx, task in enumerate(tasks):
            try:
                command = external_execution(task["external"])
            except ValueError as exc:
                return [], _external_error(f"tasks[{idx}].external", str(exc))
            normalized.append(dict(command=command, job_dir=None, node_id=None, batch_node_ids=[]))
        return normalized, None
    for idx, task in enumerate(tasks):
        node = task["node_id"]
        members = task.get("batch_node_ids", [node]) if mps else [node]
        if (not isinstance(members, list) or not members or members[0] != node
                or not all(isinstance(n, str) and n and Path(n).name == n and n != ".." for n in members)
                or len(set(members)) != len(members)):
            return [], create_validation_error(
                f"tasks[{idx}].batch_node_ids", "Pass unique segment IDs starting with this task's node_id.",
                code="rounds_batch_invalid")
        if not isinstance(task["job_dir"], (str, Path)) or "\0" in str(task["job_dir"]):
            return [], create_validation_error(f"tasks[{idx}].job_dir", "Pass a job directory.",
                                               code="script_arguments_invalid")
        normalized.append(dict(job_dir=str(Path(task["job_dir"]).resolve()), node_id=node,
                               command=task["command"], batch_node_ids=list(members)))
    for idx, task in enumerate(normalized):
        task["command"], error, warning = _payload(
            f"tasks[{idx}].command", task["command"], allow_container_command=allow_container_command)
        if error:
            return [], task_advice(error, f"tasks[{idx}].command", task["batch_node_ids"], mps=mps)
        if warning:
            result["message"] = f"tasks[{idx}].command: {warning}"
            result["warnings"].append(result["message"])
    return normalized, None


def preflight_tasks(tasks: list[dict], result: dict, *, time_limit: Optional[str],
                    dependency: Optional[str], mps: bool = False
                    ) -> tuple[Optional[dict], bool]:
    """Per-task pre-sbatch checks of an array or MPS submission; the refusal
    of the first task that fails (its message prefixed ``tasks[i]: ``), or
    None, and whether any effective command requests a GPU. On success ``result`` carries each task's ``condition_preflight``
    and, when a queued parent's job was missing from ``dependency``, the
    widened ``dependency`` (one spec holds the whole job)."""
    from mdclaw.slurm.dependency import dependency_preflight, unsatisfiable_without_node, with_parent_jobs
    from mdclaw.slurm.preflight import task_preflight
    from mdclaw.slurm.script_check import find_placeholders, placeholder_error

    if dependency and find_placeholders(dependency):
        return placeholder_error("dependency", find_placeholders(dependency)), False
    requests_gpu = False
    by_dag: dict[str, dict[str, int]] = {}
    views = {}
    for idx, task in enumerate(tasks):
        jd = task["job_dir"]
        nid = task["node_id"]
        members = task["batch_node_ids"]
        for member in members:
            node_error = _validate_node_ready_for_slurm_submit(str(jd), member)
            if node_error:
                node_error["message"] = f"tasks[{idx}]: {node_error.get('message', '')}"
                return node_error, False
            if by_dag.setdefault(str(jd), {}).setdefault(member, idx) != idx:
                return create_validation_error(
                    f"tasks[{idx}]", "A node cannot occupy multiple task slots in the same submission.",
                    hints=["Give each task a distinct node and keep each batch member in one slot."],
                    code="script_arguments_invalid"), False
        preflight = task_preflight(task["command"], jd, nid, time_limit=time_limit, views=views,
                                   mps_members=members if mps else None,
                                   field_name=f"tasks[{idx}].command")
        if preflight["condition_preflight"] is not None:
            result.setdefault("condition_preflight", []).append(
                {"task_index": idx, **preflight["condition_preflight"]})
        if preflight["error"]:
            error = dict(preflight["error"])
            error["message"] = f"tasks[{idx}]: {error.get('message') or ''}"
            return error, False
        task["command"] = preflight["execution"]
        requests_gpu |= preflight["requests_gpu"]
        result["warnings"].extend(f"tasks[{idx}]: {w}" for w in preflight["warnings"])

    # sbatch receives one condition. Resolve node identities within each
    # DAG, checking the original condition against all of its members.
    if not by_dag and dependency:
        error = unsatisfiable_without_node(dependency)
        if error:
            return error, False
    state_cache: dict = {}
    added: list[dict] = []
    for job_dir, indices in by_dag.items():
        leader = next(iter(indices))
        dep = dependency_preflight(job_dir, leader, dependency, state_cache=state_cache,
                                   members=list(indices), task_indices=indices, array=not mps, views=views)
        if dep["error"]:
            error = dep["error"]
            prefix = "Shared dependency"
            if "task_index" in dep:
                idx = dep["task_index"]
                prefix = f"tasks[{idx}]"
                task_advice(error, prefix, tasks[idx]["batch_node_ids"], mps=mps)
            error["message"] = f"{prefix}: {error.get('message') or ''}"
            return error, False
        result["warnings"].extend(dep["warnings"])
        added.extend(dep["added"])
    if added:
        dependency = with_parent_jobs(dependency, added)
        result["dependency_added"] = added
    if dependency:
        result["dependency"] = dependency
    return None, requests_gpu


def _task_path_advice(tasks, idx, error, mps, field="command"):
    task = tasks[idx]
    if not task["batch_node_ids"]:
        error["next_action"] = f"submit_array_job tasks[{idx}].external: " + error["next_action"]
        return error
    return task_advice(error, f"tasks[{idx}].{field}", task["batch_node_ids"], mps=mps)


def tasks_path_error(tasks: list[dict], out_dir: Path, *, mps=False, host=True) -> Optional[dict]:
    """``submission_path_not_shared`` for the first task path a compute node
    cannot see (output directory, working directory, job directories and
    the commands' path arguments)."""
    from mdclaw.slurm.paths import check_paths

    owners = {}
    for idx, task in enumerate(tasks):
        for item in submission_paths(task["command"], out_dir, [task["job_dir"]], host=host):
            owners.setdefault(item, idx)

    def advise(item, error):
        role = item[0]
        if role in {"output_dir", "working directory"}:
            return error
        idx = owners[item]
        field = "job_dir" if role == "job_dir" else "command"
        return _task_path_advice(tasks, idx, error, mps, field)

    return check_paths(owners, on_error=advise)


def tasks_bind_error(tasks, container, warnings, *, mps=False, out_dir=None):
    """Keep shared container settings separate from command-specific binds."""
    def advise(idx, error):
        return _task_path_advice(tasks, idx, error, mps)

    return container_bind_error([(t["command"], t["job_dir"] or str(out_dir)) for t in tasks], container, warnings,
                                on_command_error=advise)
