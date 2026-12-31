"""``run_rounds``: advance a sampling scheme round by round, from the DAG alone.

One round: run every pending segment of the current round (retrying a failed
replica with a new seed, up to ``MAX_ATTEMPTS``), let the policy plan the
next round (the built-in ``replicas`` rule, or the scheme's analyze tool run
on a policy node whose parents are the round's segments), then create the
next round's segments from that plan. Nothing is kept in memory between
calls: a killed driver resumes from ``progress.json`` and the node records.

Two executors run the segments:

- ``local``: each segment's stage tool is called in this process, one after
  another (one GPU job runs the whole scheme).
- ``mps``: the pending segments are submitted as tasks of ``submit_mps_job``
  (several segments share one GPU under NVIDIA MPS, the throughput of a
  small system), the driver waits for the Slurm job(s) and runs the policy
  through the ``mdclaw`` launcher. The driver itself runs on the host (it
  needs ``sbatch``): the launcher routes ``run_rounds --executor mps`` to
  the host Python.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import inspect
import json
import math
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import setup_logger
from mdclaw._event import write_event
from mdclaw.node.io import _read_artifact_from_node, _read_node_json
from mdclaw.node.owner import STALE_SECONDS
from mdclaw.rounds.plan import (
    NEXT_ROUND_ARTIFACT,
    first_round_plan,
    replicas_plan,
    validate_next_round,
)
from mdclaw.rounds.scheme import (
    MAX_ATTEMPTS,
    REPLICAS_POLICY,
    RoundsError,
    _error,
    _validate_start_nodes,
    aggregate_time,
    check_scheme_snapshot,
    completed_segments,
    policy_node_id,
    read_scheme,
    resolve_tool,
    scheme_next,
    scheme_segment_temperature,
    scheme_state,
    segment_duration,
    segment_label,
    segment_node_id,
    segment_scheme_metadata,
    segment_seed,
)
from mdclaw.slurm.states import TERMINAL_STATES as _SLURM_TERMINAL, normalize_state

logger = setup_logger(__name__)

EXECUTORS = ("local", "mps")
MAX_AUTO_SEGMENTS_PER_TASK = 8
_OPEN_STATUSES = frozenset({"queued", "running"})
# Test seams: the Slurm submission, the job poll, the release/cancel of a held
# job, the policy call and the wait.
_SUBMIT_MPS = None
_CHECK_JOB = None
_SLURM_ACTION = None
_HELD_RELEASES = 2       # releases of a launch-failed held job before it is cancelled
_POLICY_MODE = None      # None: choose by interpreter; "inprocess" | "launcher"
_SLEEP = time.sleep


class _ResumeError(RoundsError):
    """Keep the monitor's recovery step while routing retries through run_rounds."""

    def __init__(self, result: dict):
        code = "rounds_slurm_unavailable" if result.get("code") == "slurm_status_unavailable" else "rounds_job_invalid"
        super().__init__(code, result.get("message") or f"Cannot reconcile submission: {result.get('errors')}")
        self.action = result.get("next_action") or "Inspect the submission."
        if result.get("code") == "slurm_submit_failed" and result.get("job_id"):
            self.action = f"If still active, cancel the revoked job with mdclaw cancel_job --job-id {result['job_id']}."


def _poll_leader(node_id: str, metadata: dict) -> Optional[str]:
    """Use a group receipt to recover even if every tracker append failed."""
    receipt = metadata.get("slurm_registration") or {}
    return node_id if metadata.get("slurm_submission_group") or receipt.get("group") else None


def _check_submission(job_dir: str, output_dir: str, node_id: str) -> dict:
    """The same node-directed reconciliation applies before and after the first stamp."""
    from mdclaw.slurm.monitor import check_job

    result = (_CHECK_JOB or check_job)(node_id=node_id, job_dir=job_dir, output_dir=output_dir) or {}
    if result.get("code") in {"slurm_submit_failed", "slurm_node_not_submitted"}:
        raise _ResumeError(result)
    return result


def _seal_failure(job_dir: str, node_id: str, message: str, code: Optional[str]) -> None:
    """Retry a transient write while still holding the original claim."""
    from mdclaw.node.failure import record_started_failure

    result = {"success": False, "code": code, "errors": [message]}
    recorded = record_started_failure(job_dir, node_id, result)
    if recorded.get("success") and recorded.get("node_status") == "failed":
        return
    reason = recorded.get("node_recording_error") or "failure not confirmed"
    raise RoundsError(code="rounds_job_invalid", message=f"Cannot seal {node_id}: {reason}")


def _fail_ended_segment(job_dir: str, node_id: str, job_id: str, code: str, message: str) -> None:
    """A host-side fallback can only seal a segment of the job it waited for."""
    from mdclaw.node.lifecycle import NodeAlreadyRunningError
    from mdclaw.slurm.node_sync import _record_ended_job

    try:
        _record_ended_job(job_dir, node_id, job_id, {"success": False, "code": code, "errors": [message]},
                          tool="slurm")
    except NodeAlreadyRunningError as exc:
        raise RoundsError(code="rounds_round_in_progress", message=str(exc)) from exc
    except OSError as exc:
        raise RoundsError(code="rounds_job_invalid", message=f"Cannot seal {node_id}: {exc}") from exc


def _stage_args_to_flags(stage_args: dict, stage_fn=None) -> list[str]:
    """CLI flags for a stage tool's keyword arguments (JSON for structures).

    A ``list[str]`` parameter is an argparse ``nargs='+'`` option, so its
    elements follow the flag one by one; a JSON string there would arrive as a
    one-element list holding the JSON text. The stage tool's annotations say
    which lists those are; without them a list of plain strings is taken as one.
    """
    from mdclaw._cli import _is_list_of_str

    hints: dict[str, Any] = {}
    if stage_fn is not None:
        try:
            hints = {name: param.annotation
                     for name, param in inspect.signature(stage_fn).parameters.items()}
        except (TypeError, ValueError):
            hints = {}
    flags: list[str] = []
    for key, value in (stage_args or {}).items():
        if value is None:
            continue
        flag = "--" + str(key).replace("_", "-")
        if isinstance(value, bool):
            flags.extend([flag, "true" if value else "false"])
        elif isinstance(value, list) and value and (
                _is_list_of_str(hints[key]) if key in hints
                else all(isinstance(item, str) for item in value)):
            flags.extend([flag, *(str(item) for item in value)])
        elif isinstance(value, (dict, list)):
            flags.extend([flag, json.dumps(value)])
        else:
            flags.extend([flag, str(value)])
    return flags


def _launcher_path() -> Optional[Path]:
    """``bin/mdclaw`` of this checkout / plugin, when it exists."""
    import mdclaw

    root = Path(mdclaw.__file__).resolve().parents[1]
    launcher = root / "bin" / "mdclaw"
    return launcher if launcher.is_file() else None


