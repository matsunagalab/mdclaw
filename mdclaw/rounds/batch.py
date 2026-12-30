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

import json
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import setup_logger
from mdclaw.node.io import _read_node_json
from mdclaw.node.lifecycle import NodeAlreadyRunningError, NodeSealedError, _node_reservation
from mdclaw.rounds.scheme import (
    RoundsError,
    _error,
    read_scheme,
    resolve_tool,
    scheme_segment_temperature,
    segment_scheme_metadata,
    stage_takes_temperature,
)

logger = setup_logger(__name__)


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
    ``device_index`` when given; without ``temperature_kelvin`` in
    ``stage_args`` it runs at its scheme's segment temperature (what
    ``run_rounds`` passes); the node carries an owner record with a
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
        for node_id in node_ids:
            node = _read_node_json(job_dir, node_id)
            if node is None:
                raise RoundsError(code="rounds_batch_invalid", message=f"{node_id}: no such node in {job_dir}")
            meta = segment_scheme_metadata(job_dir, node_id)
            if meta.get("role") != "segment":
                raise RoundsError(code="rounds_batch_invalid",
                                  message=f"{node_id} is not a segment of a rounds scheme (metadata.scheme.role)")
        try:
            fn, _ = resolve_tool(stage_tool)
        except RoundsError:
            raise
        except Exception as exc:  # noqa: BLE001 - the registry names the tool
            raise RoundsError(code="rounds_tool_invalid", message=f"stage tool {stage_tool!r}: {exc}") from exc
    except RoundsError as exc:
        return _error(exc, job_dir=job_dir, node_ids=node_ids)

    from mdclaw._node import fail_node

    jd = str(Path(job_dir).resolve())
    results: list[dict] = []
    counts = {"completed": 0, "failed": 0, "refused": 0, "skipped": 0}
    # The driver puts the scheme's segment temperature in stage_args; a batch
    # run by hand with the scheme's bare stage_args gets it here, so its
    # segments run where the scheme's other segments do (see
    # scheme_segment_temperature).
    temperatures: dict[str, Optional[float]] = {}
    takes_temperature = stage_takes_temperature(stage_tool, fn)

    def _segment_temperature(scheme_id: str) -> Optional[float]:
        if not takes_temperature:
            return None
        if scheme_id not in temperatures:
            try:
                temperatures[scheme_id] = scheme_segment_temperature(read_scheme(jd, scheme_id), fn)
            except RoundsError:
                temperatures[scheme_id] = None
        return temperatures[scheme_id]

    for node_id in node_ids:
        status = (_read_node_json(jd, node_id) or {}).get("status")
        if status not in ("pending", "queued", "running"):
            # Completed or sealed by another run (a resubmission after a
            # partial batch). A running leader needs an ownership check:
            # the scheduler may have reported RUNNING before task launch.
            results.append({"node_id": node_id, "status": status, "code": "batch_segment_skipped"})
            counts["skipped"] += 1
            continue
        meta = segment_scheme_metadata(jd, node_id)
        scheme_id = str(meta.get("scheme_id") or "")
        kwargs: dict[str, Any] = dict(stage_args)
        kwargs.pop("platform", None)
        kwargs.pop("device_index", None)
        kwargs.update(job_dir=jd, node_id=node_id, random_seed=meta.get("random_seed"))
        if kwargs.get("temperature_kelvin") is None and scheme_id:
            temperature = _segment_temperature(scheme_id)
            if temperature is not None:
                kwargs["temperature_kelvin"] = temperature
        if platform:
            kwargs["platform"] = platform
        if device_index:
            kwargs["device_index"] = device_index
        logger.info("rounds batch: %s <- %s", node_id, stage_tool)
        try:
            with _node_reservation(jd, node_id, mps_task=node_ids[0]):
                try:
                    result = fn(**kwargs)
                except (NodeAlreadyRunningError, NodeSealedError):
                    raise
                except Exception as exc:  # noqa: BLE001 - isolate individual stage failures
                    logger.error("rounds batch: %s raised %s: %s", node_id, type(exc).__name__, exc)
                    result = {"success": False, "code": "unhandled_exception", "message": f"{type(exc).__name__}: {exc}"}
                if not isinstance(result, dict):
                    result = {"success": False, "code": "unhandled_exception",
                              "message": f"tool returned {type(result).__name__}, not a result dict"}
                if (_read_node_json(jd, node_id) or {}).get("status") == "running":
                    fail_node(jd, node_id, errors=[result.get("message") or "stage tool exited without sealing the node"],
                              code=result.get("code"))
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
