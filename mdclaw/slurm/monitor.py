"""SLURM Server - Generic SLURM job submission and management.

Provides tools for submitting, monitoring, and managing SLURM batch jobs.
These tools are MD-agnostic: they handle job scripts, submission, and log
retrieval for any workload (MD, structure prediction, analysis, etc.).

The job script content is written by Claude/user following skill instructions;
these tools only handle the SLURM layer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import (
    create_tool_not_available_error,
    create_validation_error,
    get_timeout,
)

from mdclaw._node import read_node
from mdclaw.slurm import _base, mps_group
from mdclaw.slurm._base import logger
from mdclaw.slurm.config import _validate_slurm_job_id
from mdclaw.slurm.states import TERMINAL_STATES, normalize_state
from mdclaw.slurm.node_sync import _slurm_job_in_queue, _sync_slurm_state_to_node
from mdclaw.slurm.tracker import _candidate_job_paths, _find_job_metadata, _find_record_by_job_id, _find_records_by_job_id, _get_jobs_path, _read_job_records, _tracker_io, _update_job_record


_STATUS_QUERY_ERRORS = (subprocess.SubprocessError, OSError, ValueError, TypeError, AttributeError)


def _normalize_reason(value) -> Optional[str]:
    """Slurm's pending/held reason as text, or None when it says nothing."""
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    text = str(value).strip()
    return None if text in ("", "None", "none") else text


def _controller_job(stdout: str, job_id: str) -> dict:
    """Read only the requested allocation, including Slurm's array-task identity."""
    for line in stdout.splitlines():
        fields = dict(re.findall(r"(?:^|\s)(\w+)=([^\s]+)", line))
        identity = fields.get("JobId")
        if fields.get("ArrayJobId") and fields.get("ArrayTaskId"):
            identity = f"{fields['ArrayJobId']}_{fields['ArrayTaskId']}"
        if identity != job_id or not fields.get("JobState"):
            continue
        return {
            "state": fields["JobState"], "elapsed": fields.get("RunTime"),
            "node": fields.get("NodeList"), "exit_code": fields.get("ExitCode"),
            "reason": _normalize_reason(fields.get("Reason")),
        }
    raise ValueError(f"No matching controller record for job {job_id}")


def _status_unavailable(result: dict, job_id: str, *, clients: dict, job_dir, output_dir, settled) -> dict:
    if any(clients.values()):
        message = f"Cannot determine current Slurm state for job {job_id}; no usable scheduler record."
        next_action = "Retry if Slurm is unavailable; if records expired, inspect DAG and logs separately."
    else:
        message = f"Cannot determine Slurm state for job {job_id}; no Slurm client (squeue/scontrol/sacct) is available."
        next_action = "Run on a Slurm host, or point MDCLAW_SLURM_PATH at the site's Slurm clients."
    result.update(success=False, state=None, state_source=None, exit_code=None, node=None,
                  elapsed=None, code="slurm_status_unavailable", message=message, next_action=next_action,
                  checked_at=datetime.now(timezone.utc).isoformat())
    result["errors"] = result["errors"] or [message]
    vanished = clients.get("squeue") and _slurm_job_in_queue(job_id) is False
    records = _job_records(result, job_id, job_dir=job_dir, output_dir=output_dir, settled=settled)
    rec = records[0] if records else None
    if rec and rec.get("checked_at"):
        result["last_observation"] = {
            "state": rec.get("status"), "exit_code": rec.get("exit_code"),
            "checked_at": rec["checked_at"], "state_source": rec.get("state_source"),
        }
    if vanished and records:
        _report_vanished_job(result, job_id, records, output_dir=output_dir)
    return result


