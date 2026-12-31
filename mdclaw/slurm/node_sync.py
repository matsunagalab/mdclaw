"""SLURM Server - Generic SLURM job submission and management.

Provides tools for submitting, monitoring, and managing SLURM batch jobs.
These tools are MD-agnostic: they handle job scripts, submission, and log
retrieval for any workload (MD, structure prediction, analysis, etc.).

The job script content is written by Claude/user following skill instructions;
these tools only handle the SLURM layer.
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import (
    create_validation_error,
    get_timeout,
)
from mdclaw._event import write_event
from mdclaw._lock import file_lock
from mdclaw._node import (
    _atomic_write_json,
    _sync_progress_node_entry,
    read_node,
    record_node_failure,
)
from mdclaw.node.lifecycle import (
    _apply_status, _node_reservation, cleared_slurm_job_ids, slurm_submission_matches,
)
from mdclaw.node.owner import owner_liveness, owner_record_liveness, read_owner
from mdclaw.node.validation import _node_is_terminal, _terminal_node_sealed_response

from mdclaw.slurm import _base
from mdclaw.slurm._base import _SLURM_SUBMISSION_INTENT_KEYS, _SLURM_SUBMISSION_METADATA_KEYS, logger


_CLEAR_COMMAND = "mdclaw update_workflow_state --job-dir {job_dir} --node-id {node_id} --clear-slurm-metadata"
_STALE_SUBMISSION_HINT = (
    "If that job is dead and the node never ran, free the node and resubmit it: "
    + _CLEAR_COMMAND + " (refused while squeue still lists the job)."
)
_STALE_INTENT_HINT = (
    "Wait for the active submitter to finish; if it crashed, clear the reservation: " + _CLEAR_COMMAND
)


def _write_slurm_observation_event(
    job_dir: str,
    node_id: str,
    slurm_state: str,
    *,
    stdout_tail: Optional[str] = None,
    stderr_tail: Optional[str] = None,
    elapsed: Optional[str] = None,
    exit_code: Optional[str] = None,
) -> None:
    details: dict[str, Any] = {"slurm_state": slurm_state}
    if stdout_tail:
        details["slurm_stdout_tail"] = stdout_tail
    if stderr_tail:
        details["slurm_stderr_tail"] = stderr_tail
    if exit_code:
        details["slurm_exit_code"] = exit_code
    if elapsed:
        details["slurm_elapsed"] = elapsed
    try:
        write_event(
            job_dir,
            node_id,
            "slurm_observed",
            success=True,
            details=details,
        )
    except Exception as exc:
        logger.warning("Could not write SLURM observation event: %s", exc)


def already_submitted_action(job_dir: str, node_id: str, job_id: str, node_status: Optional[str], *,
                             look_up: bool = True) -> str:
    """The concrete next step for ``slurm_node_already_submitted``, from the
    recorded job's state: wait for a live job, free a node whose job died
    before the tool started, record and replace one that died while it ran.
    The registered action used to be the only advice, with ``<job_dir>`` and
    ``<node_id>`` left unfilled and no word on whether the job had failed."""
    import shlex

    from mdclaw.slurm.dependency import FAILED_STATES, QUEUED_STATES, recovery_for_dead_job, slurm_job_states

    jd = shlex.quote(str(job_dir))
    state = slurm_job_states([str(job_id)]).get(str(job_id)) if look_up else None
    if state in QUEUED_STATES:
        return (f"Job {job_id} is {state}: {node_id} is already submitted, do not submit it again; follow it "
                f"with mdclaw check_job --job-dir {jd} --node-id {node_id}")
    if state in FAILED_STATES:
        return recovery_for_dead_job(job_dir, node_id, str(job_id), state, node_status)
    if state == "COMPLETED":
        return (f"Job {job_id} COMPLETED but {node_id} is {node_status}: record it with mdclaw check_job "
                f"--job-dir {jd} --node-id {node_id}, then branch a new node from its parent")
    return (f"If job {job_id} is still queued or running, wait for it (mdclaw check_job --job-dir {jd} "
            f"--node-id {node_id}); if it is gone and {node_id} never started, free the node with mdclaw "
            f"update_workflow_state --job-dir {jd} --node-id {node_id} --clear-slurm-metadata and submit it "
            "again")


def _validate_node_ready_for_slurm_submit(job_dir: str, node_id: str) -> Optional[dict]:
    try:
        node = read_node(str(Path(job_dir).resolve()), node_id)
    except Exception as exc:  # noqa: BLE001
        return create_validation_error(
            "job_dir/node_id",
            f"Cannot read DAG node before SLURM submission: {exc}",
            expected="existing writable node.json",
            actual=f"job_dir={job_dir!r}, node_id={node_id!r}",
            code="slurm_node_unavailable",
        )
    existing = (node.get("metadata") or {}).get("slurm_job_id")
    if _node_is_terminal(node):
        return _terminal_node_sealed_response(node_id, node.get("status"), node=node, job_dir=job_dir)
    if existing:
        error = create_validation_error(
            "node_id",
            f"Node {node_id!r} already has slurm_job_id={existing!r}.",
            expected="node without existing SLURM submission metadata",
            actual=f"slurm_job_id={existing!r}",
            hints=[_STALE_SUBMISSION_HINT.format(job_dir=job_dir, node_id=node_id)],
            code="slurm_node_already_submitted",
        )
        error["next_action"] = already_submitted_action(job_dir, node_id, str(existing), node.get("status"))
        return error
    intent = (node.get("metadata") or {}).get("slurm_submission_intent_id")
    if intent:
        uncertain_at = (node.get("metadata") or {}).get("slurm_submission_uncertain_at")
        if uncertain_at:
            check = f"mdclaw check_job --job-dir {job_dir} --node-id {node_id}"
            error = create_validation_error(
                "node_id",
                f"Node {node_id!r} has a submission whose sbatch answer was lost "
                f"({(node.get('metadata') or {}).get('slurm_submission_error')}); "
                "Slurm may hold that job.",
                expected="a node whose last submission is settled",
                actual=f"slurm_submission_intent_id={intent!r}, uncertain since {uncertain_at}",
                hints=[f"Settle it first: {check} (adopts the job when the queue shows it, "
                       "else frees the node)."],
                code="slurm_submit_uncertain",
            )
            error["next_action"] = check
            return error
        return create_validation_error(
            "node_id",
            f"Node {node_id!r} already has an in-flight SLURM submission.",
            expected="node without existing SLURM submission metadata",
            actual=f"slurm_submission_intent_id={intent!r}",
            hints=[_STALE_INTENT_HINT.format(job_dir=job_dir, node_id=node_id)],
            code="slurm_node_submission_in_progress",
        )
    return None


def _submission_owner_error(
    job_dir: str, node_id: str, *, stamping: Optional[str] = None, reserving_running: bool = False,
) -> Optional[dict]:
    """Under node.lock, keep an active claim stable through its final write."""
    try:
        owner = owner_record_liveness(read_owner(job_dir, node_id, strict=True))
    except (OSError, ValueError) as exc:
        owner = {"reason": f"cannot verify the owner record: {exc}"}
    else:
        if reserving_running and owner["owner"] is None:
            # A new reservation would manufacture a scheduler grant that
            # bypasses the missing-owner check in _claim_node. An existing
            # grant, explicit recovery and a proven dead owner are distinct.
            action = ("Check that no worker is active. Only after confirming it stopped, run "
                      + _CLEAR_COMMAND.format(job_dir=job_dir, node_id=node_id))
            return {
                **create_validation_error(
                    "node_id", f"Node {node_id!r} is running without a verifiable owner.",
                    expected="a node available for submission", actual="running",
                    hints=[action], code="node_already_running",
                ),
                "next_action": action,
            }
        if owner["owner"] is None or owner["alive"] is False:
            return None
    # An MPS batch can already have registered its own worker.
    if stamping and (owner.get("owner") or {}).get("slurm_job_id") == stamping:
        return None
    return create_validation_error(
        "node_id", f"Node {node_id!r} has an active owner: {owner['reason']}.",
        expected="a node without a live owner", actual=owner["reason"],
        hints=[f"Wait for it with mdclaw wait_node --job-dir {job_dir} --node-id {node_id}."],
        code="node_already_running",
    )


def _reserve_slurm_submission_on_node(
    job_dir: str,
    node_id: str,
    submission_intent_id: str,
    *,
    kind: str,
    array_task_id: Optional[int] = None,
    mps_slot: Optional[int] = None,
    details: Optional[dict] = None,
) -> tuple[Optional[dict], Optional[str]]:
    """Atomically reserve a DAG node before calling sbatch.

    The reservation lives in ``node.json`` and is written under
    ``node.lock`` so two concurrent submitters cannot both pass the
    pre-submission check and reach ``sbatch`` for the same node.
    ``details`` (job name, script and log paths; intent keys only) let
    ``check_job`` stamp the job later when sbatch's answer was lost.
    """
    node_dir = Path(job_dir).resolve() / "nodes" / node_id
    node_json = node_dir / "node.json"
    if not node_json.exists():
        return create_validation_error(
            "job_dir/node_id",
            f"Cannot read DAG node before SLURM submission: {node_json}",
            expected="existing writable node.json",
            actual=f"job_dir={job_dir!r}, node_id={node_id!r}",
            code="slurm_node_unavailable",
        ), None

    try:
        with file_lock(node_dir / "node.lock"):
            data = json.loads(node_json.read_text())
            if _node_is_terminal(data):
                return _terminal_node_sealed_response(
                    node_id, data.get("status"), node=data, job_dir=job_dir
                ), None
            prior_status = str(data.get("status") or "pending")
            metadata = data.setdefault("metadata", {})
            existing = metadata.get("slurm_job_id")
            if existing:
                error = create_validation_error(
                    "node_id",
                    f"Node {node_id!r} already has slurm_job_id={existing!r}.",
                    expected="node without existing SLURM submission metadata",
                    actual=f"slurm_job_id={existing!r}",
                    hints=[_STALE_SUBMISSION_HINT.format(job_dir=job_dir, node_id=node_id)],
                    code="slurm_node_already_submitted",
                )
                # No queue lookup while node.lock is held.
                error["next_action"] = already_submitted_action(
                    job_dir, node_id, str(existing), data.get("status"), look_up=False)
                return error, None
            intent = metadata.get("slurm_submission_intent_id")
            if intent:
                return create_validation_error(
                    "node_id",
                    f"Node {node_id!r} already has an in-flight SLURM submission.",
                    expected="node without existing SLURM submission metadata",
                    actual=f"slurm_submission_intent_id={intent!r}",
                    hints=[_STALE_INTENT_HINT.format(job_dir=job_dir, node_id=node_id)],
                    code="slurm_node_submission_in_progress",
                ), None
            owner_error = _submission_owner_error(job_dir, node_id, reserving_running=prior_status == "running")
            if owner_error:
                return owner_error, None
            metadata.update({
                "slurm_submission_intent_id": submission_intent_id,
                "slurm_submission_kind": kind,
                "slurm_submission_intent_at": datetime.now(timezone.utc).isoformat(),
                "slurm_submission_prior_status": prior_status,
                "slurm_submission_wait_seconds": _submission_wait_seconds(kind),
            })
            if array_task_id is not None:
                metadata["slurm_array_task_id"] = array_task_id
            if mps_slot is not None:
                metadata["slurm_mps_slot"] = mps_slot
            for key, value in (details or {}).items():
                if key in _SLURM_SUBMISSION_INTENT_KEYS and value is not None:
                    metadata[key] = value
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            _atomic_write_json(node_json, data)
    except Exception as exc:  # noqa: BLE001
        return create_validation_error(
            "job_dir/node_id",
            f"Cannot reserve DAG node for SLURM submission: {exc}",
            expected="writable node.json protected by node.lock",
            actual=f"job_dir={job_dir!r}, node_id={node_id!r}",
            code="slurm_node_unavailable",
        ), None
    return None, prior_status


def _clear_slurm_submission_intent(
    job_dir: str,
    node_id: str,
    submission_intent_id: str,
    *,
    submitted_job_id: Optional[str] = None,
    revoke_unconfirmed: bool = False,
) -> None:
    """Release our reservation, revoking any issued worker in the same write.

    Once sbatch returns a job ID, all reserved slots can start even if the
    submitter never reached their stamp or scancel lost its answer. Array
    slots have distinct execution IDs, while MPS slots share one.
    """
    node_dir = Path(job_dir).resolve() / "nodes" / node_id
    node_json = node_dir / "node.json"
    if not node_json.exists():
        return
    with file_lock(node_dir / "node.lock"):
        data = json.loads(node_json.read_text())
        if _node_is_terminal(data):
            return
        metadata = data.setdefault("metadata", {})
        if metadata.get("slurm_submission_intent_id") != submission_intent_id:
            return
        if submitted_job_id:
            task = metadata.get("slurm_array_task_id")
            worker_id = f"{submitted_job_id}_{task}" if task is not None else submitted_job_id
            _retire_slurm_job(metadata, worker_id)
        elif revoke_unconfirmed:
            # No execution ID arrived. A delayed worker must present a
            # positive grant after a queue miss, even on a now-free node.
            metadata["cleared_slurm_intent_id"] = submission_intent_id
        for key in _SLURM_SUBMISSION_INTENT_KEYS:
            metadata.pop(key, None)
        # Array and MPS submissions store the slot during reservation so a
        # failed submit must clear it along with the in-flight intent.
        metadata.pop("slurm_array_task_id", None)
        metadata.pop("slurm_mps_slot", None)
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(node_json, data)

# ---------------------------------------------------------------------------
# Job tracking (JSONL)
# ---------------------------------------------------------------------------


def _stamp_slurm_on_node(
    job_dir: str,
    node_id: str,
    slurm_job_id: str,
    *,
    script_file: str,
    stdout_log: str,
    stderr_log: str,
    array_task_id: Optional[int] = None,
    parent_job_id: Optional[str] = None,
    set_queued: bool = True,
    submission_intent_id: Optional[str] = None,
    mps_slot: Optional[int] = None,
) -> Optional[str]:
    """Stamp SLURM-submission metadata onto a node's ``node.json``.

    Returns an error string on failure (for caller to append to warnings),
    or ``None`` on success. Never raises — stamping is a convenience, not a
    correctness requirement.

    ``slurm_parent_job_id`` is recorded whenever *parent_job_id* is given
    (always for array children; also for single-job submissions so that
    later tools can construct chain dependencies purely from ``node.json``
    without falling back to the JSONL tracker). For array children
    ``parent_job_id`` is the array's parent id (e.g. ``117135``) and
    ``slurm_job_id`` is the child id (``117135_<task>``); for single-job
    submissions the two are equal. An MPS-packed submission
    (``submit_mps_job``) stamps the same ``slurm_job_id`` on every node of the
    job and records the node's process slot as ``slurm_mps_slot``.
    """
    node_dir = Path(job_dir) / "nodes" / node_id
    if not (node_dir / "node.json").exists():
        return f"node {node_id} not found under {job_dir} (stamp skipped)"

    meta: dict = {
        "slurm_job_id": slurm_job_id,
        "slurm_script_file": script_file,
        "slurm_stdout_log": stdout_log,
        "slurm_stderr_log": stderr_log,
        "slurm_submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    if array_task_id is not None:
        meta["slurm_array_task_id"] = array_task_id
    if parent_job_id is not None:
        meta["slurm_parent_job_id"] = parent_job_id
    if mps_slot is not None:
        meta["slurm_mps_slot"] = mps_slot

    try:
        with file_lock(node_dir / "node.lock"):
            node_json = node_dir / "node.json"
            data = json.loads(node_json.read_text())
            if _node_is_terminal(data):
                return (
                    f"could not stamp node {node_id}: terminal node "
                    f"(status={data.get('status')!r})"
                )
            metadata = data.setdefault("metadata", {})
            actual = metadata.get("slurm_submission_intent_id")
            if actual != submission_intent_id:
                return (
                    f"could not stamp node {node_id}: submission intent "
                    f"mismatch (expected {submission_intent_id!r}, got {actual!r})"
                )
            owner_error = _submission_owner_error(job_dir, node_id, stamping=slurm_job_id)
            if owner_error:
                return owner_error["message"]
            existing = metadata.get("slurm_job_id")
            if existing and existing != slurm_job_id:
                return (
                    f"could not stamp node {node_id}: existing "
                    f"slurm_job_id={existing!r}"
                )
            prior_status = str(
                metadata.get("slurm_submission_prior_status")
                or data.get("status")
                or "pending"
            )
            metadata.update(meta)
            for key in _SLURM_SUBMISSION_INTENT_KEYS:
                metadata.pop(key, None)
            # Publish status and ID together. Once a worker sees its job ID
            # it can begin immediately, so a later queue write is unsafe.
            if set_queued and data.get("status") != "running":
                data["status"] = "queued"
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            _atomic_write_json(node_json, data)
            if set_queued:
                try:
                    _sync_progress_node_entry(str(job_dir), node_id, data)
                except Exception as exc:
                    _undo_stamp(data, prior_status)
                    _atomic_write_json(node_json, data)
                    return f"could not mark node {node_id} queued: {exc}"
        return None
    except Exception as e:
        return f"could not stamp node {node_id}: {e}"


def _try_scancel_submitted_job(job_id: str, timeout: int) -> Optional[str]:
    """Best-effort rollback for a job submitted before local stamping failed."""
    try:
        if not _base.check_external_tool("scancel"):
            return f"scancel unavailable; submitted SLURM job {job_id} may need manual cleanup"
        _base.run_command(["scancel", str(job_id)], timeout=timeout)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"could not scancel submitted SLURM job {job_id}: {exc}"


def _retire_slurm_job(metadata: dict, job_id: str) -> None:
    """Retire a worker under node.lock even if the scheduler is unreachable.

    A new stamp authorizes only its exact execution ID. It must not erase
    earlier revocations when that stamp in turn is cleared or rolled back.
    """
    metadata["cleared_slurm_job_ids"] = sorted(cleared_slurm_job_ids(metadata) | {str(job_id)})
    metadata.pop("last_cleared_slurm_job_id", None)


def _undo_stamp(data: dict, prior_status: str) -> None:
    """Disconnect old tracker records even when a new submission rolls back."""
    metadata = data["metadata"]
    _retire_slurm_job(metadata, metadata["slurm_job_id"])
    for key in (*_SLURM_SUBMISSION_METADATA_KEYS, *_SLURM_SUBMISSION_INTENT_KEYS):
        metadata.pop(key, None)
    if data.get("status") == "queued":
        data["status"] = prior_status if prior_status and prior_status != "queued" else "pending"
    data["updated_at"] = datetime.now(timezone.utc).isoformat()


def _rollback_slurm_stamp_on_node(
    job_dir: str,
    node_id: str,
    slurm_job_id: str,
    prior_status: str,
) -> Optional[str]:
    """Remove SLURM metadata from a node after an array submit rollback."""
    node_dir = Path(job_dir).resolve() / "nodes" / node_id
    node_json = node_dir / "node.json"
    if not node_json.exists():
        return f"node {node_id} not found under {job_dir} (rollback skipped)"

    try:
        with file_lock(node_dir / "node.lock"):
            data = json.loads(node_json.read_text())
            if _node_is_terminal(data):
                return (
                    f"could not rollback node {node_id}: terminal node "
                    f"(status={data.get('status')!r})"
                )
            metadata = data.setdefault("metadata", {})
            current_job_id = metadata.get("slurm_job_id")
            if current_job_id != slurm_job_id or metadata.get("slurm_submission_intent_id"):
                return (
                    f"could not rollback node {node_id}: current "
                    f"slurm_job_id={current_job_id!r} does not match "
                    f"{slurm_job_id!r}"
                )
            owner_error = _submission_owner_error(job_dir, node_id)
            if owner_error:
                return owner_error["message"]
            _undo_stamp(data, prior_status)
            _atomic_write_json(node_json, data)
        _sync_progress_node_entry(str(Path(job_dir).resolve()), node_id, data)
    except Exception as exc:  # noqa: BLE001
        return f"could not rollback node {node_id}: {exc}"
    return None


def _slurm_job_in_queue(job_id: str) -> Optional[bool]:
    """Whether squeue still lists *job_id*; ``None`` when squeue cannot be asked.

    ``squeue -j <id>`` exits non-zero both for a finished job and for an
    unreachable controller, so the whole queue is listed instead: a successful
    listing without the id is a definite "gone". A pending array shows as
    ``<parent>_[<range>]``; it counts as present for any child of that parent.
    """
    try:
        if not _base.check_external_tool("squeue"):
            return None
        proc = _base.run_command(["squeue", "-h", "-o", "%i %F"], timeout=get_timeout("slurm"))
    except Exception:  # noqa: BLE001
        return None
    wanted = str(job_id)
    parent = wanted.split("_", 1)[0]
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        listed, array_parent = parts[0], (parts[1] if len(parts) > 1 else "")
        if listed == wanted:
            return True
        if "_" not in wanted and listed.split("_", 1)[0] == wanted:
            return True
        if "[" in listed and parent in (listed.split("_", 1)[0], array_parent):
            return True
    return False


def submission_marker(submission_intent_id: str) -> str:
    """The ``--comment`` submit_job writes into the job for this submission."""
    return f"mdclaw:{submission_intent_id}"


# A positive client exit is not proof that the controller rejected the
# request. Only a diagnostic identifying a definite request/policy error
# releases the reservation. Unknown or mixed replies require reconciliation.
_SBATCH_REJECTIONS = (
    "invalid partition", "invalid account", "invalid qos", "invalid time limit",
    "invalid job dependency", "invalid generic resource", "invalid node name",
    "invalid directive", "unrecognized option", "job violates accounting/qos policy",
    "requested node configuration is not available", "requested time limit is invalid",
)


def sbatch_outcome_uncertain(detail: str) -> bool:
    diagnostics = [line.strip().lower() for line in detail.splitlines() if line.strip()]
    if len(diagnostics) != 1:
        return True
    diagnostic = diagnostics[0].removeprefix("sbatch: error: ").removeprefix("batch job submission failed: ")
    return not diagnostic.startswith(_SBATCH_REJECTIONS)


def _squeue_markers() -> Optional[list[tuple[str, str]]]:
    """``(job_id, comment)`` of the user's queued jobs, or None when squeue
    cannot answer."""
    try:
        if not _base.check_external_tool("squeue"):
            return None
        proc = _base.run_command(["squeue", "--me", "-h", "-o", "%i|%k"],
                                 timeout=get_timeout("slurm"))
    except Exception:  # noqa: BLE001
        return None
    rows = []
    for line in (proc.stdout or "").splitlines():
        job_id, _, comment = line.partition("|")
        if job_id.strip():
            rows.append((job_id.strip(), comment.strip()))
    return rows


def _confirmation_seconds() -> float:
    try:
        seconds = float(os.environ.get("MDCLAW_SLURM_CONFIRM_SECONDS") or 30.0)
    except ValueError:
        return 30.0
    return max(0.0, seconds) if math.isfinite(seconds) else 30.0


def _submission_wait_seconds(kind: str) -> float:
    """Budget from the submitter's settings, even for clean-environment workers."""
    timeout = get_timeout("slurm")
    # A group does one queue lookup. A single job can also poll up to
    # the confirmation deadline before starting its final squeue.
    confirmation = timeout + (_confirmation_seconds() if kind == "single" else 0.0)
    return timeout + confirmation + 5.0  # allow the final locked stamp


