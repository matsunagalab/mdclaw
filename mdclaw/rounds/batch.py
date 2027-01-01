"""``run_segment_batch``: several segments of a rounds scheme in one process.

The mps executor packs segments as tasks of ``submit_mps_job``. One task per
segment pays the container, Python and CUDA start-up (about 11 s on RIKYU)
for every segment — a third of the GPU time of a 0.2 ns segment. With
``run_rounds --mps-segments-per-task k`` a task runs ``k`` segments one after
another in this process (this tool), so the start-up is paid once per task.
Every segment is still an ordinary node run by the scheme's stage tool, with
an owner record and heartbeat while it runs, so a task that dies leaves stale
nodes the driver retries — never phantoms. Segments a task did not reach stay
``pending`` and the driver resubmits them.
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Any, Callable, Optional

from mdclaw._common import setup_logger
from mdclaw.node.io import _read_node_json
from mdclaw.node.lifecycle import NodeAlreadyRunningError, NodeSealedError, SchemeClosedError, _node_reservation
from mdclaw.rounds.scheme import (
    SEGMENT_ID_RE,
    RoundsError,
    _error,
    read_scheme,
    resolve_tool,
    scheme_segment_temperature,
    stage_takes_temperature,
)

logger = setup_logger(__name__)


def _check_legacy_worker(job_dir: str, leader: str) -> None:
    """Distinguish an older MPS wrapper from an interactive allocation.

    New wrappers pass their slot directly to the claim under node.lock.
    For a slotless worker, a tracker record can disprove a manual launch,
    but never grants ownership. Only the node can grant that.
    """
    from mdclaw.node.lifecycle import cleared_slurm_job_ids
    from mdclaw.node.owner import slurm_execution_id
    from mdclaw.rounds.scheme import _read_progress
    from mdclaw.slurm.tracker import _find_records_by_job_id

    worker = slurm_execution_id()
    if not worker or os.environ.get("MDCLAW_MPS_SLOT"):
        return
    task = (_read_node_json(job_dir, leader) or {}).get("metadata") or {}
    if task.get("slurm_mps_slot") is not None and task.get("slurm_job_id") == worker:
        return  # The locked claim checks this worker against the actual grant.
    try:
        records = _find_records_by_job_id(worker, job_dir=job_dir)
    except (OSError, ValueError) as exc:
        raise RoundsError(code="rounds_batch_invalid", message=f"Cannot verify batch for job {worker}: {exc}") from exc
    if any(r.get("mps_slot") is not None for r in records):
        raise RoundsError(code="rounds_batch_invalid", message=f"Job {worker} has no batch led by {leader} here.")
    # A missing tracker is inconclusive. Only a slotless, apparently
    # interactive launch needs this scan. Registered tasks do not pay it.
    for node_id in _read_progress(job_dir)["nodes"]:
        node = _read_node_json(job_dir, node_id)
        if node is None:
            raise RoundsError(code="rounds_batch_invalid", message=f"Cannot verify the grant of {node_id}.")
        meta = node.get("metadata") or {}
        if worker in cleared_slurm_job_ids(meta):
            raise RoundsError(code="node_already_running", message=f"Job {worker} has been released from {node_id}.")
        if meta.get("slurm_job_id") == worker and meta.get("slurm_mps_slot") is not None:
            raise RoundsError(code="rounds_batch_invalid", message=f"{leader} is not a leader for MPS job {worker}.")


def _batch_temperatures(job_dir: str, members: dict[str, dict], stage_tool: str, fn: Callable,
                        requested: Optional[float]) -> dict[str, float]:
    """Resolve the entire batch before its first claim, including explicit MPS arguments."""
    required: dict[str, bool] = {}
    for node_id, meta in members.items():
        name = meta.get("scheme_id")
        match = SEGMENT_ID_RE.fullmatch(node_id)
        if not isinstance(name, str) or not name or (match and match["scheme"] != name):
            raise RoundsError("rounds_batch_invalid", f"{node_id}: missing or inconsistent scheme_id")
        # Independent prod nodes can carry just a segment label. A planned
        # walker always requires its registration, even alongside such a node.
        planned = bool(match) or any(key in meta for key in ("round", "replica"))
        required[name] = required.get(name, False) or planned

    temperatures = {}
    takes_temperature = stage_takes_temperature(stage_tool, fn)
    for name, planned in required.items():
        try:
            spec = read_scheme(job_dir, name)
        except RoundsError as exc:
            if not planned and exc.code == "rounds_scheme_missing":
                continue
            raise
        except (ValueError, OSError) as exc:
            raise RoundsError("rounds_job_invalid", f"Cannot read scheme {name!r}: {exc}") from exc
        if isinstance(spec.get("closed"), dict):
            raise RoundsError("rounds_scheme_closed", f"Scheme {name!r} is closed.")
        if spec.get("stage_tool") != stage_tool:
            raise RoundsError("rounds_batch_invalid", f"Stage tool {stage_tool!r} differs from scheme {name!r}.")
        temperature = scheme_segment_temperature(spec, fn)
        if takes_temperature != (temperature is not None):
            raise RoundsError("rounds_scheme_invalid", f"Cannot resolve the temperature of scheme {name!r}.")
        if requested is not None and requested != temperature:
            raise RoundsError("rounds_batch_invalid",
                              f"Requested {requested!r} K conflicts with scheme {name!r} ({temperature!r} K).")
        if temperature is not None:
            temperatures[name] = temperature
    return temperatures


def segment_metadata(node_id, node):
    """The worker and submitter require the same kind of node for each slot."""
    meta = (node.get("metadata") or {}).get("scheme")
    if ((node.get("node_type") or node.get("type")) != "prod"
            or not isinstance(meta, dict) or meta.get("role") != "segment"):
        raise RoundsError("rounds_batch_invalid", f"{node_id} is not a production segment of a rounds scheme")
    return meta


def stage_parameters(fn, stage_args):
    """Decode JSON values once for direct stage calls, as for a CLI invocation."""
    from mdclaw._cli import _coerce_value, _tool_param_specs

    # The CLI falls back to str for a flag with no type hint. A Python
    # stage already receives typed data and has no such implicit conversion.
    annotated = inspect.get_annotations(fn)
    args = dict(stage_args)
    try:
        for spec in _tool_param_specs(fn):
            if spec.name in annotated and args.get(spec.name) is not None:
                args[spec.name] = _coerce_value(args[spec.name], spec.hint)
    except (ValueError, TypeError, OverflowError) as exc:
        raise RoundsError("rounds_batch_invalid", f"Invalid stage_args: {exc}") from exc
    return args


def segment_kwargs(jd, node_id, meta, stage_args, temperatures, platform, device_index):
    """Exact kwargs called by a batch worker and inspected before submission."""
    kwargs: dict[str, Any] = dict(stage_args)
    kwargs.pop("platform", None)
    kwargs.pop("device_index", None)
    kwargs.update(job_dir=jd, node_id=node_id, random_seed=meta.get("random_seed"))
    if meta.get("scheme_id") in temperatures:
        kwargs["temperature_kelvin"] = temperatures[meta["scheme_id"]]
    elif kwargs.get("temperature_kelvin") is None:
        kwargs.pop("temperature_kelvin", None)
    if platform:
        kwargs["platform"] = platform
    if device_index:
        kwargs["device_index"] = device_index
    return kwargs


def run_segment_batch(
    job_dir: str,
    node_ids: list[str],
    stage_tool: str = "run_production",
    stage_args: Optional[dict] = None,
    platform: Optional[str] = None,
    device_index: Optional[str] = None,
) -> dict:
    """Run several pending segments of a rounds scheme one after another.

    Meant as the task command of ``run_rounds --executor mps
    --mps-segments-per-task k`` (one MPS task, ``k`` segments); it can also
    run by hand. Each segment is run by ``stage_tool`` with the scheme's
    ``stage_args``, its own recorded seed, and ``platform`` /
    ``device_index`` when given. Each segment runs at its scheme's
    temperature. An explicit temperature must agree with every active
    scheme before any segment starts. The node carries an owner record with a
    heartbeat while it runs. The driver retries individual failures and
    resubmits pending segments. Loss of the task's execution rights stops
    the batch before another segment is started.

    Args:
        job_dir: The job holding the scheme.
        node_ids: Pending segments and the task's queued or running leader
            (``metadata.scheme.role == segment``).
        stage_tool: The scheme's stage tool (default ``run_production``).
        stage_args: The scheme's ``stage_args`` (JSON object).
        platform: OpenMM platform for every segment (``CUDA`` under MPS).
        device_index: GPU index for every segment.

    Returns:
        dict with ``results`` (per segment: ``node_id``, ``status``,
        ``code``), ``completed`` / ``failed`` / ``refused`` / ``skipped``
        counts. ``success`` is true when the batch ran; a segment's own
        failure is in its node, not in this flag.
    """
    try:
        if not isinstance(node_ids, list) or not node_ids or not all(isinstance(n, str) and n for n in node_ids):
            raise RoundsError(code="rounds_batch_invalid", message="node_ids must be a non-empty list of node ids")
        if len(set(node_ids)) != len(node_ids):
            raise RoundsError(code="rounds_batch_invalid", message="Each batch segment must be unique")
        if stage_args is None:
            stage_args = {}
        elif isinstance(stage_args, str):
            try:
                stage_args = json.loads(stage_args)
            except ValueError as exc:
                raise RoundsError(code="rounds_batch_invalid", message=f"stage_args is not JSON: {exc}") from exc
        if not isinstance(stage_args, dict):
            raise RoundsError(code="rounds_batch_invalid", message="stage_args must be a JSON object")
        if not Path(job_dir).is_dir():
            raise RoundsError(code="rounds_job_dir_unreachable",
                              message=f"job_dir {job_dir} does not exist from this process")
        _check_legacy_worker(job_dir, node_ids[0])
        members = {}
        for node_id in node_ids:
            node = _read_node_json(job_dir, node_id)
            if node is None:
                raise RoundsError(code="rounds_batch_invalid", message=f"{node_id}: no such node in {job_dir}")
            meta = segment_metadata(node_id, node)
            if node.get("status") in ("pending", "queued", "running"):
                members[node_id] = meta
        try:
            fn, _ = resolve_tool(stage_tool)
        except RoundsError:
            raise
        except Exception as exc:  # noqa: BLE001 - the registry names the tool
            raise RoundsError(code="rounds_tool_invalid", message=f"stage tool {stage_tool!r}: {exc}") from exc
    except RoundsError as exc:
        return _error(exc, job_dir=job_dir, node_ids=node_ids)

    from mdclaw.rounds.driver import _seal_failure

    jd = str(Path(job_dir).resolve())
    batch = tuple(node_ids)
    results: list[dict] = []
    counts = {"completed": 0, "failed": 0, "refused": 0, "skipped": 0}
    try:
        stage_args = stage_parameters(fn, stage_args)
        temperatures = _batch_temperatures(jd, members, stage_tool, fn, stage_args.get("temperature_kelvin"))
    except RoundsError as exc:
        return _error(exc, job_dir=jd, node_ids=node_ids, results=results, **counts,
                      next_action="Use inspect_rounds to check each scheme. Retry only open schemes with run_rounds.")

    for node_id in node_ids:
        status = (_read_node_json(jd, node_id) or {}).get("status")
        if node_id not in members or status not in ("pending", "queued", "running"):
            # Completed or sealed by another run (a resubmission after a
            # partial batch). A running leader needs an ownership check:
            # the scheduler may have reported RUNNING before task launch.
            results.append({"node_id": node_id, "status": status, "code": "batch_segment_skipped"})
            counts["skipped"] += 1
            continue
        meta = members[node_id]
        kwargs = segment_kwargs(jd, node_id, meta, stage_args, temperatures, platform, device_index)
        logger.info("rounds batch: %s <- %s", node_id, stage_tool)
        try:
            with _node_reservation(jd, node_id, mps_batch=batch):
                try:
                    result = fn(**kwargs)
                except (NodeAlreadyRunningError, NodeSealedError):
                    raise
                except Exception as exc:  # noqa: BLE001 - isolate individual stage failures
                    logger.error("rounds batch: %s raised %s: %s", node_id, type(exc).__name__, exc)
                    result = {"success": False, "code": "unhandled_exception", "message": f"{type(exc).__name__}: {exc}"}
                except BaseException as exc:
                    if (_read_node_json(jd, node_id) or {}).get("status") == "running":
                        try:
                            _seal_failure(jd, node_id, str(exc) or type(exc).__name__, code="unhandled_exception")
                        except Exception:
                            logger.exception("Could not seal interrupted segment %s", node_id)
                    raise
                if not isinstance(result, dict):
                    result = {"success": False, "code": "unhandled_exception",
                              "message": f"tool returned {type(result).__name__}, not a result dict"}
                if (_read_node_json(jd, node_id) or {}).get("status") == "running":
                    _seal_failure(jd, node_id, result.get("message") or "stage tool exited without sealing the node",
                                  code=result.get("code"))
        except RoundsError as exc:
            return _error(exc, job_dir=jd, node_ids=node_ids, results=results, **counts,
                          next_action="Restore access to the node files and resume with run_rounds.")
        except SchemeClosedError as exc:
            return _error(RoundsError(code="rounds_scheme_closed", message=str(exc)), job_dir=jd,
                          node_ids=node_ids, results=results, **counts,
                          next_action="Inspect the closed scheme with inspect_rounds and analyze the completed segments.")
        except (NodeAlreadyRunningError, NodeSealedError) as exc:
            code = "node_already_running" if isinstance(exc, NodeAlreadyRunningError) else "node_terminal"
            return _error(RoundsError(code=code, message=str(exc)), job_dir=jd, node_ids=node_ids,
                          results=results, **counts, next_action="Use run_rounds to resume the scheme.")
        status = (_read_node_json(jd, node_id) or {}).get("status")
        code = result.get("code")
        if status == "completed":
            counts["completed"] += 1
        elif status == "failed":
            counts["failed"] += 1
        else:
            counts["refused"] += 1          # refused before running; still pending
        results.append({"node_id": node_id, "status": status, "code": code,
                        "message": None if status == "completed" else (result.get("message") or result.get("error"))})
    message = (f"{len(node_ids)} segment(s): {counts['completed']} completed, {counts['failed']} failed, "
               f"{counts['refused']} refused (still pending), {counts['skipped']} skipped (not pending)")
    return {
        "success": True,
        "code": "ok",
        "message": message,
        "job_dir": jd,
        "node_ids": list(node_ids),
        "stage_tool": stage_tool,
        "results": results,
        **counts,
        "warnings": [],
        "next_action": "run_rounds continues the scheme (retries failed segments, resubmits pending ones)",
    }