def _report_vanished_job(result: dict, job_id: str, recs: list[dict], *, output_dir) -> None:
    """The job left the queue, no scheduler record says how it ended, and a
    node it was meant to run is still open.

    Normal on sites without accounting once ``MinJobAge`` expires the
    controller record. A node whose tool finished is already terminal and the
    result stays ``slurm_status_unavailable``; a node still queued/running
    under this job id was stranded (the job died before or outside the tool)
    and nothing else will ever move it. Retire the allocation, including
    grants on sealed leaders, but leave stage failures to the caller.
    """
    from mdclaw.slurm.node_sync import retire_allocation

    stranded = []
    retirement_failed = False
    for linked in recs:
        if not (linked.get("job_dir") and linked.get("node_id")):
            continue
        try:
            node = read_node(linked["job_dir"], linked["node_id"])
        except Exception:  # noqa: BLE001
            continue
        node_status = node.get("status")
        # A node since freed and resubmitted carries another job's id.
        metadata = node.get("metadata") or {}
        if str(metadata.get("slurm_job_id")) != job_id:
            continue
        try:
            retire_allocation(linked["job_dir"], metadata, job_id, "VANISHED")
        except (OSError, ValueError) as exc:
            retirement_failed = True
            result["warnings"].append(f"Cannot retire allocation {job_id}: {exc}. Retry check_job.")
        if node_status in ("completed", "failed"):
            continue
        stranded.append({"job_dir": linked["job_dir"], "node_id": linked["node_id"],
                         "node_status": node_status, "stderr_log": linked.get("stderr_log")})
    if retirement_failed or not stranded:
        return
    result["code"] = "slurm_job_vanished"
    result["stranded_nodes"] = stranded
    result["stderr_tail"] = _find_log_tail(job_id, log_type="stderr",
                                           rec=_job_level_log_record(recs[0]), output_dir=output_dir)
    names = ", ".join(f"{s['node_id']} ({s['node_status']})" for s in stranded)
    result["message"] = (
        f"Slurm job {job_id} left the queue with no scheduler record (accounting disabled or "
        f"expired), but its node(s) never finished: {names}. The job died before or outside the tool."
    )
    first = stranded[0]
    result["next_action"] = (
        f"Read stderr_tail (or {first['stderr_log']}), fix the cause, then free the node and "
        f"resubmit it: mdclaw update_workflow_state --job-dir {first['job_dir']} "
        f"--node-id {first['node_id']} --clear-slurm-metadata"
    )
    result["errors"] = [result["message"]]