def find_marked_job(marker: str, *, wait_seconds: Optional[float] = None,
                    poll_seconds: float = 5.0) -> tuple[Optional[str], bool]:
    """``(job_id, answered)``: the queued job whose ``--comment`` is
    ``marker`` (None when there is none) and whether squeue answered at all.

    A job whose sbatch reply was lost is in the queue as soon as the
    controller has processed the request; the queue is polled for up to
    ``wait_seconds`` (``MDCLAW_SLURM_CONFIRM_SECONDS``, default 30) in case
    the controller is still catching up.
    """
    if wait_seconds is None:
        wait_seconds = _confirmation_seconds()
    deadline = time.monotonic() + max(0.0, wait_seconds)
    answered = False
    while True:
        rows = _squeue_markers()
        if rows is not None:
            answered = True
            for job_id, comment in rows:
                if comment == marker:
                    return job_id, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, answered
        time.sleep(min(poll_seconds, remaining))


def _mark_slurm_submission_uncertain(job_dir: str, node_id: str, submission_intent_id: str,
                                     detail: str) -> None:
    """Keep the reservation and say why: the node must not be submitted
    again until check_job has looked for the job."""
    node_dir = Path(job_dir).resolve() / "nodes" / node_id
    node_json = node_dir / "node.json"
    with file_lock(node_dir / "node.lock"):
        data = json.loads(node_json.read_text())
        metadata = data.setdefault("metadata", {})
        if metadata.get("slurm_submission_intent_id") != submission_intent_id:
            return
        metadata["slurm_submission_uncertain_at"] = datetime.now(timezone.utc).isoformat()
        metadata["slurm_submission_error"] = detail
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(node_json, data)
    try:
        write_event(job_dir, node_id, "slurm_submission_uncertain", success=False,
                    details={"submission_intent_id": submission_intent_id, "error": detail})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not write slurm_submission_uncertain event: %s", exc)


