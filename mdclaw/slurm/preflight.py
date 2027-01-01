"""Bounded, read-only checks of DAG nodes and literal CLI invocations
before ``sbatch``.

No shell evaluation or input resolution: queued parents need not exist yet.
Conditions that depend on a parent that has not run are left to the runtime
guard. ``submission_preflight`` runs every check a submitted task gets: the
node's place in the DAG, the script's arguments (``script_check``), the
declared conditions (``condition_check``) and the Slurm dependency on the
parents' jobs (``dependency``).
"""

import inspect
import json
import math
import sys
from pathlib import Path


def _node_type(job_dir, node_id):
    try:
        node = json.loads((Path(job_dir) / "nodes" / node_id / "node.json").read_text())
    except (OSError, ValueError):
        return None
    return node.get("node_type") or node.get("type")


def node_structure_preflight(script, job_dir, node_id, node, index):
    """The structural half of the run-time execution-context check, before
    sbatch: the literal command's tool runs on this node's stage, and every
    declared parent is of a type the stage accepts and has not failed.

    Pending, queued and running parents pass: a chain is submitted with
    Slurm dependencies before its parents ran. A job directory without a
    progress index (a bare repair directory) is not judged, and conditions
    stay with ``production_preflight`` and the run-time guard. Until
    2026-09-28 a prod node under a topo passed submit_job and was refused
    only inside the job, after the agent had left (004_membrane_5zkb r3 of
    campaign v4).

    Returns None when nothing blocks, else the ``node_execution_context_invalid``
    result the run-time guard would have given.
    """
    from mdclaw.node.constants import _ALLOWED_PARENT_TYPES
    from mdclaw.node.lifecycle import _context_fix
    from mdclaw.node.snapshot import dag_snapshot

    node_type = node.get("node_type") or node.get("type")
    if node_type not in _ALLOWED_PARENT_TYPES:
        return None

    errors: list[str] = []
    blocking_codes: list[str] = []
    blockers: list[tuple] = []

    def add_error(code, message):
        errors.append(message)
        if code not in blocking_codes:
            blocking_codes.append(code)

    expected_node_type = node_type
    for stage in script.resource_commands:
        tool_type = (stage.info or {}).get("node_type")
        if tool_type and tool_type != node_type:
            expected_node_type = tool_type
            add_error("node_type_mismatch",
                      f"{stage.tool} runs on {tool_type} nodes; '{node_id}' is a {node_type} node")
    allowed = _ALLOWED_PARENT_TYPES[node_type]
    for parent_id in node.get("parent_node_ids") or node.get("parents") or []:
        entry = index.get(parent_id)
        if entry is None:
            add_error("parent_missing_from_progress",
                      f"Parent node '{parent_id}' is missing from progress.json")
            continue
        parent_type = entry.get("type")
        if parent_type not in allowed:
            add_error("parent_type_invalid",
                      f"Node '{node_id}' cannot run with parent '{parent_id}' of type "
                      f"'{parent_type}'; expected one of {sorted(allowed)}")
        if entry.get("status") == "failed":
            blockers.append(("parent", parent_id, "failed", parent_type))
            add_error("parent_not_completed",
                      f"Parent node '{parent_id}' failed, so '{node_id}' can never start")
    for dep_id in node.get("dependency_node_ids") or []:
        entry = index.get(dep_id)
        if entry is None:
            add_error("dependency_missing_from_progress",
                      f"Dependency node '{dep_id}' is missing from progress.json")
        elif entry.get("status") == "failed":
            blockers.append(("dependency", dep_id, "failed", entry.get("type")))
            add_error("dependency_not_completed",
                      f"Dependency node '{dep_id}' failed, so '{node_id}' can never start")
    if not errors:
        return None
    next_action, hints = _context_fix(
        str(job_dir), node_id, node, expected_node_type, blocking_codes, blockers, index,
    )
    return {
        "success": False,
        "code": "node_execution_context_invalid",
        "message": errors[0],
        "errors": errors,
        "warnings": [],
        "blocking_codes": blocking_codes,
        "hints": hints,
        "next_action": next_action,
        "blocking_nodes": [
            {"role": role, "node_id": nid, "status": status, "type": ntype}
            for role, nid, status, ntype in blockers
        ],
        "dag": dag_snapshot(index),
    }