def _elapsed_seconds(value) -> Optional[float]:
    """Slurm elapsed time: seconds (``squeue --json``) or ``[D-][HH:]MM:SS``."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        if text.isdigit():
            return float(text)
        days, _, clock = text.rpartition("-")
        parts = [float(p) for p in clock.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0.0)
        return float(days or 0) * 86400.0 + parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
    except ValueError:
        return None


def _hours(seconds: float) -> str:
    return f"{seconds / 3600.0:.1f} h"


def _time_budget_warnings(result: dict, recs: list[dict]) -> None:
    """A running job that will not finish inside its time limit, judged from
    progress the node itself records. Only ``fep`` nodes record per-unit wall
    times today (``fep_windows.json``); other nodes are skipped."""
    elapsed = _elapsed_seconds(result.get("elapsed"))
    if elapsed is None:
        return
    for rec in recs:
        if not (rec.get("job_dir") and rec.get("node_id") and rec.get("time_limit")):
            continue
        if not str(rec["node_id"]).startswith("fep_"):
            continue
        try:
            from mdclaw.fep.run import fep_time_budget
            from mdclaw.slurm.config import _slurm_time_seconds

            budget = fep_time_budget(rec["job_dir"], rec["node_id"], elapsed,
                                     _slurm_time_seconds(str(rec["time_limit"])))
        except Exception as exc:  # noqa: BLE001 - a progress estimate never fails the status check
            logger.debug("time budget estimate skipped for %s: %s", rec.get("node_id"), exc)
            continue
        if not budget:
            continue
        result.setdefault("time_budget", []).append(budget)
        if budget["will_exceed_time_limit"]:
            remaining = budget["windows_total"] - budget["windows_done"]
            result.setdefault("warnings", []).append(
                f"time_limit_risk: fep node {budget['node_id']}: {budget['windows_done']}/{budget['windows_total']} "
                f"windows in {_hours(elapsed)}; at this rate the remaining {remaining} need "
                f"~{_hours(budget['estimated_remaining_s'])} but the job's time limit leaves "
                f"{_hours(max(budget['time_limit_left_s'], 0.0))}. Finished windows stay in fep_windows.json if the job "
                "is killed: let it run and recover the rest with a new fep node under the same parent "
                f"(--restart-windows-file {budget['index_file']}, only the missing --lambda-indices), or cancel now "
                "and do the same with a longer --time-limit.")


def _read_tail(path: str | Path | None, *, lines: int = 50) -> Optional[str]:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    try:
        return "\n".join(p.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return None


def _find_log_tail(
    job_id: str,
    *,
    log_type: str,
    rec: Optional[dict],
    output_dir: Optional[str | Path] = None,
) -> Optional[str]:
    key = "stderr_log" if log_type == "stderr" else "stdout_log"
    ext = ".err" if log_type == "stderr" else ".out"
    if rec:
        tail = _read_tail(rec.get(key))
        if tail:
            return tail
    meta = _find_job_metadata(job_id)
    if meta:
        tail = _read_tail(meta.get(key))
        if tail:
            return tail

    search_dirs = [Path.cwd()]
    if output_dir:
        search_dirs.append(Path(output_dir))
    if rec and rec.get("output_dir"):
        search_dirs.append(Path(rec["output_dir"]))
    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for pattern in [f"slurm-{job_id}{ext}", f"*_{job_id}{ext}"]:
            matches = list(search_dir.glob(pattern))
            if matches:
                tail = _read_tail(matches[0])
                if tail:
                    return tail
    return None


def check_job(
    job_id: Optional[str] = None,
    job_dir: Optional[str] = None,
    output_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """Check the status of a SLURM job.

    Queries squeue, then scontrol, then sacct. Controller records permit
    completed-job lookup without accounting, but expire under MinJobAge.
    Unavailable records never imply completion; last_observation is historical.
    For terminal jobs, automatically retrieves stdout/stderr log tails when
    the tracker, metadata, or standard SLURM log names reveal the files.

    Args:
        job_id: SLURM job ID to check. Omitted with ``job_dir`` and
            ``node_id``: the node's own submission is checked. A node whose
            sbatch answer was lost (``slurm_submit_uncertain``) is settled
            first: the job the queue shows with the submission's marker is
            adopted (stamped and tracked) and checked, or, when the queue was
            listed and holds none, the node is freed for a new submission
            (``slurm_submit_not_found``).
        job_dir: Optional schema-v3 job directory used to find a tracker file
            even when the current working directory is different.
        output_dir: Optional SLURM output directory used to find tracker and
            metadata files independent of the current working directory.
        node_id: With ``job_dir`` and no ``job_id``: the node whose
            submission to check.

    Returns:
        dict with:
          - success: bool
          - job_id: str
          - state: str - RUNNING, PENDING, COMPLETED, FAILED, TIMEOUT, etc.
          - reason: str | None - Slurm's pending/held reason (e.g. Priority,
            Resources, JobHeldUser, launch_failed_requeued_held)
          - elapsed: str - Elapsed time
          - node: str - Node(s) allocated
          - exit_code: str - Exit code (for completed jobs)
          - state_source: str - squeue, scontrol or sacct
          - checked_at: str - UTC observation time
          - stdout_tail: str - Last 50 lines of stdout for terminal jobs
          - stderr_tail: str - Last 50 lines of stderr for terminal jobs
          - errors: list[str]
          - warnings: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "job_id": str(job_id),
        "state": None,
        "reason": None,
        "elapsed": None,
        "node": None,
        "exit_code": None,
        "state_source": None,
        "stdout_tail": None,
        "stderr_tail": None,
        "errors": [],
        "warnings": [],
    }
    settled = None
    if not job_id:
        if not (job_dir and node_id):
            return {**result, **create_validation_error(
                "job_id", "Pass --job-id, or --job-dir with --node-id for a node's submission.",
                expected="a Slurm job id, or a job_dir and node_id", actual="neither",
                code="missing_required_arguments")}
        from mdclaw.slurm.node_sync import settle_uncertain_submission

        settled = settle_uncertain_submission(job_dir, node_id)
        result["warnings"].extend(settled.get("warnings", ()))
        result["checked_at"] = datetime.now(timezone.utc).isoformat()
        if settled["outcome"] == "adopted":
            result["warnings"].append(
                f"Adopted Slurm job {settled['slurm_job_id']}: it carries the marker of the "
                f"submission of {node_id} whose sbatch answer was lost.")
            result["adopted_slurm_job_id"] = settled["slurm_job_id"]
        elif settled["outcome"] == "not_submitted":
            if revoked := settled.get("revoked"):
                message = (f"Registration of MPS job {revoked} stopped before all slots were stamped. "
                           "The group's grants were revoked and its reservations released.")
                return {**result, "code": "slurm_submit_failed", "message": message, "errors": [message],
                        "job_id": str(revoked),
                        "next_action": f"Cancel job {revoked} if still active, then retry submit_mps_job."}
            message = (f"The queue holds no job of the lost submission of {node_id}; the node is "
                       "free again (its reservation was cleared).")
            return {**result, "success": True, "state": "NOT_SUBMITTED",
                    "code": "slurm_submit_not_found", "message": message,
                    "next_action": (f"mdclaw submit_job --job-dir {job_dir} --node-id {node_id} "
                                    "--script ... (the same submission once more)")}
        elif settled["outcome"] == "unknown":
            message = (f"Could not tell whether the lost submission of {node_id} exists: "
                       f"{settled.get('error') or 'squeue did not answer'}; the reservation stays.")
            return {**result, "code": "slurm_status_unavailable", "message": message,
                    "errors": [message],
                    "next_action": settled.get("next_action") or
                    f"Retry: mdclaw check_job --job-dir {job_dir} --node-id {node_id}"}
        elif settled["outcome"] == "none":
            return {**result, **create_validation_error(
                "node_id", f"Node {node_id!r} has no Slurm submission to check.",
                expected="a node submitted with submit_job", actual="no slurm_job_id on the node",
                code="slurm_node_not_submitted")}
        job_id = settled["slurm_job_id"]
        result["job_id"] = str(job_id)
    job_id_error = _validate_slurm_job_id(str(job_id))
    if job_id_error:
        return {**result, **job_id_error}

    timeout = get_timeout("slurm")
    clients = {name: _base.check_external_tool(name) for name in ("squeue", "scontrol", "sacct")}

    def query(command):
        if not clients[command[0]]:
            raise FileNotFoundError(f"Slurm client {command[0]} is not available in the configured search path")
        return _base.run_command(command, timeout=timeout)

    # Each lookup only collects an observation; the tracker/DAG finalizer runs
    # once, outside the query error handling, so its own failures surface
    # instead of being mistaken for an unavailable scheduler.
    observation: Optional[dict] = None

    # Try squeue first (running/pending jobs)
    try:
        proc = query(["squeue", "--json", "-j", str(job_id)])
        data = json.loads(proc.stdout)
        jobs = data.get("jobs", [])
        if jobs:
            job = jobs[0]
            state = job.get("job_state", ["UNKNOWN"])
            if isinstance(state, list):
                state = state[0] if state else "UNKNOWN"
            time_info = job.get("time", {})
            elapsed = time_info.get("elapsed", "") if isinstance(time_info, dict) else time_info
            observation = {"state": str(state), "node": str(job.get("nodes", "")),
                           "elapsed": str(elapsed), "state_source": "squeue",
                           "reason": _normalize_reason(job.get("state_reason"))}

    except _STATUS_QUERY_ERRORS:
        # squeue --json may fail on old SLURM or if job is completed
        try:
            proc = query(["squeue", "-j", str(job_id), "-o", "%T %M %N %r"])
            lines = proc.stdout.strip().splitlines()
            if len(lines) > 1:
                parts = lines[1].split()
                observation = {"state": parts[0] if parts else "UNKNOWN",
                               "elapsed": parts[1] if len(parts) > 1 else None,
                               "node": parts[2] if len(parts) > 2 else None,
                               "reason": _normalize_reason(" ".join(parts[3:])) if len(parts) > 3 else None,
                               "state_source": "squeue"}
        except _STATUS_QUERY_ERRORS as exc:
            result["warnings"].append(f"squeue lookup unavailable: {exc}")

    # The controller retains recently completed jobs even without accounting.
    if observation is None:
        try:
            proc = query(["scontrol", "--oneliner", "show", "job", str(job_id)])
            observation = {**_controller_job(proc.stdout, str(job_id)), "state_source": "scontrol"}
        except _STATUS_QUERY_ERRORS as exc:
            result["warnings"].append(f"scontrol lookup unavailable: {exc}")

    # Try sacct for completed jobs
    if observation is None and not clients["sacct"]:
        result["errors"].append(f"Job {job_id} not in queue and sacct not available")
    elif observation is None:
        try:
            proc = query(["sacct", "--json", "-j", str(job_id)])
            data = json.loads(proc.stdout)
            jobs = data.get("jobs", [])
            if jobs:
                job = jobs[0]
                state = job.get("state", {}).get("current", ["UNKNOWN"])
                if isinstance(state, list):
                    state = state[0] if state else "UNKNOWN"
                exit_info = job.get("exit_code", {})
                exit_code = exit_info.get("return_code", "") if isinstance(exit_info, dict) else exit_info
                time_info = job.get("time", {})
                observation = {"state": str(state), "node": str(job.get("nodes", "")),
                               "exit_code": str(exit_code), "state_source": "sacct",
                               "elapsed": str(time_info.get("elapsed", "")) if isinstance(time_info, dict) else None}
            else:
                result["errors"].append(f"No records found for job {job_id}")

        except _STATUS_QUERY_ERRORS:
            # Fallback to text sacct
            try:
                proc = query(["sacct", "-j", str(job_id), "-o", "State,Elapsed,NodeList,ExitCode", "-n", "-P"])
                lines = proc.stdout.strip().splitlines()
                if lines:
                    parts = lines[0].split("|")
                    if len(parts) < 4 or not re.fullmatch(r"[A-Z_]+(?: .*|\+)?", parts[0]):
                        raise ValueError("Malformed sacct status record")
                    observation = {"state": parts[0], "elapsed": parts[1], "node": parts[2],
                                   "exit_code": parts[3], "state_source": "sacct"}
                else:
                    result["errors"].append(f"No sacct records for job {job_id}")
            except _STATUS_QUERY_ERRORS as e:
                result["errors"].append(f"sacct failed: {e}")

    if observation is None:
        return _status_unavailable(result, str(job_id), clients=clients, job_dir=job_dir,
                                   output_dir=output_dir, settled=settled)

    raw_state = observation.get("state")
    observation["state"] = normalize_state(raw_state)
    if raw_state is not None and str(raw_state).strip() != observation["state"]:
        observation["state_detail"] = str(raw_state).strip()
    result.update(observation, success=True)
    _check_job_finalize(result, str(job_id), job_dir=job_dir, output_dir=output_dir, settled=settled)
    return result