def wait_for_worker_stamp(job_dir: str, node_id: str, metadata: dict, worker: str) -> None:
    """Give a fast-starting worker a chance to see its ID, outside node.lock.

    Only the submitter or check_job can release an uncertain reservation.
    The worker can adopt its own job on a positive marker match.
    """
    intent = metadata["slurm_submission_intent_id"]
    budget = metadata.get("slurm_submission_wait_seconds")
    if budget is None:  # a reservation made by an older submitter
        budget = _submission_wait_seconds(metadata.get("slurm_submission_kind", "single"))
    deadline = time.monotonic() + budget
    while metadata.get("slurm_submission_intent_id") == intent:
        if metadata.get("slurm_submission_uncertain_at"):
            settle_uncertain_submission(job_dir, node_id, wait_seconds=0, worker_job_id=worker)
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.1)
        metadata = read_node(job_dir, node_id).get("metadata") or {}


def _mps_job_log_paths(output_dir: Path, job_name: str, job_id: str = "%j") -> tuple[str, str]:
    """The wrapper captures job startup and failures before a slot opens its own logs."""
    stem = output_dir / f"{job_name}_{job_id}"
    return f"{stem}.out", f"{stem}.err"


def settle_uncertain_submission(job_dir: str, node_id: str, *,
                                wait_seconds: Optional[float] = None,
                                worker_job_id: Optional[str] = None) -> dict:
    """Settle a node whose sbatch answer was lost.

    ``outcome``: ``settled`` (the node already carries a job id),
    ``adopted`` (the queue shows the submission's marker: the job is
    stamped on the node and tracked like any submission), ``not_submitted``
    (the queue was listed and holds none: the reservation is cleared and
    the node is free), ``unknown`` (squeue could not answer: nothing
    changes) or ``none`` (no lost submission on this node).
    """
    from mdclaw.slurm.tracker import _append_job_record

    jd = str(Path(job_dir).resolve())
    metadata = read_node(jd, node_id).get("metadata") or {}
    members = metadata.get("slurm_submission_batch_nodes") or [node_id]
    if members[0] != node_id:
        # A packed task has exactly one stamped node. Its followers stay
        # pending so the driver can retry any segment the task never reaches.
        leader = read_node(jd, members[0]).get("metadata") or {}
        if leader.get("slurm_submission_intent_id") != metadata.get("slurm_submission_intent_id"):
            return {"outcome": "unknown", "slurm_job_id": None, "error": "the packed task changed"}
        node_id, metadata = members[0], leader
    if metadata.get("slurm_job_id"):
        return {"outcome": "settled", "slurm_job_id": str(metadata["slurm_job_id"])}
    intent = metadata.get("slurm_submission_intent_id")
    if not intent or not metadata.get("slurm_submission_uncertain_at"):
        return {"outcome": "none", "slurm_job_id": None}
    found, answered = find_marked_job(submission_marker(intent), wait_seconds=wait_seconds)
    # squeue can list a sibling task or a compressed range (123_[0-9])
    # first. The shared marker identifies the parent, while the reservation
    # determines which child this node can accept.
    task = metadata.get("slurm_array_task_id")
    slot = metadata.get("slurm_mps_slot")
    parent = found.split("_", 1)[0] if found else None
    if parent and not parent.isdigit():
        return {"outcome": "unknown", "slurm_job_id": None, "error": "invalid scheduler job ID"}
    if parent and task is not None:
        found = f"{parent}_{task}"
    if worker_job_id and found != worker_job_id:
        return {"outcome": "unknown", "slurm_job_id": None}
    if found:
        def log_path(key):
            log = str(metadata.get(key) or "")
            if task is not None:
                return log.replace("%A", parent).replace("%a", str(task))
            return log.replace("%j", found)

        stdout_log = log_path("slurm_submission_stdout_log")
        stderr_log = log_path("slurm_submission_stderr_log")
        script_file = str(metadata.get("slurm_submission_script_file") or "")
        stamp_err = _stamp_slurm_on_node(
            jd, node_id, found, script_file=script_file, stdout_log=stdout_log,
            stderr_log=stderr_log, parent_job_id=parent, submission_intent_id=intent,
            array_task_id=task, mps_slot=slot,
        )
        if stamp_err:
            return {"outcome": "unknown", "slurm_job_id": found, "error": stamp_err}
        for follower in members[1:]:
            _clear_slurm_submission_intent(jd, follower, intent)
        wrapper_logs = {}
        if slot is not None and script_file and metadata.get("slurm_submission_job_name"):
            job_stdout, job_stderr = _mps_job_log_paths(
                Path(script_file).parent, metadata["slurm_submission_job_name"], found,
            )
            wrapper_logs = {"job_stdout_log": job_stdout, "job_stderr_log": job_stderr}
        _append_job_record({
            **wrapper_logs,
            "job_id": found,
            "parent_job_id": parent,
            "array_task_id": task,
            "mps_slot": slot,
            "job_name": metadata.get("slurm_submission_job_name"),
            "submitted_at": metadata.get("slurm_submission_intent_at"),
            "status": "SUBMITTED",
            "script_file": script_file,
            "output_dir": str(Path(script_file).parent) if script_file else None,
            "stdout_log": stdout_log,
            "stderr_log": stderr_log,
            "job_dir": jd,
            "node_id": node_id,
            "adopted": True,
        })
        return {"outcome": "adopted", "slurm_job_id": found}
    if answered:
        for member in members:
            _clear_slurm_submission_intent(jd, member, intent, revoke_unconfirmed=True)
        return {"outcome": "not_submitted", "slurm_job_id": None}
    return {"outcome": "unknown", "slurm_job_id": None}