class _Driver:
    """The per-call state of ``run_rounds``; everything durable is in the DAG."""

    def __init__(self, job_dir: str, scheme: dict, *, executor: str, platform: Optional[str],
                 device_index: Optional[str], mps_tasks_per_gpu: int, mps_gpus: int,
                 mps_time_limit: str, mps_poll_seconds: float, slurm_output_dir: Optional[str],
                 mps_segments_per_task: Optional[int] = None, mps_max_jobs: int = 8):
        self.job_dir = str(Path(job_dir).resolve())
        self.scheme = scheme
        self.scheme_id = scheme["scheme_id"]
        self.executor = executor
        self.stage_fn = None
        self.policy_fn = None
        if executor == "local":
            self.stage_fn, _ = resolve_tool(scheme["stage_tool"])
            if scheme["policy"] != REPLICAS_POLICY:
                self.policy_fn, _ = resolve_tool(scheme["policy"])
        # Every segment is run with an explicit temperature_kelvin: the one
        # setup_rounds pinned from the start nodes (300 K for a scheme
        # recorded before it did). Left to run_production's inheritance, a
        # continued walker would take its parent segment's temperature and a
        # recycled one its basis node's, and a running scheme would change
        # temperature under its walkers.
        self.segment_temperature = scheme_segment_temperature(scheme, self.stage_fn)
        self.platform = platform
        self.device_index = device_index
        self.mps_tasks_per_gpu = max(1, int(mps_tasks_per_gpu))
        self.mps_gpus = max(1, int(mps_gpus))
        self.mps_segments_per_task = None if mps_segments_per_task is None else max(1, int(mps_segments_per_task))
        self.mps_max_jobs = max(1, int(mps_max_jobs))
        self.mps_time_limit = mps_time_limit
        self.mps_poll_seconds = max(5.0, float(mps_poll_seconds))
        self.slurm_output_dir = str(Path(slurm_output_dir).resolve()) if slurm_output_dir else str(
            Path(self.job_dir) / "slurm")
        self.segments_run = 0
        self.failures: list[dict] = []
        self.recovered: list[dict] = []
        self.slurm_jobs: list[dict] = []
        self.warnings: list[str] = []
        self._held: dict[str, int] = {}
        # A completed policy's next_round artifact is immutable. Cache only
        # its replica ids, so a large WE run reads each past plan once.
        self._policy_members: dict[str, set[int]] = {}

    # ------------------------------------------------------------------ state

    def checked_state(self) -> dict:
        """Validate the index against the plans before executing or advancing it."""
        from mdclaw.node import publication
        from mdclaw.node.progress import rebuild_progress_index

        if publication.pending(Path(self.job_dir)):
            repair = rebuild_progress_index(self.job_dir)
            if not repair["success"]:
                raise RoundsError(code="rounds_round_incomplete", message=str(repair["errors"]))
        # A competing driver may already have published a replacement's round.
        state = scheme_state(self.job_dir, self.scheme_id, repair_index=True, expected_scheme=self.scheme)
        expected = set(range(1, self.scheme["start"]["n_replicas"] + 1))
        for index, summary in enumerate(state["rounds"], start=1):
            actual = set(summary["latest"])
            if summary["round"] != index or actual != expected:
                raise RoundsError(
                    code="rounds_round_incomplete",
                    message=(f"Round {index} does not match its plan. Indexed round {summary['round']}, "
                             f"missing replicas {sorted(expected - actual)[:10]}, "
                             f"unexpected replicas {sorted(actual - expected)[:10]}."),
                )
            if index == state["current_round"]:
                break
            done = completed_segments(summary)
            if len(done) + summary["n_retired"] != len(expected):
                raise RoundsError(code="rounds_round_incomplete", message=f"Round {index} has unfinished replicas.")
            if self.scheme["policy"] == REPLICAS_POLICY:
                expected = set(done)
                continue
            policy = summary.get("policy") or {}
            if policy.get("status") != "completed":
                raise RoundsError(code="rounds_round_incomplete", message=f"Round {index} has no completed policy.")
            node_id = policy["node_id"]
            if node_id not in self._policy_members:
                plan = self._read_plan(index, node_id)
                self._policy_members[node_id] = set() if plan["stop"] else {c["replica"] for c in plan["children"]}
            expected = self._policy_members[node_id]
        return state

    def round_summary(self, round_index: int) -> dict:
        for summary in self.checked_state()["rounds"]:
            if summary["round"] == round_index:
                return summary
        raise RoundsError(code="rounds_round_incomplete",
                          message=f"round {round_index} of scheme {self.scheme_id!r} has no segments")

    def _node_status(self, node_id: str) -> Optional[str]:
        return (_read_node_json(self.job_dir, node_id) or {}).get("status")

    def _node_exists(self, node_id: str) -> bool:
        # A settled read, not is_file(): another host's rename of node.json
        # can hide it for a moment on a shared file system.
        return _read_node_json(self.job_dir, node_id) is not None

    # --------------------------------------------------------------- creation

    @staticmethod
    def _check_creation(result: dict, node_id: str) -> None:
        if result.get("success"):
            return
        if result.get("code") == "rounds_scheme_closed":
            raise RoundsError(code="rounds_scheme_closed", message=result["message"])
        raise RoundsError(
            code="rounds_create_failed",
            message=f"{node_id}: {result.get('code')}: {result.get('error') or result.get('message')}",
        )

    def create_segments(self, round_index: int, plan: dict, policy_node: Optional[str]) -> list[str]:
        """Create the segments of ``round_index`` from a plan; idempotent.
        The round goes into the index in one write (``_create_nodes_bulk``):
        one node at a time, the 26k-node index of a long scheme was rewritten
        per segment and the driver's own work took most of a round."""
        from mdclaw.node.lifecycle import _create_nodes_bulk

        specs: list[dict] = []
        for child in plan["children"]:
            node_id = segment_node_id(self.scheme_id, round_index, child["replica"])
            if self._node_exists(node_id):
                continue
            seed = child["random_seed"] or segment_seed(self.scheme["seed"], round_index, child["replica"])
            specs.append(self._segment_spec(
                node_id, round_index, child["replica"], 0, seed,
                parent=child["parent_node_id"], start=child["start_node_id"],
                weight=child["weight"], conditions=child["conditions"], extra=child["extra"],
                policy_node=policy_node, retry_of=None,
            ))
        if len(specs) != len(plan["children"]):
            indexed = self.checked_state()["current_round"]
            if indexed is None or indexed < round_index:
                raise RoundsError(code="rounds_round_incomplete",
                                  message=f"Round {round_index} has segments missing from the index.")
        created: list[str] = []
        if specs:
            try:
                outcomes = _create_nodes_bulk(
                    self.job_dir, specs, validate_progress=lambda progress: check_scheme_snapshot(progress, self.scheme),
                )
            except ValueError as exc:
                raise RoundsError(code="rounds_job_invalid", message=str(exc)) from exc
            except OSError as exc:
                raise RoundsError(code="rounds_round_incomplete",
                                  message=f"Round {round_index} publication interrupted: {exc}") from exc
            for result in outcomes:
                self._check_creation(result, result.get("existing_node_id") or result.get("node_id") or "segment")
                created.append(result["node_id"])
        if created:
            write_event(
                self.job_dir, policy_node or self.scheme["start"]["node_ids"][0], "round_created",
                details={"scheme_id": self.scheme_id, "round": round_index,
                         "segments": created, "policy_node_id": policy_node},
            )
        return created

    def _segment_spec(self, node_id: str, round_index: int, replica: int, attempt: int,
                      seed: int, *, parent: Optional[str], start: Optional[str],
                      weight: Optional[float], conditions: dict, extra: Optional[dict],
                      policy_node: Optional[str], retry_of: Optional[str]) -> dict:
        """The create_node keyword arguments of one segment."""
        scheme_meta = {
            "scheme_id": self.scheme_id,
            "role": "segment",
            "round": round_index,
            "replica": replica,
            "attempt": attempt,
            "random_seed": seed,
            "parent_segment": parent,
            "start_node_id": start,
            "weight": weight,
            "policy_node_id": policy_node,
            "retry_of": retry_of,
        }
        if extra:
            scheme_meta["extra"] = extra
        spec: dict[str, Any] = {
            "node_type": "prod",
            "label": segment_label(self.scheme_id, round_index, replica),
            "conditions": {**self.scheme.get("segment_conditions", {}), **conditions, "random_seed": seed},
            "dependency_node_ids": [policy_node] if policy_node else None,
            "_node_id": node_id,
            "_metadata": {"scheme": scheme_meta},
        }
        if parent:
            spec["continue_from"] = parent
        else:
            spec["parent_node_ids"] = [start]
        return spec

    def _create_segment(self, node_id: str, round_index: int, replica: int, attempt: int,
                        seed: int, *, parent: Optional[str], start: Optional[str],
                        weight: Optional[float], conditions: dict, extra: Optional[dict],
                        policy_node: Optional[str], retry_of: Optional[str]) -> str:
        from mdclaw._node import create_node

        spec = self._segment_spec(node_id, round_index, replica, attempt, seed, parent=parent, start=start,
                                  weight=weight, conditions=conditions, extra=extra,
                                  policy_node=policy_node, retry_of=retry_of)
        result = create_node(self.job_dir, **spec)
        self._check_creation(result, node_id)
        return node_id

    def _retry_segment(self, failed_id: str, round_index: int, replica: int, attempt: int) -> str:
        meta = segment_scheme_metadata(self.job_dir, failed_id)
        node = _read_node_json(self.job_dir, failed_id) or {}
        conditions = {k: v for k, v in (node.get("conditions") or {}).items() if k != "random_seed"}
        seed = segment_seed(self.scheme["seed"], round_index, replica, attempt)
        node_id = segment_node_id(self.scheme_id, round_index, replica, attempt)
        logger.warning("rounds: %s failed; retrying as %s with seed %d", failed_id, node_id, seed)
        return self._create_segment(
            node_id, round_index, replica, attempt, seed,
            parent=meta.get("parent_segment"), start=meta.get("start_node_id"),
            weight=meta.get("weight"), conditions=conditions, extra=meta.get("extra"),
            policy_node=meta.get("policy_node_id"), retry_of=failed_id,
        )

    # ------------------------------------------------------------ propagation

    def propagate(self, round_index: int) -> dict:
        """Run the round's pending segments until every replica is completed."""
        while True:
            summary = self.round_summary(round_index)
            latest = summary["latest"]
            busy = [r for _, r in sorted(latest.items()) if r["status"] in _OPEN_STATUSES]
            if busy:
                if self._seal_stale(busy, round_index):
                    continue                      # sealed failed; retried below
                if self.executor == "mps":
                    # A previous driver submitted them; wait for their jobs.
                    self._wait_for_nodes([r["node_id"] for r in busy], round_index)
                    continue
                raise RoundsError(code="rounds_round_in_progress",
                                  message=self._in_progress_message(round_index, busy))
            pending = [r["node_id"] for _, r in sorted(latest.items()) if r["status"] == "pending"]
            failed = [(w, r) for w, r in sorted(latest.items())
                      if r["status"] == "failed" and not r.get("retired")]
            if not pending and not failed:
                return summary
            if pending:
                if self._wait_for_packed_followers(summary, pending):
                    continue  # the worker may have finished the remaining segments
                if self.executor == "mps":
                    if self._reconcile_pending(pending):
                        continue  # adoption or release invalidated the round snapshot
                    self._run_segments_mps(round_index, pending)
                else:
                    for node_id in pending:
                        self._run_segment(node_id)
            summary = self.round_summary(round_index)
            for replica, record in sorted(summary["latest"].items()):
                if record["status"] != "failed" or record.get("retired"):
                    continue
                if record["attempt"] + 1 >= MAX_ATTEMPTS:
                    raise RoundsError(
                        code="rounds_replica_unstable",
                        message=(f"replica {replica} of round {round_index} failed {MAX_ATTEMPTS} "
                                 f"attempts in a row (last: {record['node_id']})"),
                    )
                self._retry_segment(record["node_id"], round_index, replica, record["attempt"] + 1)

    def _call_tool(self, fn, kwargs: dict, node_id: str) -> dict:
        try:
            result = fn(**kwargs)
        except Exception as exc:  # noqa: BLE001 - a crashed tool must not take the round down
            logger.error("rounds: %s raised %s: %s", node_id, type(exc).__name__, exc)
            result = {"success": False, "code": "unhandled_exception",
                      "message": f"{type(exc).__name__}: {exc}", "errors": [str(exc)]}
        except BaseException as exc:
            if self._node_status(node_id) == "running":
                try:
                    _seal_failure(self.job_dir, node_id, str(exc) or type(exc).__name__, "unhandled_exception")
                except Exception:
                    logger.exception("Could not seal interrupted node %s", node_id)
            raise
        if not isinstance(result, dict):
            result = {"success": False, "code": "unhandled_exception",
                      "message": f"tool returned {type(result).__name__}, not a result dict"}
        if self._node_status(node_id) == "running":
            # The tool exited without sealing its node (an exception past
            # begin_node); seal it so the round can retry instead of waiting.
            _seal_failure(self.job_dir, node_id, result.get("message") or "stage tool exited without sealing the node",
                          result.get("code"))
        return result

    @contextmanager
    def _own_pending(self, node_id: str, role: str):
        """A pending status may already belong to a worker in preflight."""
        from mdclaw.node.lifecycle import NodeAlreadyRunningError, NodeSealedError, SchemeClosedError, _node_reservation

        try:
            with _node_reservation(self.job_dir, node_id, rounds_owner=(self.executor, self.scheme_id, role)):
                yield
        except SchemeClosedError as exc:
            raise RoundsError(code="rounds_scheme_closed", message=str(exc)) from exc
        except (NodeAlreadyRunningError, NodeSealedError) as exc:
            raise RoundsError(code="rounds_round_in_progress", message=str(exc)) from exc

    def _run_owned(self, node_id: str, role: str, fn, kwargs: dict) -> dict:
        with self._own_pending(node_id, role):
            return self._call_tool(fn, kwargs, node_id)

    def _seal_stale(self, records: list[dict], round_index: int) -> int:
        """Seal every running record whose owner is gone (``rounds_owner_lost``)
        so the round retries it; returns how many were sealed."""
        from mdclaw.node.lifecycle import NodeAlreadyRunningError, NodeSealedError, _node_reservation

        sealed = 0
        for record in records:
            if not record.get("stale") or not record.get("owner"):
                continue
            node_id = record["node_id"]
            reason = record.get("owner_reason") or "owner gone"
            try:
                with _node_reservation(self.job_dir, node_id, stale_owner=record["owner"]):
                    logger.warning("rounds: %s has no live owner (%s); sealing it failed for retry", node_id, reason)
                    _seal_failure(self.job_dir, node_id, f"the run_rounds that was running this node is gone: {reason}",
                                  code="rounds_owner_lost")
            except (NodeAlreadyRunningError, NodeSealedError):
                continue
            self.recovered.append({"node_id": node_id, "round": round_index, "reason": reason})
            sealed += 1
        return sealed

    def _in_progress_message(self, round_index: int, records: list[dict]) -> str:
        lines = []
        for record in records[:5]:
            node_id, status = record["node_id"], record["status"]
            meta = (_read_node_json(self.job_dir, node_id) or {}).get("metadata") or {}
            if meta.get("slurm_job_id"):
                lines.append(f"{node_id} {status} under Slurm job {meta['slurm_job_id']}")
            else:
                lines.append(f"{node_id} {status}: {record.get('owner_reason') or 'no owner record'}")
        jd = shlex.quote(self.job_dir)
        first = records[0]["node_id"]
        return (
            f"round {round_index} is owned elsewhere: " + "; ".join(lines)
            + (f" (+{len(records) - 5} more)" if len(records) > 5 else "")
            + ". Wait for that run_rounds (or its Slurm job) to finish; a run_rounds that died is "
            f"detected once its heartbeat is {STALE_SECONDS:.0f} s old (or its process is gone on this host) "
            "and its nodes are retried. To free a node by hand when nothing runs it any more: "
            f"mdclaw update_workflow_state --job-dir {jd} --node-id {shlex.quote(first)} --clear-slurm-metadata"
        )

    def _run_segment(self, node_id: str) -> dict:
        meta = segment_scheme_metadata(self.job_dir, node_id)
        kwargs: dict[str, Any] = self._stage_args()
        kwargs.update(job_dir=self.job_dir, node_id=node_id, random_seed=meta.get("random_seed"))
        if self.platform:
            kwargs["platform"] = self.platform
        if self.device_index:
            kwargs["device_index"] = self.device_index
        logger.info("rounds: %s <- %s(%s)", node_id, self.scheme["stage_tool"],
                    ", ".join(f"{k}={v!r}" for k, v in kwargs.items() if k not in ("job_dir",)))
        result = self._run_owned(node_id, "segment", self.stage_fn, kwargs)
        self.segments_run += 1
        status = self._node_status(node_id)
        if status == "pending":
            raise RoundsError(
                code="rounds_segment_refused",
                message=(f"{node_id}: {self.scheme['stage_tool']} refused before running "
                         f"({result.get('code')}: {result.get('message') or result.get('error')})"),
            )
        if status != "completed":
            self.failures.append({
                "node_id": node_id, "code": result.get("code"),
                "message": result.get("message") or (result.get("errors") or [None])[0],
            })
        return result

    # -------------------------------------------------------------- mps path

    def _stage_args(self) -> dict[str, Any]:
        """The scheme's stage_args plus the segment temperature (every path
        that runs a segment: in process, per-segment and batch MPS tasks)."""
        args: dict[str, Any] = dict(self.scheme.get("stage_args") or {})
        if self.segment_temperature is not None:
            args["temperature_kelvin"] = self.segment_temperature
        return args

    def _segment_command(self, node_id: str) -> str:
        meta = segment_scheme_metadata(self.job_dir, node_id)
        args = self._stage_args()
        args.pop("platform", None)
        args.pop("device_index", None)
        args["random_seed"] = meta.get("random_seed")
        parts = ["mdclaw", "--job-dir", self.job_dir, "--node-id", node_id, self.scheme["stage_tool"],
                 *_stage_args_to_flags(args, self.stage_fn), "--platform", "CUDA"]
        return " ".join(shlex.quote(str(p)) for p in parts)

    def _batch_command(self, node_ids: list[str]) -> str:
        """One MPS task running several segments in one process
        (``run_segment_batch``): the start-up is paid once per task."""
        args = self._stage_args()
        args.pop("platform", None)
        args.pop("device_index", None)
        parts = ["mdclaw", "run_segment_batch", "--job-dir", self.job_dir, "--node-ids", *node_ids,
                 "--stage-tool", self.scheme["stage_tool"], "--stage-args", json.dumps(args),
                 "--platform", "CUDA"]
        return " ".join(shlex.quote(str(p)) for p in parts)

    def _fail_stranded(self, job_id: str, result: dict) -> None:
        # Left the queue with no record: the packed nodes are
        # stranded; seal them so the round retries them.
        for stranded in result.get("stranded_nodes") or []:
            if stranded.get("job_dir") == self.job_dir and stranded.get("node_id"):
                _fail_ended_segment(self.job_dir, stranded["node_id"], job_id, "slurm_job_vanished",
                                    f"Slurm job {job_id} vanished before the segment finished")
        logger.warning("rounds: Slurm job %s vanished; its segments are failed for retry", job_id)

    def _wait_for_packed_followers(self, summary: dict, pending: list[str]) -> bool:
        """A sealed leader's registration still grants its worker the rest of the batch."""
        from mdclaw.node.lifecycle import allocation_end_path

        waiting = set(pending)
        jobs = {}
        ends = {}
        # Retrying a failed leader changes the latest replica attempt, but
        # the earlier attempt still carries the grant for its followers.
        leaders = (segment_node_id(self.scheme_id, summary["round"], replica, attempt)
                   for replica, record in summary["latest"].items()
                   for attempt in range(record["attempt"] + 1)
                   if attempt < record["attempt"] or record["status"] != "pending")
        for leader in leaders:
            node = _read_node_json(self.job_dir, leader)
            if node is None:
                raise RoundsError("rounds_job_invalid", f"Cannot verify registration of {leader}.")
            meta = node.get("metadata") or {}
            receipt = meta.get("slurm_registration")
            if receipt is None:
                continue
            members = receipt.get("members") if isinstance(receipt, dict) else None
            if not isinstance(members, list) or not members or members[0] != leader:
                raise RoundsError("rounds_job_invalid", f"Invalid registration on {leader}.")
            if waiting.isdisjoint(members[1:]):
                continue
            end = allocation_end_path(self.job_dir, meta)
            if not end:
                raise RoundsError("rounds_job_invalid", f"Invalid MPS registration on {leader}.")
            if end.is_file():
                continue
            job_id = meta["slurm_job_id"]
            if self.executor != "mps":
                raise RoundsError("rounds_round_in_progress",
                                  f"Slurm job {job_id} still owns the batch of {leader}. Resume with --executor mps.")
            jobs[job_id] = leader
            ends[job_id] = end
        if not jobs:
            return False
        self._wait_for_jobs(jobs, ends=ends)
        return True

    def _reconcile_pending(self, pending: list[str]) -> bool:
        """A submitter can die with an entire allocation reserved but no nodes queued."""
        for node_id in pending:
            node = _read_node_json(self.job_dir, node_id)
            if node is None:
                raise RoundsError("rounds_job_invalid", f"Cannot read {node_id} before submission.")
            if node.get("status") != "pending":
                return True
            intent = (node.get("metadata") or {}).get("slurm_submission_intent_id")
            if not intent:
                continue
            result = _check_submission(self.job_dir, self.slurm_output_dir, node_id)
            if result.get("code") == "slurm_job_vanished":
                self._fail_stranded(result["job_id"], result)
            elif not result.get("success"):
                raise _ResumeError(result)
            current = _read_node_json(self.job_dir, node_id) or {}
            if (current.get("metadata") or {}).get("slurm_submission_intent_id") == intent:
                raise RoundsError("rounds_job_invalid", f"Reservation of {node_id} did not settle. Retry check_job.")
            return True
        return False

    def _run_segments_mps(self, round_index: int, pending: list[str]) -> None:
        """Submit the pending segments as MPS tasks (tasks_per_gpu x gpus per
        job, segments_per_task segments run one after another per task) and
        wait for every job; check_job reflects the outcome on the tracked
        nodes (completed by the tool, failed / zombie by the sync). Segments
        a task never reached stay pending and go out again."""
        submit = _SUBMIT_MPS
        if submit is None:
            from mdclaw.slurm.mps import submit_mps_job

            submit = submit_mps_job
        chunk = self.mps_tasks_per_gpu * self.mps_gpus
        per_task = self.mps_segments_per_task
        if per_task is None:
            # Pack only what the round cannot spread over mps_max_jobs jobs:
            # a task that runs many segments in a row saves start-ups but
            # serialises them on one GPU, so k grows only once every job's
            # slots are busy (and never beyond MAX_AUTO_SEGMENTS_PER_TASK, so
            # mps_time_limit stays predictable).
            per_task = max(1, min(MAX_AUTO_SEGMENTS_PER_TASK,
                                  math.ceil(len(pending) / (chunk * self.mps_max_jobs))))
        groups = [pending[i:i + per_task] for i in range(0, len(pending), per_task)]
        Path(self.slurm_output_dir).mkdir(parents=True, exist_ok=True)
        jobs: dict[str, Optional[str]] = {}
        submitted: dict[str, str] = {}
        for k in range(0, len(groups), chunk):
            if isinstance(read_scheme(self.job_dir, self.scheme_id).get("closed"), dict):
                raise RoundsError(code="rounds_scheme_closed", message=f"Scheme {self.scheme_id!r} was closed.")
            job_groups = groups[k:k + chunk]
            batch = [nid for group in job_groups for nid in group]
            if per_task == 1:
                tasks = [{"job_dir": self.job_dir, "node_id": nid, "command": self._segment_command(nid)}
                         for nid in batch]
            else:
                # Track the task by its first segment but reserve and, on
                # registration failure, revoke the whole group together.
                tasks = [{"job_dir": self.job_dir, "node_id": group[0], "batch_node_ids": group,
                          "command": self._batch_command(group)}
                         for group in job_groups]
            # --no-requeue: a node-side launch failure must end the job
            # (FAILED / NODE_FAIL, so the segments are failed and retried)
            # rather than requeue it held, where a driver would wait forever.
            result = submit(tasks=tasks, job_name=f"{self.scheme_id}_r{round_index:04d}_{k // chunk + 1}",
                            gpus=self.mps_gpus, time_limit=self.mps_time_limit,
                            output_dir=self.slurm_output_dir, extra_sbatch="--no-requeue")
            if not isinstance(result, dict) or not result.get("success"):
                raise RoundsError(
                    code="rounds_submit_failed",
                    message=(f"submit_mps_job refused round {round_index} ({len(batch)} segments): "
                             f"{(result or {}).get('code')}: {(result or {}).get('message') or (result or {}).get('error')}"),
                )
            job_id = str(result["slurm_job_id"])
            leader = batch[0]
            metadata = (_read_node_json(self.job_dir, leader) or {}).get("metadata") or {}
            jobs[job_id] = _poll_leader(leader, metadata)
            submitted.update(dict.fromkeys(batch, job_id))
            self.slurm_jobs.append({"slurm_job_id": job_id, "round": round_index, "segments": batch,
                                    "tasks": len(tasks), "segments_per_task": per_task})
            self.segments_run += len(batch)
            logger.info("rounds: round %d: %d segments submitted as MPS job %s (%d tasks)",
                        round_index, len(batch), job_id, len(tasks))
        self._wait_for_jobs(jobs)
        not_reached = 0
        for nid in pending:
            status = self._node_status(nid)
            if status == "pending":
                # A batch task ended (time limit, failure) before reaching
                # this segment: it goes out again with the same seed.
                not_reached += 1
                continue
            if status not in ("completed", "failed"):
                # check_job saw the job end but the node never sealed: the
                # sync marks a zombie failed; anything still open here means
                # the sync could not run (no tracker record). Fail it so the
                # round can retry rather than spin.
                _fail_ended_segment(self.job_dir, nid, submitted[nid], "slurm_completed_without_node_completion",
                                    f"segment left {status!r} after its Slurm job ended")
                status = self._node_status(nid)
            if status == "failed":
                meta = (_read_node_json(self.job_dir, nid) or {}).get("metadata") or {}
                self.failures.append({"node_id": nid, "code": meta.get("failure_code"),
                                      "message": (meta.get("errors") or [None])[0]})
        if not_reached:
            logger.warning("rounds: round %d: %d segment(s) not reached by their MPS tasks; resubmitting",
                           round_index, not_reached)
            self.warnings.append(f"round {round_index}: {not_reached} segment(s) not reached by their MPS "
                                 "tasks (job ended early); resubmitted")

    def _wait_for_nodes(self, node_ids: list[str], round_index: int) -> None:
        """Wait for open nodes a previous driver left: Slurm-tracked ones
        through their jobs, batch segments (no job id, an owner record on the
        compute node) through their heartbeat — stale ones are sealed for
        retry, live ones polled — and anything else is not ours to wait for."""
        while True:
            summary = self.round_summary(round_index)
            records = {r["node_id"]: r for r in summary["latest"].values()}
            if summary["policy"]:
                records[summary["policy"]["node_id"]] = summary["policy"]
            # A resumed MPS allocation may have no tracker records yet.
            # Its leader links to the whole allocation, including other slots.
            jobs: dict[str, Optional[str]] = {}
            live: list[str] = []
            stale: list[dict] = []
            foreign: list[dict] = []
            for nid in node_ids:
                node = _read_node_json(self.job_dir, nid) or {}
                status = node.get("status")
                if status not in _OPEN_STATUSES:
                    continue
                meta = node.get("metadata") or {}
                job_id = meta.get("slurm_job_id")
                if job_id:
                    job_id = str(job_id)
                    jobs[job_id] = jobs.get(job_id) or _poll_leader(nid, meta)
                    continue
                record = records.get(nid) or {"node_id": nid, "status": status}
                if record.get("stale"):
                    stale.append(record)
                elif status == "running" and record.get("owner_alive"):
                    live.append(nid)
                else:
                    foreign.append(record)
            if foreign:
                # Left by a local driver without a record, or by hand: not ours.
                raise RoundsError(code="rounds_round_in_progress",
                                  message=self._in_progress_message(round_index, foreign))
            if stale:
                self._seal_stale(stale, round_index)
            if jobs:
                self._wait_for_jobs(jobs)
                # A terminal scheduler state is not proof of a persisted
                # transition. Do not poll the same ended job forever.
                for nid in node_ids:
                    current = _read_node_json(self.job_dir, nid)
                    if current is None:
                        raise RoundsError(code="rounds_job_invalid", message=f"Cannot read {nid} after job exit")
                    job_id = str((current.get("metadata") or {}).get("slurm_job_id"))
                    if current.get("status") in _OPEN_STATUSES and job_id in jobs:
                        raise RoundsError(code="rounds_job_invalid",
                                          message=f"Job {job_id} ended but {nid} is still {current['status']}. "
                                                  "Inspect its status and retry check_job.")
            if not live and not jobs:
                return
            if live and not jobs:
                logger.info("rounds: waiting for %d batch segment(s) running under a live owner", len(live))
                _SLEEP(self.mps_poll_seconds)

    def _wait_for_jobs(self, jobs: dict[str, Optional[str]], *, ends: Optional[dict[str, Path]] = None) -> None:
        """Poll once per allocation. A group leader lets check_job finish
        group registration and recover missing links before observing Slurm."""
        check = _CHECK_JOB
        if check is None:
            from mdclaw.slurm.monitor import check_job

            check = check_job
        remaining = sorted(jobs)
        unavailable = dict.fromkeys(jobs, 0)
        while remaining:
            still: list[str] = []
            for job_id in remaining:
                leader = jobs[job_id]
                if leader:
                    result = _check_submission(self.job_dir, self.slurm_output_dir, leader)
                    if result.get("code") == "slurm_submit_not_found":
                        raise RoundsError(code="rounds_job_invalid",
                                          message=f"Cannot resume job {job_id}: {result.get('message')}")
                    if result.get("success") and str(result.get("job_id")) != job_id:
                        raise RoundsError(code="rounds_job_invalid",
                                          message=f"Submission of {leader} changed while checking job {job_id}.")
                else:
                    result = check(job_id, job_dir=self.job_dir, output_dir=self.slurm_output_dir) or {}
                state = normalize_state(result.get("state"))
                if ends:
                    # Confirmed queue absence retires even a sealed allocation
                    # whose scheduler accounting record has already expired.
                    if ends[job_id].is_file():
                        continue
                    if state in _SLURM_TERMINAL or result.get("code") == "slurm_job_vanished":
                        raise RoundsError("rounds_job_invalid",
                                          f"Cannot verify retirement of job {job_id}. Retry check_job.")
                if result.get("code") == "slurm_job_vanished":
                    self._fail_stranded(job_id, result)
                    continue
                if not result.get("success") or not state:
                    unavailable[job_id] += 1
                    if unavailable[job_id] > 20:
                        raise RoundsError(
                            code="rounds_slurm_unavailable",
                            message=f"check_job could not read the state of {job_id}: {result.get('errors')}",
                        )
                    still.append(job_id)
                    continue
                unavailable[job_id] = 0
                if state in _SLURM_TERMINAL:
                    logger.info("rounds: Slurm job %s ended %s", job_id, state)
                    continue
                if state == "PENDING":
                    self._handle_pending(job_id, result.get("reason"))
                still.append(job_id)
            remaining = still
            if remaining:
                _SLEEP(self.mps_poll_seconds)

    def _slurm_action(self, action: str, job_id: str) -> None:
        act = _SLURM_ACTION
        if act is not None:
            act(action, job_id)
            return
        from mdclaw.slurm import _base

        try:
            if action == "release":
                _base.run_command(["scontrol", "release", str(job_id)], timeout=60)
            else:
                from mdclaw.slurm.monitor import cancel_job

                cancel_job(str(job_id))
        except Exception as exc:  # noqa: BLE001 - reported, the poll goes on
            logger.error("rounds: could not %s Slurm job %s: %s", action, job_id, exc)
            self.warnings.append(f"could not {action} Slurm job {job_id}: {exc}")

    def _handle_pending(self, job_id: str, reason) -> None:
        """A held job never starts by itself. A launch failure that Slurm
        requeued held is released (twice), then cancelled so the segments
        are failed and retried; a user or admin hold is reported and waited
        for."""
        text = str(reason or "")
        low = text.lower()
        if "held" not in low:
            return
        count = self._held.get(job_id, 0) + 1
        self._held[job_id] = count
        if "requeued_held" in low or "launch_failed" in low:
            if count <= _HELD_RELEASES:
                logger.warning("rounds: Slurm job %s is held (%s); releasing it (%d/%d)",
                               job_id, text, count, _HELD_RELEASES)
                self.warnings.append(f"Slurm job {job_id} was held ({text}); released ({count}/{_HELD_RELEASES})")
                self._slurm_action("release", job_id)
            elif count == _HELD_RELEASES + 1:
                logger.warning("rounds: Slurm job %s held again (%s); cancelling it so its segments are retried",
                               job_id, text)
                self.warnings.append(f"Slurm job {job_id} was held repeatedly ({text}); cancelled, "
                                     "its segments are retried with new seeds")
                self._slurm_action("cancel", job_id)
        elif count == 1:
            logger.warning("rounds: Slurm job %s is held (%s); waiting — scontrol release %s, or cancel it",
                           job_id, text, job_id)
            self.warnings.append(f"Slurm job {job_id} is held ({text}); the driver waits until it is "
                                 f"released (scontrol release {job_id}) or cancelled")

    def _run_policy_mps(self, node_id: str) -> dict:
        """Run the policy on its node: in this interpreter when it has the
        science stack, otherwise through the launcher (host driver, policy in
        the container)."""
        launcher = _launcher_path()
        mode = _POLICY_MODE or (
            "inprocess" if launcher is None or importlib.util.find_spec("openmm") is not None else "launcher")
        if mode == "inprocess" or launcher is None:
            fn, _ = resolve_tool(self.scheme["policy"])
            kwargs: dict[str, Any] = dict(self.scheme.get("policy_args") or {})
            kwargs.update(job_dir=self.job_dir, node_id=node_id)
            logger.info("rounds: policy %s <- %s", node_id, self.scheme["policy"])
            return self._run_owned(node_id, "policy", fn, kwargs)
        command = [str(launcher), "--output", "brief", "--job-dir", self.job_dir, "--node-id", node_id,
                   self.scheme["policy"]]
        logger.info("rounds: policy %s <- %s", node_id, " ".join(shlex.quote(c) for c in command))
        # The launcher and in-process policy share the same claim through
        # result handling and failure recording, even when the child dies.
        return self._run_owned(node_id, "policy", self._launch_policy, {"command": command})

    @staticmethod
    def _launch_policy(command: list[str]) -> dict:
        proc = subprocess.run(command, capture_output=True, text=True)
        try:
            result = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        if proc.returncode != 0 and not result:
            result = {"success": False, "code": "unhandled_exception",
                      "message": (proc.stderr or "")[-2000:] or f"launcher exit {proc.returncode}"}
        return result

    # ----------------------------------------------------------------- policy

    def plan_round(self, round_index: int) -> tuple[dict, Optional[str]]:
        summary = self.round_summary(round_index)
        if summary["all_retired"]:
            return {"stop": True, "stop_reason": "all replicas retired"}, None
        done = completed_segments(summary)
        required = summary["n_replicas"] - summary.get("n_retired", 0)
        if len(done) != required:
            raise RoundsError(
                code="rounds_round_incomplete",
                message=f"round {round_index}: {required - len(done)} replica(s) not completed",
            )
        if self.scheme["policy"] == REPLICAS_POLICY:
            return replicas_plan(summary, self.scheme), None

        policy = summary["policy"]
        if policy and policy["status"] in _OPEN_STATUSES:
            if self._seal_stale([policy], round_index):
                policy = {**policy, "status": "failed"}
            else:
                raise RoundsError(code="rounds_round_in_progress",
                                  message=self._in_progress_message(round_index, [policy]))
        if policy is None or policy["status"] == "failed":
            attempt = 0 if policy is None else policy["attempt"] + 1
            if attempt >= MAX_ATTEMPTS:
                raise RoundsError(
                    code="rounds_policy_failed",
                    message=f"the policy failed {MAX_ATTEMPTS} times on round {round_index} "
                            f"(last: {policy['node_id']})",
                )
            node_id = self._create_policy_node(round_index, done, attempt)
        else:
            node_id = policy["node_id"]
        if self._node_status(node_id) == "pending":
            if self.executor == "mps":
                result = self._run_policy_mps(node_id)
            else:
                kwargs: dict[str, Any] = dict(self.scheme.get("policy_args") or {})
                kwargs.update(job_dir=self.job_dir, node_id=node_id)
                logger.info("rounds: policy %s <- %s", node_id, self.scheme["policy"])
                result = self._run_owned(node_id, "policy", self.policy_fn, kwargs)
            if self._node_status(node_id) != "completed":
                raise RoundsError(
                    code="rounds_policy_failed",
                    message=f"{node_id}: {result.get('code')}: {result.get('message') or result.get('error')}",
                )
        plan = self._read_plan(round_index, node_id)
        parents = set(done.values())
        starts = sorted({c["start_node_id"] for c in plan["children"] if c["start_node_id"]})
        for child in plan["children"]:
            if child["parent_node_id"] and child["parent_node_id"] not in parents:
                raise RoundsError(
                    code="rounds_plan_invalid",
                    message=f"{node_id}: child {child['replica']} continues {child['parent_node_id']!r}, "
                            f"which is not a completed segment of round {round_index}",
                )
        if starts:
            _validate_start_nodes(self.job_dir, starts)
        return plan, node_id

    def _read_plan(self, round_index: int, node_id: str) -> dict:
        plan_file = _read_artifact_from_node(self.job_dir, node_id, NEXT_ROUND_ARTIFACT)
        if not isinstance(plan_file, str):
            raise RoundsError(code="rounds_plan_invalid",
                              message=f"{node_id} registered no '{NEXT_ROUND_ARTIFACT}' artifact")
        try:
            raw = json.loads(Path(plan_file).read_text())
        except (ValueError, OSError) as exc:
            raise RoundsError(code="rounds_plan_invalid",
                              message=f"{node_id}: cannot read next_round JSON: {exc}") from exc
        return validate_next_round(raw, scheme_id=self.scheme_id, round_index=round_index)

    def _create_policy_node(self, round_index: int, done: dict[int, str], attempt: int) -> str:
        from mdclaw._node import create_node

        previous = None
        for summary in scheme_state(self.job_dir, self.scheme_id)["rounds"]:
            if summary["round"] == round_index - 1 and summary["policy"] \
                    and summary["policy"]["status"] == "completed":
                previous = summary["policy"]["node_id"]
        node_id = policy_node_id(self.scheme_id, round_index, attempt)
        result = create_node(
            self.job_dir, "analyze",
            parent_node_ids=[done[r] for r in sorted(done)],
            dependency_node_ids=[previous] if previous else None,
            label=f"{self.scheme_id}:r{round_index}:policy",
            conditions={"analysis_data_scope": "segment"},
            _node_id=node_id,
            _metadata={"scheme": {"scheme_id": self.scheme_id, "role": "policy",
                                  "round": round_index, "attempt": attempt,
                                  "policy": self.scheme["policy"],
                                  "previous_policy_node_id": previous}},
        )
        self._check_creation(result, node_id)
        return node_id