def _job_level_log_record(rec: Optional[dict]) -> Optional[dict]:
    """Return *rec* with the job's own log paths in ``stdout_log``/``stderr_log``.

    MPS records point their log fields at the slot's logs and keep the
    wrapper's under ``job_stdout_log`` / ``job_stderr_log``; the job-level
    tails reported by ``check_job`` come from the wrapper.
    """
    if not rec or rec.get("mps_slot") is None:
        return rec
    return {
        **rec,
        "stdout_log": rec.get("job_stdout_log") or rec.get("stdout_log"),
        "stderr_log": rec.get("job_stderr_log") or rec.get("stderr_log"),
    }


def _job_records(result: dict, job_id: str, *, job_dir, output_dir, settled) -> Optional[list[dict]]:
    """Resolve one allocation after a scheduler observation, including a missing record.

    None means the link changed or registration is provisional. In that case
    neither synchronization nor a stranded-node report is safe.
    """
    if settled and settled.get("provisional"):
        result.setdefault("warnings", []).append("MPS registration is in progress. Retry check_job to sync the group.")
        return None
    terminal = result.get("state") in TERMINAL_STATES
    # One Slurm job id normally maps to one tracker record. An MPS-packed job
    # (submit_mps_job) carries one record per DAG node, all sharing the id;
    # the first record stands in for job-level bookkeeping and every record
    # gets the state reflected onto its own node below.
    warnings = result.setdefault("warnings", [])
    recs = []
    # Only a node-directed query can recover the link without the tracker.
    with _tracker_io(warnings if settled and job_dir else None):
        recs = _find_records_by_job_id(job_id, job_dir=job_dir, output_dir=output_dir)
    if any("external" in r for r in recs) and (settled or any(r.get("node_id") for r in recs)):
        warnings.append(f"Job {job_id} has both external and DAG records. Verify the cluster and job ID "
                        "before synchronizing. Skipped tracker and node updates.")
        return None
    if settled and job_dir:
        # A node-directed check must also work after a partial JSONL append
        # or a change of working directory. Verify the leader again after
        # the scheduler query. Never promote a packed follower to a leader.
        from mdclaw.slurm.node_sync import _register_stamp, _stamped_job_record

        jd = str(Path(job_dir).resolve())
        leader = settled["node_id"]
        metadata = read_node(jd, leader).get("metadata") or {}
        intent = (metadata.get("slurm_registration") or {}).get("intent")
        if str(metadata.get("slurm_job_id")) != job_id or intent != settled["intent"]:
            result.setdefault("warnings", []).append(f"Submission changed while checking {leader}, sync skipped.")
            return None
        if not any(r.get("job_dir") == jd and r.get("node_id") == leader for r in recs):
            if terminal and result.get("success") and intent:
                _register_stamp(jd, leader, metadata, replay=True, ended_job_id=job_id, warnings=warnings)
            recs.append(_stamped_job_record(jd, leader, metadata))
    mps_group.expand_records(recs, job_id, warnings)
    return recs