def _superseded_job(job_dir: str, node_id: str, slurm_job_id: Optional[str]) -> Optional[str]:
    """A message when Slurm job ``slurm_job_id`` is not the node's current
    submission: a resubmitted node records its new job in
    ``metadata.slurm_job_id``, and the end of the old one is an event only, not
    the node's failure (reported from the v5 runs, 2026-10-29)."""
    if not slurm_job_id:
        return None
    try:
        node = read_node(str(job_dir), node_id)
    except Exception:  # noqa: BLE001 - a lookup never breaks a sync
        return None
    recorded = (node.get("metadata") or {}).get("slurm_job_id")
    if slurm_submission_matches(node.get("metadata") or {}, slurm_job_id):
        return None
    return (f"Slurm job {slurm_job_id} is not node {node_id}'s current submission "
            f"(job {recorded}); its end is recorded as an event only")


def _live_owner_elsewhere(job_dir: str, node_id: str, slurm_job_id: Optional[str]) -> Optional[str]:
    """A message when a live process other than Slurm job ``slurm_job_id``
    owns the running node: that job's end is recorded as an event, not as
    the node's failure (the refused duplicate of 010_membrane_6kux r3 ended
    while the other job was computing the node)."""
    try:
        liveness = owner_liveness(str(job_dir), node_id)
    except Exception:  # noqa: BLE001 - a liveness check never breaks a sync
        return None
    if not liveness.get("alive"):
        return None
    owner = liveness.get("owner") or {}
    if slurm_job_id and owner.get("slurm_job_id") and slurm_submission_matches(owner, slurm_job_id):
        return None
    return (f"node {node_id} is running under a live owner ({liveness.get('reason')}); "
            f"the end of Slurm job {slurm_job_id or '?'} is recorded as an event only")