def run_rounds(
    job_dir: str,
    scheme_id: str,
    max_rounds: Optional[int] = None,
    max_aggregate_ns: Optional[float] = None,
    max_wall_hours: Optional[float] = None,
    executor: str = "local",
    platform: Optional[str] = None,
    device_index: Optional[str] = None,
    mps_tasks_per_gpu: int = 8,
    mps_gpus: int = 1,
    mps_segments_per_task: Optional[int] = None,
    mps_max_jobs: int = 8,
    mps_time_limit: str = "04:00:00",
    mps_poll_seconds: float = 30.0,
    slurm_output_dir: Optional[str] = None,
) -> dict:
    """Advance a sampling scheme (``setup_rounds``) round by round.

    Each round runs the pending segments of the current round with the
    scheme's stage tool (a failed replica is retried with a new seed, three
    attempts at most), asks the policy for the next round (``replicas``:
    every replica continues; otherwise the scheme's analyze tool runs on a
    policy node over the round's segments and writes ``next_round``), and
    creates the next round's segments so the frontier is always visible in
    the DAG. The call returns at a round boundary when ``max_rounds`` rounds
    have been planned in this call, the estimated aggregate sampled time
    reaches ``max_aggregate_ns``, the next round would not finish before
    ``max_wall_hours`` (measured from this call's start), or the policy says
    stop. Run it again to continue: the state is read back from the DAG.

    Args:
        job_dir: The job holding the scheme.
        scheme_id: The scheme recorded by ``setup_rounds``.
        max_rounds: Rounds to plan in this call (default: the scheme's
            ``max_rounds``, else until another limit or the policy stops).
        max_aggregate_ns: Stop at a round boundary once cumulative segment
            time reaches this. Uses the recorded stage duration or default.
        max_wall_hours: Stop before a round that would overrun this budget
            (a Slurm time limit minus a margin).
        executor: ``local`` (segments run one after another in this
            process, so one GPU job runs the whole scheme) or ``mps`` (the
            pending segments of a round are submitted with ``submit_mps_job``,
            ``mps_tasks_per_gpu`` per GPU sharing it under NVIDIA MPS; the
            driver runs on the host, waits for the jobs and runs the policy
            through the launcher; the container and Slurm policy come from
            the ``.mdclaw_cluster.json`` of the working directory).
        platform: OpenMM platform override for every segment (``CUDA``);
            ``mps`` always uses CUDA.
        device_index: GPU index override for every segment (``local``).
        mps_tasks_per_gpu: Segments packed on one GPU per MPS job (default 8;
            see ``skills/hpc-run/submit-mps.md`` for the size table).
        mps_gpus: GPUs per MPS job (default 1).
        mps_segments_per_task: Segments one MPS task runs one after another
            in one process (``run_segment_batch``). The container, Python and
            CUDA start-up (about 11 s) is then paid once per task instead of
            once per segment — a third of the GPU time of a 0.2 ns segment —
            but a task's segments run on one GPU in series, so a large value
            with few segments leaves GPUs idle. Default (None): chosen per
            round so the round still fills ``mps_max_jobs`` jobs
            (``ceil(pending / (tasks_per_gpu x gpus x mps_max_jobs))``, at
            most 8). ``mps_time_limit`` must cover that many packed segments.
            Segments a task does not reach stay pending and go out again; a
            segment running when the task dies is detected by its heartbeat
            and retried.
        mps_max_jobs: Concurrent MPS jobs a round aims for with the automatic
            ``mps_segments_per_task`` (default 8, i.e. 8 x ``mps_gpus`` GPUs);
            explicit ``mps_segments_per_task`` ignores it.
        mps_time_limit: Wall time of each MPS job (default 4 h; the packed
            segments run about ``tasks_per_gpu / gain`` times slower than alone).
        mps_poll_seconds: Poll interval while waiting for MPS jobs.
        slurm_output_dir: Slurm logs and scripts (default ``<job_dir>/slurm``).

    Returns:
        dict with ``rounds_completed``, ``current_round``, ``segments_run``,
        ``failures``, ``recovered`` (nodes left running by a driver that died,
        sealed ``rounds_owner_lost`` and retried), ``slurm_jobs`` (``mps``),
        ``stopped_because`` and ``next_action``.
    """
    from mdclaw.simulation.run_guard import cli_flags, rounds_outside_allocation

    # Capture the requested limits before applying scheme defaults.
    jd = Path(job_dir).resolve()
    resume = shlex.join(["mdclaw", "run_rounds", "--job-dir", str(jd), *cli_flags(run_rounds, locals())])
    started = time.monotonic()
    driver: Optional[_Driver] = None
    rounds_done = 0
    closed_policy: Optional[str] = None
    try:
        if executor not in EXECUTORS:
            raise RoundsError(
                code="rounds_executor_invalid",
                message=f"executor {executor!r} is not available; use one of {list(EXECUTORS)}",
            )
        scheme = read_scheme(job_dir, scheme_id)
        closed = scheme.get("closed")
        closed_policy = scheme.get("policy")
        if isinstance(closed, dict):
            closed_note = (f"closed at {closed.get('at')}" + (f": {closed.get('reason')}" if closed.get("reason") else ""))
            raise RoundsError(
                code="rounds_scheme_closed",
                message=f"scheme {scheme_id!r} was {closed_note}; nothing of it runs again "
                        "(analyze it, or setup_rounds with a new scheme_id)",
            )
        if executor == "local":
            # The local executor integrates every segment in this process: on
            # a login node that is MD outside an allocation. Refused here,
            # before a segment is touched (the stage tool would refuse each
            # one with md_outside_allocation).
            refusal = rounds_outside_allocation(job_dir, scheme_id, max_rounds=max_rounds,
                                                max_aggregate_ns=max_aggregate_ns,
                                                max_wall_hours=max_wall_hours)
            if refusal is not None:
                return {**refusal, "job_dir": job_dir, "scheme_id": scheme_id, "rounds_completed": 0,
                        "segments_run": 0}
        driver = _Driver(job_dir, scheme, executor=executor, platform=platform, device_index=device_index,
                         mps_tasks_per_gpu=mps_tasks_per_gpu, mps_gpus=mps_gpus,
                         mps_segments_per_task=mps_segments_per_task, mps_max_jobs=mps_max_jobs,
                         mps_time_limit=mps_time_limit, mps_poll_seconds=mps_poll_seconds,
                         slurm_output_dir=slurm_output_dir)
        if max_rounds is None:
            max_rounds = scheme.get("max_rounds")
        deadline = started + float(max_wall_hours) * 3600.0 if max_wall_hours else None
        last_round_seconds: Optional[float] = None
        stopped: Optional[str] = None
        stop_reason: Optional[str] = None
        duration = segment_duration(scheme.get("stage_args") or {}, driver.stage_fn)
        if duration is None and max_aggregate_ns is not None and executor == "mps":
            # A pre-pinning scheme can still resume on a host with the
            # corresponding stage installed. Do not infer defaults from a
            # different stage or from a previous segment's measured length.
            try:
                stage, _ = resolve_tool(scheme["stage_tool"])
            except (ImportError, RoundsError):
                stage = None
            duration = segment_duration({}, stage)
        if max_aggregate_ns is not None and (
                isinstance(max_aggregate_ns, bool) or not isinstance(max_aggregate_ns, (float, int))
                or not math.isfinite(max_aggregate_ns) or max_aggregate_ns < 0):
            raise RoundsError(code="rounds_scheme_invalid", message="max_aggregate_ns must be finite and nonnegative.")
        while True:
            state = driver.checked_state()
            # A round is committed once its policy has stopped or published
            # the next frontier. Replaying an interrupted commit is idempotent.
            frontier = state["rounds"][-1] if state["rounds"] else None
            if frontier and frontier["all_retired"]:
                stopped, stop_reason = "policy", "all replicas retired"
                break
            if max_aggregate_ns is not None:
                aggregate = aggregate_time(job_dir, scheme, state)
                if aggregate is None:
                    raise RoundsError(code="rounds_scheme_invalid",
                                      message="Cannot verify simulation_time_ns of completed segments.")
                if (not frontier or not frontier["started"]) and aggregate >= max_aggregate_ns:
                    stopped = "max_aggregate_ns"
                    break
                needs_segments = (not frontier or len(completed_segments(frontier)) + frontier["n_retired"]
                                  < frontier["n_replicas"])
                if duration is None and needs_segments:
                    raise RoundsError(code="rounds_scheme_invalid",
                                      message="Cannot determine simulation_time_ns for the aggregate limit.")
            # A fulfilled cumulative limit takes precedence over a per-call
            # stop. Offering the same continuation would make no progress.
            if max_rounds is not None and rounds_done and rounds_done >= max_rounds:
                stopped = "max_rounds"
                break
            if state["current_round"] is None:
                driver.create_segments(1, first_round_plan(scheme), None)
                continue
            current = state["current_round"]
            if (deadline is not None and last_round_seconds is not None
                    and time.monotonic() + last_round_seconds > deadline):
                stopped = "wall_time"
                break
            round_started = time.monotonic()
            driver.propagate(current)
            plan, policy_node = driver.plan_round(current)
            last_round_seconds = time.monotonic() - round_started
            rounds_done += 1
            if plan["stop"]:
                state = driver.checked_state()
                stopped, stop_reason = "policy", plan.get("stop_reason")
                break
            driver.create_segments(current + 1, plan, policy_node)
        if stopped != "max_aggregate_ns":
            aggregate = aggregate_time(job_dir, scheme, state)
    except RoundsError as exc:
        extra: dict[str, Any] = {}
        if isinstance(exc, _ResumeError):
            extra["next_action"] = f"{exc.action} Then resume with {resume}"
        elif exc.code == "rounds_scheme_closed":
            from mdclaw.rounds.scheme import _analysis_hint

            policy = closed_policy
            extra["next"] = scheme_next(job_dir, scheme_id, done=str(exc), policy=policy)
            extra["next_action"] = (f"the scheme is closed; {_analysis_hint(policy)} "
                                    f"(mdclaw inspect_rounds --job-dir {job_dir} --scheme-id {scheme_id})")
        elif exc.code == "rounds_scheme_changed":
            extra["next_action"] = f"Review the replacement with inspect_rounds, then reload it with {resume}"
        elif exc.code == "rounds_round_incomplete":
            extra["next_action"] = (
                f"Check access to the original nodes, run mdclaw rebuild_progress_index --job-dir {shlex.quote(str(jd))}, "
                f"then retry: {resume}"
            )
        elif exc.code == "rounds_scheme_invalid":
            extra["next_action"] = ("Check the reported settings against the original temperature, duration and max_aggregate_ns records. "
                                    "If the duration is unknown, use setup_rounds with an explicit "
                                    "stage_args.simulation_time_ns and a new scheme_id.")
        else:
            extra["next_action"] = f"fix the cause, then rerun: {resume}"
        return _error(
            exc, job_dir=job_dir, scheme_id=scheme_id, rounds_completed=rounds_done,
            segments_run=driver.segments_run if driver else 0,
            failures=driver.failures if driver else [],
            recovered=driver.recovered if driver else [],
            slurm_jobs=driver.slurm_jobs if driver else [],
            warnings=driver.warnings if driver else [],
            elapsed_seconds=round(time.monotonic() - started, 3),
            **extra,
        )

    done = None
    if stopped == "policy":
        done = stop_reason or "policy stop"
        from mdclaw.rounds.scheme import _analysis_hint

        next_action = f"scheme {scheme_id!r} finished ({stop_reason or 'policy stop'}); {_analysis_hint(scheme['policy'])}"
    elif stopped == "max_aggregate_ns":
        done = f"aggregate target reached ({aggregate:g} ns)"
        next_action = f"{done}. To sample more, raise --max-aggregate-ns."
    else:
        next_action = resume
    n_failed = len(driver.failures)
    return {
        "success": True,
        "code": "ok",
        "message": (
            f"scheme '{scheme_id}': {rounds_done} round(s) advanced, {driver.segments_run} segment(s) run"
            + (f" ({n_failed} failed and retried)" if n_failed else "")
            + (f"; {len(driver.recovered)} left running by a dead driver, sealed and retried" if driver.recovered else "")
            + (f"; round {state['current_round']} pending" if stopped != "policy" else "; the policy stopped the scheme")
            + f"; stopped because {stopped}"
        ),
        "job_dir": str(jd),
        "scheme_id": scheme_id,
        "executor": executor,
        "mps": ({"tasks_per_gpu": driver.mps_tasks_per_gpu, "gpus": driver.mps_gpus,
                 "segments_per_task": driver.mps_segments_per_task or "auto", "max_jobs": driver.mps_max_jobs,
                 "time_limit": driver.mps_time_limit}
                if executor == "mps" else None),
        "rounds_completed": rounds_done,
        "current_round": state["current_round"],
        "segments_run": driver.segments_run,
        "failures": driver.failures,
        "recovered": driver.recovered,
        "slurm_jobs": driver.slurm_jobs,
        "stopped_because": stopped,
        "stop_reason": stop_reason,
        "aggregate_ns_estimate": round(aggregate, 6) if aggregate is not None else None,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "warnings": driver.warnings,
        "next_action": next_action,
        "next": scheme_next(job_dir, scheme_id, resume=resume, policy=scheme["policy"], done=done),
    }