def _check_job_finalize(
    result: dict,
    job_id: str,
    *,
    job_dir: Optional[str | Path] = None,
    output_dir: Optional[str | Path] = None,
    settled: Optional[dict] = None,
) -> None:
    """Shared tail of :func:`check_job`: capture stderr tail for failures,
    update the JSONL tracker, and reflect SLURM state onto any linked DAG
    node. Called from every exit point of :func:`check_job` so queue-hit
    (RUNNING/PENDING via squeue) and archive-hit (COMPLETED/FAILED via
    scontrol/sacct) paths both sync consistently.
    """
    recs = _job_records(result, job_id, job_dir=job_dir, output_dir=output_dir, settled=settled)
    if recs is None:
        return
    terminal = result.get("state") in TERMINAL_STATES
    warnings = result.setdefault("warnings", [])
    rec = recs[0] if recs else None
    tail_rec = _job_level_log_record(rec)

    result["checked_at"] = datetime.now(timezone.utc).isoformat()
    if not terminal:
        result["exit_code"] = None
    if terminal:
        if not result.get("stderr_tail"):
            result["stderr_tail"] = _find_log_tail(
                job_id,
                log_type="stderr",
                rec=tail_rec,
                output_dir=output_dir,
            )
        if not result.get("stdout_tail"):
            result["stdout_tail"] = _find_log_tail(
                job_id,
                log_type="stdout",
                rec=tail_rec,
                output_dir=output_dir,
            )

    # Update job tracker
    if not (result.get("success") and result.get("state")):
        return

    updates = {"status": result["state"], "state_source": result.get("state_source"),
               "exit_code": result.get("exit_code")}
    if result.get("node"):
        updates["node"] = result["node"]
    if result.get("elapsed"):
        updates["elapsed"] = result["elapsed"]
    linked_nodes = [r for r in recs if r.get("job_dir") and r.get("node_id")]
    with _tracker_io(warnings if linked_nodes else None):
        _update_job_record(
            job_id,
            updates,
            job_dir=job_dir or (rec or {}).get("job_dir"),
            output_dir=output_dir or (rec or {}).get("output_dir"),
        )

    if result.get("state") == "RUNNING":
        _time_budget_warnings(result, recs)

    # Reflect SLURM state onto every linked DAG node. A node packed into an
    # MPS job has its own per-slot logs; those are the evidence it records,
    # falling back to the job-level tails when the slot never wrote any.
    for linked in linked_nodes:
        stdout_tail = result.get("stdout_tail")
        stderr_tail = result.get("stderr_tail")
        if terminal and linked.get("mps_slot") is not None:
            stdout_tail = _read_tail(linked.get("stdout_log")) or stdout_tail
            stderr_tail = _read_tail(linked.get("stderr_log")) or stderr_tail
        sync_err = _sync_slurm_state_to_node(
            linked["job_dir"],
            linked["node_id"],
            str(result["state"]),
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            elapsed=result.get("elapsed"),
            exit_code=result.get("exit_code"),
            slurm_job_id=job_id,
        )
        if sync_err:
            result.setdefault("warnings", []).append(sync_err)