def clear_slurm_submission_on_node(job_dir: str, node_id: str) -> dict:
    """Free a non-terminal node from a dead SLURM submission so it can be
    submitted again.

    The ``slurm_node_already_submitted`` guard keys on ``metadata.slurm_job_id``;
    a job that died before its tool ran (``mdclaw: command not found``, a bad
    wrapper) leaves that id on a node that never started, and on sites without
    accounting nothing ever reports the job's end. Refused while squeue still
    lists the job, which keeps the double-submission guard intact.
    """
    jd = str(Path(job_dir).resolve())
    node_dir = Path(jd) / "nodes" / node_id
    node_json = node_dir / "node.json"
    result: dict[str, Any] = {"success": False, "node_id": node_id, "errors": [], "warnings": []}
    if not node_json.exists():
        return {**result, **create_validation_error(
            "job_dir/node_id", f"Node {node_id!r} not found under {job_dir}",
            expected="existing node.json", actual=str(node_json), code="slurm_node_unavailable")}
    node = read_node(jd, node_id)
    if _node_is_terminal(node):
        return _terminal_node_sealed_response(node_id, node.get("status"), node=node, job_dir=jd)
    checked = node.get("metadata") or {}
    slurm_job_id = checked.get("slurm_job_id")
    if slurm_job_id:
        in_queue = _slurm_job_in_queue(str(slurm_job_id))
        if in_queue:
            return {**result, **create_validation_error(
                "node_id",
                f"SLURM job {slurm_job_id} of node {node_id!r} is still in the queue.",
                expected="a job that has left the queue",
                actual=f"slurm_job_id={slurm_job_id!r}",
                hints=[f"Cancel it first: mdclaw cancel_job --job-id {slurm_job_id}; then clear again."],
                code="slurm_job_still_active")}
        if in_queue is None:
            result["warnings"].append(
                f"squeue unavailable; could not confirm that SLURM job {slurm_job_id} has ended.")

    with file_lock(node_dir / "node.lock"):
        data = json.loads(node_json.read_text())
        if _node_is_terminal(data):
            return _terminal_node_sealed_response(node_id, data.get("status"), node=data, job_dir=jd)
        metadata = data.setdefault("metadata", {})
        # The queue query above is deliberately outside the lock. It grants
        # no permission to clear a reservation created while it was in flight.
        identity = ("slurm_job_id", "slurm_submitted_at", "slurm_submission_intent_id")
        if any(checked.get(key) != metadata.get(key) for key in identity):
            return {**result, **create_validation_error(
                "node_id", f"The Slurm submission on {node_id!r} changed during the queue check.",
                expected="the submission that was checked", actual="a different submission",
                hints=[f"Check it with mdclaw check_job --job-dir {jd} --node-id {node_id}."],
                code="slurm_node_submission_in_progress")}
        owner_error = _submission_owner_error(jd, node_id)
        if owner_error:
            return {**result, **owner_error}
        cleared = {
            key: metadata.pop(key)
            for key in (*_SLURM_SUBMISSION_METADATA_KEYS, *_SLURM_SUBMISSION_INTENT_KEYS)
            if key in metadata
        }
        prior_status = data.get("status")
        if slurm_job_id:
            _retire_slurm_job(metadata, slurm_job_id)
        elif cleared.get("slurm_submission_intent_id"):
            metadata["cleared_slurm_intent_id"] = cleared["slurm_submission_intent_id"]
        data["status"] = "pending"
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(node_json, data)
    _sync_progress_node_entry(jd, node_id, data)
    if cleared:
        try:
            write_event(jd, node_id, "slurm_metadata_cleared", success=True,
                        details={"cleared": cleared, "prior_status": prior_status})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not write slurm_metadata_cleared event: %s", exc)
    result.update(success=True, status="pending", prior_status=prior_status,
                  cleared_slurm_job_id=slurm_job_id, cleared_keys=sorted(cleared))
    return result