def _platform_family(name):
    text = str(name or "auto").lower()
    if text in {"cpu", "reference"}:
        return "cpu"
    if text == "auto":
        return None  # whichever is fastest here: matches either family
    return "gpu"


def _hms(seconds):
    hours, rest = divmod(int(round(max(0.0, seconds))), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def production_time_budget(job_dir, node_id, simulation_time_ns, platform, time_limit):
    """Will ``simulation_time_ns`` of this node fit in a job of ``time_limit``?

    Sized from the throughput (``metadata.ns_per_day``) the node's completed
    eq or prod parent measured on the same platform family, plus that
    parent's setup overhead (its wall time minus integration time, at least
    120 s) and the margin run_production keeps before the deadline. None
    when no completed parent measured a rate (a chain submitted before its
    parents ran) or the platform families differ: nothing is guessed from
    the system size.
    """
    return _worker_budget({node_id: _production_cost(job_dir, node_id, simulation_time_ns, platform)}, time_limit)


def _production_cost(job_dir, node_id, simulation_time_ns, platform):
    """Measured cost of one production call, independent of the allocation."""
    from mdclaw.node.io import _read_node_json

    node = _read_node_json(job_dir, node_id) or {}
    for parent_id in node.get("parent_node_ids") or node.get("parents") or []:
        parent = _read_node_json(job_dir, parent_id) or {}
        meta = parent.get("metadata") or {}
        if ((parent.get("node_type") or parent.get("type")) not in {"eq", "prod"}
                or parent.get("status") != "completed"):
            continue
        rate = meta.get("ns_per_day")
        if not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
            continue
        family, parent_family = _platform_family(platform), _platform_family(meta.get("platform"))
        if family and parent_family and family != parent_family:
            return None
        overhead = 120.0
        if (isinstance(meta.get("wall_seconds"), (int, float))
                and isinstance(meta.get("md_seconds"), (int, float))):
            overhead = max(overhead, float(meta["wall_seconds"]) - float(meta["md_seconds"]))
        md_seconds = float(simulation_time_ns) / float(rate) * 86400.0
        return dict(ancestor_node_id=parent_id, ns_per_day=float(rate), platform=meta.get("platform"),
                    simulation_time_ns=float(simulation_time_ns), estimated_md_seconds=md_seconds,
                    setup_seconds=overhead)
    return None


def _worker_budget(costs, time_limit):
    """Segments within a worker are serial. Other workers run concurrently."""
    from mdclaw.simulation.deadline import MARGIN_SECONDS
    from mdclaw.slurm.config import _slurm_time_seconds

    known = [cost for cost in costs.values() if cost is not None]
    if not known:
        return None
    try:
        limit = float(_slurm_time_seconds(str(time_limit)))
    except ValueError:
        return None
    seconds = sum(c["estimated_md_seconds"] for c in known)
    setup = sum(c["setup_seconds"] for c in known)
    usable = limit - MARGIN_SECONDS - setup
    # Never extrapolate one member's measured rate to an unmeasured sibling.
    budget = known[0].copy() if len(costs) == 1 else {"member_costs": costs}
    if len(costs) == 1:
        n = math.ceil(seconds / usable) if usable > 0 else None
        budget.update(segments=n, segment_ns=round(budget["simulation_time_ns"] / n, 3) if n else None)
    budget.update(estimated_md_seconds=round(seconds, 1), setup_seconds=round(setup, 1),
                  estimated_seconds=round(seconds + setup, 1), time_limit_seconds=limit,
                  usable_seconds=round(usable, 1), exceeds_time_limit=seconds > usable)
    return budget


def _time_budget_refusal(budget, node, job_dir, node_id, time_limit):
    """The ``production_exceeds_time_limit`` result: how long the run needs,
    what the limit leaves, and the two ways out (015_antibody_1ahw r2 of
    campaign v4 put 3 ns into a 20-minute job and lost it at the limit)."""
    from mdclaw.simulation.deadline import MARGIN_SECONDS
    from mdclaw.slurm.condition_check import scheme_recovery

    longer = budget["recommended_time_limit"] = _hms(math.ceil(budget["estimated_seconds"] * 1.25 + MARGIN_SECONDS))
    recovery = scheme_recovery(node, job_dir, node_id, time_limit=longer)
    if "member_costs" in budget:
        work = "Serial production in this worker (members with measured rates)"
    else:
        t = budget["simulation_time_ns"]
        work = (f"run_production --simulation-time-ns {t:g} at {budget['ns_per_day']:g} ns/day "
                f"measured by {budget['ancestor_node_id']} on {budget['platform']}")
    message = (f"{work} needs about {_hms(budget['estimated_seconds'])} including "
               f"{budget['setup_seconds']:.0f} s of setup. The limit {time_limit} leaves "
               f"{_hms(budget['time_limit_seconds'] - MARGIN_SECONDS)}. ")
    if recovery:
        message += recovery
        next_action = recovery
    elif budget.get("segments"):
        message += (
            f"Split it into {budget['segments']} prod nodes of {budget['segment_ns']:g} ns: this node "
            f"with --simulation-time-ns {budget['segment_ns']:g}, the rest created with "
            f"--continue-from; or submit with --time-limit {longer}."
        )
        next_action = (
            f"Resubmit this node with --simulation-time-ns {budget['segment_ns']:g} in the stage arguments, "
            f"or the same submission with --time-limit {longer}"
        )
    else:
        message += f"Submit with --time-limit {longer}."
        next_action = f"Resubmit the same submission with --time-limit {longer}"
    hints = [] if recovery else ["run_production also stops before the job's deadline on its own and reports the "
                                 "remaining length, but a job sized for the run wastes nothing."]
    declared = (node.get("conditions") or {}).get("simulation_time_ns")
    if not recovery and declared is not None:
        hints.append(
            f"The node declares simulation_time_ns={declared!r}; a shorter run needs a prod node "
            "declaring the shorter length (create it under the same parent and abandon this one "
            "with update_workflow_state --abandon)."
        )
    return {"status": "failed", "success": False, "code": "production_exceeds_time_limit",
            "message": message, "errors": [message], "warnings": [], "hints": hints,
            "next_action": next_action, "time_budget": budget}


def _production_report(check, job_dir, node_id, time_limit):
    """The condition report of a parsed run_production command, with the
    time budget when ``time_limit`` is known."""
    from mdclaw.slurm.condition_check import condition_report

    duration = check.values.get("simulation_time_ns")
    # Integration converts ns to fs. A finite input can overflow that conversion.
    if not isinstance(duration, (int, float)) or not 0 < duration <= sys.float_info.max / 1_000_000:
        from mdclaw._common import create_validation_error

        error = create_validation_error("simulation_time_ns", "Expected a positive finite duration.",
                                        code="script_arguments_invalid")
        error["next_action"] = "Set simulation_time_ns to a positive duration that stays finite in femtoseconds."
        return {**error, "status": "failed"}
    report = condition_report(check, job_dir, node_id)
    if report.get("status") != "checked" or not time_limit:
        return report
    return _with_budget(report, {node_id: check}, job_dir, time_limit)


def _with_budget(report, calls, job_dir, time_limit):
    costs = {nid: _production_cost(job_dir, nid, c.values["simulation_time_ns"], c.values.get("platform"))
             for nid, c in calls.items()}
    budget = _worker_budget(costs, time_limit)
    if budget:
        report["time_budget"] = budget
        if budget["exceeds_time_limit"]:
            node_id = next(iter(calls))
            node = json.loads((Path(job_dir) / "nodes" / node_id / "node.json").read_text())
            return {**report, **_time_budget_refusal(budget, node, job_dir, node_id, time_limit)}
    return report


def production_preflight(command, job_dir, node_id, time_limit=None):
    """Cross-check a literal ``run_production`` command against the node's
    declared conditions before it is submitted, and, given the job's
    ``time_limit``, against the throughput its parent measured.

    ``status``: ``checked`` (validated), ``failed`` (a mismatch, a
    production command the CLI would refuse -- ``script_arguments_invalid``
    with argparse's own message and the corrected command -- or a run that
    does not fit the time limit: ``production_exceeds_time_limit`` with
    ``time_budget``), ``skipped`` (an opaque command on a ``prod`` node --
    shell constructs, wrapper scripts -- so the runtime guard is the only
    check) or ``not_applicable`` (the node is not a ``prod`` node, or the
    literal command runs another tool).
    """
    from mdclaw.slurm.script_check import check_script, script_lines

    node_type = _node_type(job_dir, node_id)
    if node_type and node_type != "prod":
        return {"status": "not_applicable",
                "reason": f"{node_type} node: production conditions do not apply"}
    report = {"status": "skipped", "reason": "not a literal production CLI command"}
    script = check_script(command, job_dir=job_dir, node_id=node_id)
    if len(script_lines(command)) != 1 or len(script.commands) != 1 or script.shell_commands:
        return report
    check = script.commands[0]
    if check.informational or check.tool != "run_production":
        return {"status": "not_applicable", "reason": "not an executable production command"}
    if script.error:
        return {**script.error, "status": "failed"}
    return _production_report(check, job_dir, node_id, time_limit)


def _same_node(check, job_dir, node_id) -> bool:
    if not (job_dir and node_id and check.target_job_dir and check.target_node_id):
        return False
    try:
        return (Path(check.target_job_dir).resolve() == Path(job_dir).resolve()
                and check.target_node_id == node_id)
    except OSError:
        return False


def stage_condition_preflight(script, job_dir, node_id, time_limit=None) -> dict:
    """The declared-condition report for the stage-tool command(s) of a
    checked script that run this node (``script`` is a ``ScriptCheck``)."""
    from mdclaw.slurm.condition_check import condition_report

    node_type = _node_type(job_dir, node_id)
    targeted = [c for c in script.resource_commands if c.tool and c.info and c.info.get("requires_node") and not c.informational
                and _same_node(c, job_dir, node_id)]
    if not targeted:
        if node_type == "prod":
            return {"status": "skipped", "reason": "not a literal production CLI command"}
        return {"status": "not_applicable",
                "reason": "no literal stage-tool command for this node in the script"}
    report: dict = {}
    for check in targeted:
        if check.tool == "run_production":
            report = _production_report(check, job_dir, node_id, time_limit)
        else:
            report = condition_report(check, job_dir, node_id)
        report.setdefault("tool", check.tool)
        if report.get("status") == "failed":
            return report
    return report


def multi_gpu_preflight(script):
    """``multi_gpu_device_index`` for a stage-tool command of the script that
    splits one run across GPUs (``--device-index 0,1,2,3``), refused at
    submission rather than inside the job (the run-time guard is
    ``run_guard.md_preflight``)."""
    import shlex

    from mdclaw.simulation.run_guard import (
        ALLOW_MULTI_GPU_ENV,
        MULTI_GPU_REASON,
        device_indices,
        multi_gpu_allowed,
    )

    if multi_gpu_allowed():
        return None
    for check in script.resource_commands:
        if "device_index" not in check.values:
            continue
        value = (check.values or {}).get("device_index")
        devices = device_indices(value)
        if len(devices) < 2:
            continue
        fixed = (check.rewrite_parameters({"device_index": "0"}, remove=set())
                 if check.tool == "run_rounds" else check.rewrite_parameters({}, remove={"device_index"}))
        fixed_command = check.literal_rewrite(fixed)
        if not fixed_command:
            action = ("Keep the original launcher and target. Set --device-index 0 or set "
                      "device_index to 0 in the effective --json-input object and resubmit the same task.")
        else:
            action = f"Resubmit with --gpus 1 and a single-device stage command: --script {shlex.quote(fixed_command)}"
        message = (f"{check.tool} --device-index {value} splits one run across {len(devices)} GPUs; "
                   f"{MULTI_GPU_REASON}.")
        return {"status": "failed", "success": False, "code": "multi_gpu_device_index",
                "message": message, "errors": [message], "warnings": [],
                "hints": ["Ask for one GPU per run (--gpus 1); run independent replicas as separate "
                          "nodes to use more GPUs.", f"{ALLOW_MULTI_GPU_ENV}=1 overrides this check."],
                "next_action": action, **({"corrected_command": fixed_command} if fixed_command else {}),
                "device_index": value}
    return None


def _mps_preflight(script, job_dir, members, field_name):
    """Validate the exact allocation before reserving any of its nodes."""
    from mdclaw._common import create_validation_error
    from mdclaw.slurm.execution import PayloadKind

    commands = script.resource_commands
    batches = [c for c in commands if c.tool == "run_segment_batch"]
    if batches or len(members) > 1:
        if (len(batches) != 1 or len(commands) != 1 or script.shell_commands or script.unresolved_shell
                or not batches[0].target_job_dir
                or Path(batches[0].target_job_dir).resolve() != Path(job_dir).resolve()
                or batches[0].values.get("node_ids") != members):
            return create_validation_error(
                field_name, "The batch command must target the reserved job directory and ordered segments.",
                expected=f"run_segment_batch for {job_dir} with --node-ids {' '.join(members)}",
                hints=["Use the same ordered list for --node-ids and batch_node_ids."],
                code="rounds_batch_invalid")
    if script.kind is PayloadKind.EXTERNAL:
        error = create_validation_error(
            field_name, "An external command cannot establish a CUDA stage for MPS.",
            code="mps_task_requires_cuda_platform")
        error["next_action"] = (
            "Use submit_array_job for external tasks with the same node mapping and explicit resources. "
            "An application's own platform flag cannot establish an MPS stage.")
        return error
    if (len(commands) != 1 or script.platforms != {"cuda"}
            or (not batches and not commands[0].info.get("requires_node"))
            or any(c.info.get("requires_node") and not _same_node(c, job_dir, members[0])
                   for c in script.shell_commands)):
        error = create_validation_error(
            field_name, "NVIDIA MPS requires an explicit CUDA platform for every simulation.",
            expected="CUDA in the effective tool arguments",
            hints=["Set platform to CUDA in --json-input or pass --platform CUDA without JSON.",
                   "Use submit_job or submit_array_job for CPU, OpenCL or auto."],
            code="mps_task_requires_cuda_platform")
        error["next_action"] = ("Specify one simulation stage for this node with effective platform CUDA. "
                                "Use --platform CUDA or set platform in the complete --json-input object.")
        return error
    return None


def _batch_stages(batch, job_dir, members, nodes):
    """Project the worker's direct Python calls, not another CLI."""
    from mdclaw.rounds.batch import _batch_temperatures, segment_kwargs, segment_metadata, stage_parameters
    from mdclaw.slurm.script_check import CommandCheck, tool_registry

    values = batch.values
    stage = values["stage_tool"]
    args = values["stage_args"] if values["stage_args"] is not None else {}
    info = tool_registry().get(stage) if isinstance(stage, str) else None
    if not info or info.get("node_type") != "prod" or not isinstance(args, dict):
        raise ValueError("Expected a production stage and a stage_args object")
    fn = info["fn"]
    if len(nodes) != len(members):
        raise ValueError("Batch membership requires a complete job index")
    metadata = {nid: segment_metadata(nid, node) for nid, node in zip(members, nodes)}
    args = stage_parameters(fn, args)
    temps = _batch_temperatures(job_dir, metadata, stage, fn, args.get("temperature_kelvin"))
    calls = []
    for nid, meta in metadata.items():
        kwargs = segment_kwargs(job_dir, nid, meta, args, temps, values["platform"], values["device_index"])
        bound = inspect.signature(fn).bind(**kwargs)
        bound.apply_defaults()
        calls.append(CommandCheck("", batch.prefix, [], tool=stage, info=info, values=bound.arguments,
                                  explicit=set(kwargs), target_job_dir=job_dir, target_node_id=nid))
    return calls


def submission_preflight(command, job_dir=None, node_id=None, *, time_limit=None, dependency=None,
                         mps_members=None, gpu_allocated=False,
                         state_cache=None, script_file=None, field_name="script") -> dict:
    """Every pre-sbatch check of one submitted task.

    Returns ``{"error", "condition_preflight", "warnings", "dependency",
    "dependency_added", "requests_gpu"}``: ``error`` is the refusal (None when the task may be
    submitted); ``dependency`` the spec the job must carry (the caller's,
    plus ``afterok`` on a queued parent's job it left out).
    """
    from mdclaw.slurm.dependency import dependency_preflight

    views = {}
    out = task_preflight(command, job_dir, node_id, views=views, time_limit=time_limit, mps_members=mps_members,
                         script_file=script_file, field_name=field_name)
    out.update(dependency=dependency, dependency_added=[])
    if out["error"] or not (job_dir and node_id):
        return out
    dep = dependency_preflight(job_dir, node_id, dependency, state_cache=state_cache, members=mps_members, views=views)
    if dep["error"]:
        out["error"] = dep["error"]
        return out
    out["dependency"] = dep["dependency"]
    out["dependency_added"] = dep["added"]
    out["warnings"].extend(dep["warnings"])
    return out


def task_advice(error, field, members, *, mps):
    """Attach the actual retry destination to a task-local refusal."""
    submitter = "submit_mps_job" if mps else "submit_array_job"
    action = error.get("next_action") or error.get("message", "")
    error["next_action"] = f"{submitter} {field} (original nodes in order: {', '.join(members)}). {action}"
    return error


def task_preflight(command, job_dir, node_id, *, views=None, time_limit=None, mps_members=None,
                   gpu_allocated=False, script_file=None, field_name="script") -> dict:
    """Check one command and its members before validating the shared dependency."""
    from mdclaw.slurm.execution import Execution
    from mdclaw.slurm.script_check import ManualScript

    if isinstance(command, Execution) and command.external_argv:
        if job_dir is not None or node_id is not None or mps_members is not None:
            raise ValueError("External execution cannot be attached to a DAG")
        return dict(error=None, condition_preflight=None, warnings=[], requests_gpu=False, execution=command)
    if isinstance(command, str):
        command = ManualScript(command)
    out = _check_task(command, job_dir, node_id, views, time_limit, mps_members, script_file, field_name)
    error = out["error"]
    if error:
        # The condition report and the top-level refusal share this object.
        # Render the retry at the boundary that knows the actual submitter.
        task = mps_members is not None or field_name.startswith("tasks[")
        action = error.get("next_action") or error.get("message", "")
        if error.get("corrected_command"):
            whole = (not isinstance(command, ManualScript) or
                     (len(command.calls) == 1 and command.calls[0][0] == command.text.strip()))
            if not whole or script_file:
                where = f"the file {script_file}" if script_file else "the original payload"
                action = (f"In {where}, use corrected_command to edit only the affected invocation "
                          f"({error['corrected_command']}). "
                          "Keep the surrounding script, launcher, assignments and redirections.")
            elif task:
                action = "Replace only this command with corrected_command."
        error["next_action"] = action
        if task:
            field = field_name if field_name.startswith("tasks[") else "tasks[i].command"
            task_advice(error, field, mps_members or [node_id or "the original node"], mps=mps_members is not None)
    return out


def _check_task(command, job_dir, node_id, views, time_limit, mps_members, script_file, field_name):
    from mdclaw.slurm.dependency import submission_view
    from mdclaw._common import create_validation_error
    from mdclaw.rounds.scheme import RoundsError
    from mdclaw.slurm.paths import execution_source
    from mdclaw.slurm.script_check import check_script

    out = {"error": None, "condition_preflight": None, "warnings": []}
    linked = bool(job_dir and node_id)
    members = mps_members or [node_id]
    script = check_script(command, job_dir=job_dir if linked else None, node_id=node_id if linked else None,
                          field_name=field_name, script_file=script_file)
    if script.unresolved_shell and not script.error:
        out["requests_gpu"] = None
        out["error"] = create_validation_error(
            field_name, "Cannot verify the submitted command. " + script.reason,
            code="script_arguments_invalid")
        action = ("Specify a fixed executable and literal launcher options. Quote single argument values. "
                  "Move complex external processing into a separate script and invoke it by path.")
        if command.cli_context:
            action += (" For an intended mdclaw stage, call it directly with --job-dir and --node-id "
                       "before the tool and literal arguments or one complete --json-input object. "
                       "Keep conditional or inactive stages out of this submission.")
        else:
            example = '{"executable":"./solver","argv":["input file"],"paths":["input file"]}'
            if field_name.startswith("tasks[") or mps_members:
                slot = field_name.partition(".")[0] if field_name.startswith("tasks[") else "tasks[i]"
                alternative = (f"a separate submit_array_job with external entries only, e.g. "
                               f"{slot}.external={example} if keeping the original order. "
                               "Renumber tasks from zero when extracting a subset")
            else:
                alternative = f"submit_job --external '{example}'"
            action += (f" For an independent external workload, use {alternative}. "
                       "Supply literal values (no variable or glob expansion) and Slurm resources. "
                       "Omit DAG fields and shell text. Submit workflow stages directly with their job and node.")
        out["error"]["next_action"] = action
        return out
    if linked:
        index, nodes, out["error"] = submission_view(job_dir, members, views)
        if out["error"]:
            return out
        for member, node in zip(members, nodes):
            out["error"] = node_structure_preflight(script, job_dir, member, node, index)
            if out["error"]:
                return out
    if script.error:
        out["error"] = script.error
        return out
    for call in script.resource_commands:
        if call.tool == "run_rounds" and call.values.get("executor") == "local":
            from mdclaw.rounds.driver import local_resources
            from mdclaw.rounds.scheme import read_scheme

            values = call.values
            try:
                scheme = read_scheme(values["job_dir"], values["scheme_id"])
                values.update(local_resources(scheme, values["platform"], values["device_index"]))
            except (RoundsError, TypeError, ValueError) as exc:
                out["error"] = create_validation_error(
                    field_name, f"Cannot resolve local round resources: {exc}", code="script_arguments_invalid")
                out["error"]["next_action"] = (
                    "Check the job and scheme with inspect_rounds. Use a valid scheme with stage_args "
                    "recorded as a JSON object before resubmitting run_rounds.")
                break
    out["requests_gpu"] = None if out["error"] else bool(script.platforms & {"cuda", "opencl"})
    batches = [c for c in script.resource_commands if c.tool == "run_segment_batch"]
    if batches and (not linked or mps_members is None):
        out["error"] = create_validation_error(
            field_name, "An ordered segment grant requires submit_mps_job and batch_node_ids.",
            code="rounds_batch_invalid")
        return out
    if mps_members is not None and not out["error"]:
        out["error"] = _mps_preflight(script, job_dir, mps_members, field_name)
        if out["error"]:
            return out
    # Explicitly split devices remain invalid even if the scheme is missing.
    out["error"] = multi_gpu_preflight(script) or out["error"]
    if out["error"]:
        return out
    stages = None
    if batches and linked:
        try:
            stages = _batch_stages(batches[0], job_dir, members, nodes)
        except (RoundsError, TypeError, ValueError) as exc:
            out["error"] = create_validation_error(
                field_name, f"Cannot resolve the batch stage: {exc}", code="rounds_batch_invalid")
            return out
    out["execution"] = execution_source(command, script.all_commands + (stages or []))
    if not linked:
        return out
    report = _task_conditions(script, stages, job_dir, members, time_limit)
    out["condition_preflight"] = report
    if report.get("status") == "failed":
        out["error"] = report
    elif report.get("status") == "skipped":
        out["warnings"].append("Production condition preflight skipped: " + report["reason"]
                               + "; runtime validation remains required.")
    return out


def _task_conditions(script, stages, job_dir, members, time_limit):
    """One condition check per member, one wall-time budget per worker."""
    from mdclaw.slurm.script_check import ScriptCheck

    if not stages:
        return stage_condition_preflight(script, job_dir, members[0], time_limit)
    calls = dict(zip(members, stages))
    reports = {}
    for member, stage in calls.items():
        report = stage_condition_preflight(ScriptCheck([stage]), job_dir, member)
        if report.get("status") == "failed":
            return report
        reports[member] = report
    status = next((r["status"] for r in reports.values() if r["status"] != "checked"), "checked")
    summary = {"status": status, "tool": stages[0].tool, "member_conditions": reports}
    if time_limit and stages[0].tool == "run_production":
        return _with_budget(summary, calls, job_dir, time_limit)
    return summary