def list_jobs(all_users: bool = False) -> dict:
    """List SLURM jobs for the current user.

    Args:
        all_users: If True, list jobs from all users.

    Returns:
        dict with:
          - success: bool
          - jobs: list[dict] - Job summaries with job_id, name, state, etc.
          - total: int
          - errors: list[str]
          - warnings: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "jobs": [],
        "total": 0,
        "errors": [],
        "warnings": [],
    }

    if not _base.check_external_tool("squeue"):
        return {**result, **create_tool_not_available_error("squeue", "SLURM is not installed.")}

    timeout = get_timeout("slurm")
    cmd = ["squeue", "--json"]
    if not all_users:
        user = os.getenv("USER", os.getenv("LOGNAME", ""))
        if user:
            cmd.extend(["-u", user])

    try:
        proc = _base.run_command(cmd, timeout=timeout)
        data = json.loads(proc.stdout)
        jobs_data = data.get("jobs", [])

        for j in jobs_data:
            state = j.get("job_state", ["UNKNOWN"])
            if isinstance(state, list):
                state = state[0] if state else "UNKNOWN"

            result["jobs"].append({
                "job_id": str(j.get("job_id", "")),
                "name": j.get("name", ""),
                "state": str(state),
                "partition": j.get("partition", ""),
                "time": str(j.get("time", {}).get("elapsed", "")) if isinstance(j.get("time"), dict) else "",
                "nodes": j.get("nodes", ""),
            })

        result["total"] = len(result["jobs"])
        result["success"] = True

    except (subprocess.CalledProcessError, json.JSONDecodeError):
        # Fallback to text output
        try:
            text_cmd = ["squeue", "-o", "%i %j %T %P %M %D"]
            if not all_users:
                user = os.getenv("USER", os.getenv("LOGNAME", ""))
                if user:
                    text_cmd.extend(["-u", user])

            proc = _base.run_command(text_cmd, timeout=timeout)
            lines = proc.stdout.strip().splitlines()
            for line in lines[1:]:  # skip header
                parts = line.split()
                if len(parts) >= 4:
                    result["jobs"].append({
                        "job_id": parts[0],
                        "name": parts[1],
                        "state": parts[2],
                        "partition": parts[3],
                        "time": parts[4] if len(parts) > 4 else "",
                        "nodes": parts[5] if len(parts) > 5 else "",
                    })

            result["total"] = len(result["jobs"])
            result["success"] = True

        except subprocess.CalledProcessError as e:
            result["errors"].append(f"squeue failed: {e}")

    return result


def cancel_job(job_id: str) -> dict:
    """Cancel a SLURM job.

    Args:
        job_id: SLURM job ID to cancel.

    Returns:
        dict with:
          - success: bool
          - job_id: str
          - message: str
          - errors: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "job_id": str(job_id),
        "message": None,
        "errors": [],
    }
    job_id_error = _validate_slurm_job_id(str(job_id))
    if job_id_error:
        return {**result, **job_id_error}

    if not _base.check_external_tool("scancel"):
        return {**result, **create_tool_not_available_error("scancel", "SLURM is not installed.")}

    timeout = get_timeout("slurm")
    try:
        _base.run_command(["scancel", str(job_id)], timeout=timeout)
        result["success"] = True
        result["message"] = f"Job {job_id} cancelled successfully"
    except subprocess.CalledProcessError as e:
        result["errors"].append(f"scancel failed: {e.stderr or str(e)}")

    return result