def _record_ended_job(job_dir, node_id, slurm_job_id, result, **evidence):
    """A terminal observation can take over the exact job's final heartbeat."""
    # An empty ID denotes an observation from a legacy tracker without
    # a recorded ID, as in _apply_status for RUNNING notifications.
    with _node_reservation(job_dir, node_id, observe_terminal=True, ended_slurm_job_id=slurm_job_id or ""):
        record_node_failure(job_dir, node_id, result, **evidence)


def _sync_slurm_state_to_node(
    job_dir: str,
    node_id: str,
    slurm_state: str,
    *,
    stdout_tail: Optional[str] = None,
    stderr_tail: Optional[str] = None,
    elapsed: Optional[str] = None,
    exit_code: Optional[str] = None,
    slurm_job_id: Optional[str] = None,
) -> Optional[str]:
    """Reflect a SLURM state transition onto a node.

    Policy:
    - RUNNING → node.status=running (only if currently queued/pending; never
      roll back from a tool-owned completed/failed state).
    - FAILED / TIMEOUT / OUT_OF_MEMORY / CANCELLED → node.status=failed via
      ``record_node_failure`` with SLURM log tails captured as failure evidence.
    - COMPLETED / success → leave already-completed nodes alone. If the DAG
      node is still queued/running, mark it failed as a zombie: SLURM says the
      wrapper exited, but the tool never recorded ``complete_node``.
    """
    node_json = Path(job_dir) / "nodes" / node_id / "node.json"
    if not node_json.exists():
        return f"node {node_id} not found under {job_dir} (sync skipped)"

    try:
        node = read_node(str(job_dir), node_id)
        current = node.get("status")
        if not slurm_job_id:
            slurm_job_id = (node.get("metadata") or {}).get("slurm_job_id")
    except Exception as e:
        return f"could not read node {node_id}: {e}"

    # "CANCELLED by 100160" (text sacct) and "CANCELLED+" are CANCELLED.
    words = (slurm_state or "").strip().split()
    state = words[0].rstrip("+").upper() if words else ""

    if state == "RUNNING":
        # Only advance from pending/queued states; never demote completed.
        if current in (None, "pending", "queued"):
            try:
                _apply_status(str(job_dir), node_id, "running", observed_slurm_job_id=slurm_job_id or "")
            except Exception as e:
                return f"could not set node {node_id} running: {e}"
        return None

    if state in {
        "BOOT_FAIL",
        "CANCELLED",
        "DEADLINE",
        "FAILED",
        "NODE_FAIL",
        "OUT_OF_MEMORY",
        "PREEMPTED",
        "TIMEOUT",
    }:
        _write_slurm_observation_event(
            str(job_dir),
            node_id,
            state,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            elapsed=elapsed,
            exit_code=exit_code,
        )
        # Leave tool-owned completions alone; post-completion observations live
        # in events rather than mutating sealed node.json evidence.
        if current == "completed":
            return (
                f"node {node_id} already completed but SLURM reports {state}; "
                f"not demoting node status"
            )
        superseded = _superseded_job(str(job_dir), node_id, slurm_job_id)
        if superseded:
            return superseded
        if current == "running":
            keeper = _live_owner_elsewhere(str(job_dir), node_id, slurm_job_id)
            if keeper:
                return keeper
        try:
            errors = [f"SLURM state: {state}"]
            if exit_code:
                errors.append(f"exit_code={exit_code}")
            if elapsed:
                errors.append(f"elapsed={elapsed}")
            _record_ended_job(
                str(job_dir),
                node_id,
                slurm_job_id,
                {
                    "success": False,
                    "error_type": "SlurmJobFailed",
                    "code": f"slurm_{state.lower()}",
                    "message": f"SLURM state: {state}",
                    "errors": errors,
                    "warnings": [],
                    "context": {
                        "slurm_state": state,
                        "slurm_exit_code": exit_code,
                        "slurm_elapsed": elapsed,
                    },
                },
                tool="slurm",
                stdout_tail=stdout_tail,
                stderr_tail=stderr_tail,
                exit_code=exit_code,
            )
        except Exception as e:
            return f"could not fail node {node_id}: {e}"
        return None

    if state == "COMPLETED":
        _write_slurm_observation_event(
            str(job_dir),
            node_id,
            state,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            elapsed=elapsed,
            exit_code=exit_code,
        )
        if current == "completed":
            return None
        if current == "failed":
            return None
        superseded = _superseded_job(str(job_dir), node_id, slurm_job_id)
        if superseded:
            return superseded
        if current == "running":
            keeper = _live_owner_elsewhere(str(job_dir), node_id, slurm_job_id)
            if keeper:
                return keeper

        try:
            errors = [
                "SLURM state: COMPLETED",
                (
                    "DAG node did not record completion before the SLURM "
                    f"job exited (node_status={current!r}); treating as a zombie."
                ),
            ]
            _record_ended_job(
                str(job_dir),
                node_id,
                slurm_job_id,
                {
                    "success": False,
                    "error_type": "SlurmZombieJob",
                    "code": "slurm_completed_without_node_completion",
                    "message": "SLURM completed but the DAG node did not record completion.",
                    "errors": errors,
                    "warnings": [],
                    "context": {
                        "slurm_state": state,
                        "slurm_exit_code": exit_code,
                        "slurm_elapsed": elapsed,
                        "node_status": current,
                    },
                },
                tool="slurm",
                stdout_tail=stdout_tail,
                stderr_tail=stderr_tail,
                exit_code=exit_code,
            )
        except Exception as e:
            return f"could not fail zombie node {node_id}: {e}"
        return (
            f"node {node_id} marked failed: SLURM completed but the tool did "
            "not record node completion"
        )

    # Other non-terminal states: leave node.status alone.
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