def check_job_log(
    job_id: str,
    log_type: str = "stderr",
    tail_lines: int = 100,
    job_dir: Optional[str] = None,
    output_dir: Optional[str] = None,
) -> dict:
    """Read log file for a SLURM job.

    Searches for log files using job metadata or SLURM default naming patterns.

    Args:
        job_id: SLURM job ID.
        log_type: "stderr" or "stdout" (default: stderr).
        tail_lines: Number of lines to return from the end (default: 100).
        job_dir: Optional schema-v3 job directory used to find the tracker.
        output_dir: Optional SLURM output directory used to find logs.

    Returns:
        dict with:
          - success: bool
          - job_id: str
          - log_type: str
          - log_file: str - Path to the log file found
          - content: str - Tail of log file
          - total_lines: int
          - errors: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "job_id": str(job_id),
        "log_type": log_type,
        "log_file": None,
        "content": None,
        "total_lines": 0,
        "errors": [],
    }
    job_id_error = _validate_slurm_job_id(str(job_id))
    if job_id_error:
        return {**result, **job_id_error}

    log_path = None
    key = "stderr_log" if log_type == "stderr" else "stdout_log"

    rec = _find_record_by_job_id(job_id, job_dir=job_dir, output_dir=output_dir)
    if rec:
        candidate = rec.get(key)
        if candidate and Path(candidate).exists():
            log_path = Path(candidate)

    # Try metadata first
    meta = _find_job_metadata(str(job_id))
    if not log_path and meta:
        candidate = meta.get(key)
        if candidate and Path(candidate).exists():
            log_path = Path(candidate)

    # Fallback: search common patterns
    if not log_path:
        ext = ".err" if log_type == "stderr" else ".out"
        patterns = [
            f"slurm-{job_id}{ext}",
            f"*_{job_id}{ext}",
            f"*{job_id}*{ext}",
        ]
        search_dirs = [Path.cwd()]
        if output_dir:
            search_dirs.append(Path(output_dir))
        if rec and rec.get("output_dir"):
            search_dirs.append(Path(rec["output_dir"]))
        for search_dir in search_dirs:
            for pattern in patterns:
                matches = list(search_dir.glob(pattern))
                if matches:
                    log_path = matches[0]
                    break
            if log_path:
                break

        # Also check subdirectories one level deep
        if not log_path:
            for search_dir in search_dirs:
                if not search_dir.exists():
                    continue
                for subdir in search_dir.iterdir():
                    if not subdir.is_dir() or subdir.name.startswith("."):
                        continue
                    for pattern in patterns:
                        matches = list(subdir.glob(pattern))
                        if matches:
                            log_path = matches[0]
                            break
                    if log_path:
                        break
                if log_path:
                    break

    if not log_path:
        result["errors"].append(
            f"No {log_type} log found for job {job_id}. "
            f"Checked job_metadata.json and common SLURM log patterns."
        )
        return result

    try:
        all_lines = log_path.read_text().splitlines()
        result["total_lines"] = len(all_lines)
        result["content"] = "\n".join(all_lines[-tail_lines:])
        result["log_file"] = str(log_path)
        result["success"] = True
    except OSError as e:
        result["errors"].append(f"Failed to read log file {log_path}: {e}")

    return result


def list_tracked_jobs(
    sync: bool = False,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """List all tracked jobs from the local JSONL job log.

    Reads .mdclaw_jobs.jsonl which is automatically maintained by submit_job,
    submit_array_job, and check_job. Unlike list_jobs (which queries SLURM
    directly), this shows the full history including completed and old jobs.
    Records that were submitted through node-aware paths also carry
    ``job_dir`` and ``node_id`` fields so the linkage to the DAG is
    visible without a separate lookup.

    Args:
        sync: If True, query SLURM for current status of non-terminal jobs
            and update the tracker. Default: False.
        job_dir: Optional filter — return only records whose ``job_dir``
            (resolved absolute path) matches.
        node_id: Optional filter — return only records whose ``node_id``
            matches. Typically combined with ``job_dir``.

    Returns:
        dict with:
          - success: bool
          - jobs: list[dict] - Matching tracked jobs (newest first). Each
            record carries the keys it was stamped with, including
            ``job_dir`` / ``node_id`` / ``parent_job_id`` / ``array_task_id``
            when the submission was node-linked or part of an array.
          - total: int - Number of matching records
          - tracker_file: str - Path to the JSONL file
          - errors: list[str]
    """
    result: dict[str, Any] = {
        "success": False,
        "jobs": [],
        "total": 0,
        "tracker_file": str(_get_jobs_path(job_dir) if job_dir else _get_jobs_path()),
        "tracker_files": [
            str(p) for p in _candidate_job_paths(job_dir=job_dir)
        ],
        "stranded_jobs": [],
        "warnings": [],
        "errors": [],
    }

    records = _read_job_records(job_dir=job_dir)
    if not records:
        result["success"] = True
        return result

    # Optionally sync status with SLURM (check_job updates the JSONL)
    if sync:
        terminal = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY"}
        # An MPS-packed job has one record per node under one job id; one
        # check_job call syncs all of them, so ask Slurm once per id.
        checked: set[str] = set()
        for rec in records:
            job_id = rec.get("job_id")
            if rec.get("status") not in terminal and job_id and job_id not in checked:
                checked.add(job_id)
                try:
                    checked_job = check_job(
                        job_id,
                        job_dir=rec.get("job_dir"),
                        output_dir=rec.get("output_dir"),
                    )
                except Exception:
                    continue
                if checked_job.get("code") == "slurm_job_vanished":
                    result["stranded_jobs"].append({
                        "job_id": job_id, "stranded_nodes": checked_job["stranded_nodes"],
                        "next_action": checked_job.get("next_action"),
                    })
                    result["warnings"].append(checked_job["message"])
                elif checked_job.get("code") == "slurm_status_unavailable":
                    result["warnings"].append(checked_job.get("message") or f"no Slurm state for job {job_id}")
                result["warnings"].extend(w for w in checked_job.get("warnings") or []
                                          if str(w).startswith("time_limit_risk:"))
        # Re-read after sync
        records = _read_job_records(job_dir=job_dir)

    # Filters
    if job_dir is not None:
        jd_abs = str(Path(job_dir).resolve())
        records = [r for r in records if r.get("job_dir") == jd_abs]
    if node_id is not None:
        records = [r for r in records if r.get("node_id") == node_id]

    result["jobs"] = list(reversed(records))  # newest first
    result["total"] = len(records)
    result["success"] = True
    return result


# =============================================================================
# Tool Registry
# =============================================================================
