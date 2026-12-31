"""The durable decision for one MPS allocation, independent of the job tracker.

The submitter owns the attempt lock across sbatch and registration. A dead
submitter drops that lock even on SIGKILL. The next observer can then commit
a complete set of receipts, revoke an incomplete submission, or finish an
adoption. No worker needs to read another job directory after publication.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

from mdclaw._lock import file_lock
from mdclaw._node import _atomic_write_json, read_node
from mdclaw.node.validation import _node_is_terminal
from mdclaw.slurm._base import _SLURM_SUBMISSION_INTENT_KEYS


def has_registration_capacity(member_count: int) -> bool:
    """Probe the actual free descriptor budget, including inherited open files.

    The attempt lock spans two disjoint peaks: sbatch's stdout, stderr and
    exec-error pipes, then one lock per member plus one JSON read or write.
    """
    needed = 1 + max(6, member_count + 1)
    try:
        with ExitStack() as probe:
            for _ in range(needed):
                probe.enter_context(open(os.devnull, "rb", buffering=0))
    except OSError as exc:
        if exc.errno not in (errno.EMFILE, errno.ENFILE):
            raise
        return False
    return True


@contextmanager
def attempt_lock(path: Path):
    """Do not stall a worker (or hold a node lock) behind an active submitter."""
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def manifest_path(directory: Path, intent: str, slots: list[dict]) -> Path:
    """Bind each reservation to the complete ordered roster, even on replay."""
    payload = json.dumps([intent, slots], sort_keys=True, separators=(",", ":")).encode()
    return directory / f".mdclaw-mps-{hashlib.sha256(payload).hexdigest()}.json"


def save_attempt(path: Path, intent: str, slots: list[dict]) -> dict:
    """Store the ordered task and batch identities before sbatch can run."""
    attempt = {"intent": intent, "slots": slots, "state": "reserved"}
    _atomic_write_json(path, attempt)
    return attempt


def record_job(path: Path, attempt: dict, *, adopted: bool = False) -> None:
    """Keep the ID even if the process dies before it stamps the first node."""
    attempt.update(state="registering", adopted=adopted)
    _atomic_write_json(path, attempt)


def load_attempt(path: Path, intent: str, job: str, node: str) -> dict:
    attempt = json.loads(path.read_text())
    slots = attempt["slots"]
    if path != manifest_path(path.parent, intent, slots):
        raise ValueError("MPS roster does not match its original reservation")
    if attempt["state"] not in {"reserved", "registering", "committed", "revoked"}:
        raise ValueError("Invalid MPS registration state")
    identities = [(slot["job_dir"], nid) for slot in slots for nid in slot["members"]]
    if (attempt["intent"] != intent or (job, node) not in identities
            or len(set(identities)) != len(identities)
            or any(not Path(jd).is_absolute() or not nid or Path(nid).name != nid or nid == ".."
                   for jd, nid in identities)):
        raise ValueError("inconsistent MPS submission manifest")
    return attempt


def matches_slot(meta: dict, attempt: dict, idx: int) -> bool:
    receipt = meta.get("slurm_registration") or {}
    return (meta.get("slurm_job_id") == attempt["job_id"]
            and meta.get("slurm_mps_slot") == idx
            and receipt.get("intent") == attempt["intent"]
            and receipt.get("members") == attempt["slots"][idx]["members"])


def activate(path: Path, attempt: dict) -> bool:
    """Commit under ordered locks, then publish the committed grants locally.

    Replaying a commit skips a slot that has since been cleared or resubmitted.
    Prior to commit, every member must still belong to this exact attempt.
    """
    committed = attempt["state"] == "committed"
    members = [(slot["job_dir"], nid, idx, offset) for idx, slot in enumerate(attempt["slots"])
               for offset, nid in enumerate(slot["members"])]
    with ExitStack() as locks:
        pending = []
        for jd, nid, idx, offset in sorted(members):
            if committed and offset:
                continue
            node_dir = Path(jd) / "nodes" / nid
            if not (node_dir / "node.json").is_file():
                raise OSError(f"Cannot read MPS member {node_dir}")
            locks.enter_context(file_lock(node_dir / "node.lock"))
            data = read_node(jd, nid)
            meta = data["metadata"]
            held = meta.get("slurm_submission_intent_id")
            if committed and held != attempt["intent"]:
                continue
            if (held != attempt["intent"] or _node_is_terminal(data)
                    or meta.get("slurm_submission_group") != str(path)
                    or meta.get("slurm_mps_slot") != idx
                    or (meta.get("slurm_submission_batch_nodes") or [nid]) != attempt["slots"][idx]["members"]):
                return False
            if not offset:
                if not matches_slot(meta, attempt, idx):
                    return False
                pending.append((node_dir / "node.json", data))
        if not committed:
            _atomic_write_json(path, {**attempt, "state": "committed"})
            attempt["state"] = "committed"
        for target, data in pending:
            for key in _SLURM_SUBMISSION_INTENT_KEYS:
                data["metadata"].pop(key, None)
            _atomic_write_json(target, data)
        return True


def _adopt(path: Path, attempt: dict) -> None:
    from mdclaw.slurm import node_sync as sync

    job_id = attempt["job_id"]
    for idx, slot in enumerate(attempt["slots"]):
        jd, nid = slot["job_dir"], slot["members"][0]
        meta = read_node(jd, nid)["metadata"]
        if matches_slot(meta, attempt, idx):
            continue
        if (meta.get("slurm_submission_intent_id") != attempt["intent"]
                or meta.get("slurm_submission_group") != str(path)
                or meta.get("slurm_mps_slot") != idx or meta.get("slurm_job_id")):
            raise ValueError(f"MPS slot {idx} changed during registration")
        error = sync._stamp_slurm_on_node(
            jd, nid, job_id, script_file=meta["slurm_submission_script_file"],
            stdout_log=meta["slurm_submission_stdout_log"].replace("%j", job_id),
            stderr_log=meta["slurm_submission_stderr_log"].replace("%j", job_id),
            parent_job_id=job_id, submission_intent_id=attempt["intent"],
            mps_slot=idx, hold_for_group=True, adopted=True,
        )
        if error:
            raise OSError(error)


def revoke(path: Path, attempt: dict) -> list[str]:
    """A rollback is also replayable, including before the very first stamp."""
    from mdclaw.slurm import node_sync as sync

    if attempt["state"] == "committed":
        raise ValueError("A committed MPS allocation cannot be rolled back")
    attempt["state"] = "revoked"
    _atomic_write_json(path, attempt)
    intent, job_id = attempt["intent"], attempt.get("job_id")
    warnings = []
    for slot in reversed(attempt["slots"]):
        jd = slot["job_dir"]
        for nid in reversed(slot["members"]):
            meta = read_node(jd, nid)["metadata"]
            if meta.get("slurm_submission_intent_id") != intent:
                continue
            if job_id and meta.get("slurm_job_id"):
                warning = sync._rollback_slurm_stamp_on_node(
                    jd, nid, job_id, meta["slurm_submission_prior_status"], expected_intent=intent)
                if warning:
                    warnings.append(warning)
            else:
                sync._clear_slurm_submission_intent(
                    jd, nid, intent, submitted_job_id=job_id, revoke_unconfirmed=job_id is None)
    return warnings


def recover(jd, nid, meta, *, wait_seconds, worker_job_id):
    """Return the group's reconciliation result. Called outside node locks."""
    from mdclaw.slurm import node_sync as sync

    unknown = {"outcome": "unknown", "slurm_job_id": None}
    try:
        path = Path(meta["slurm_submission_group"])
        intent = meta["slurm_submission_intent_id"]
        with attempt_lock(path):
            attempt = load_attempt(path, intent, jd, nid)
            job_id = attempt.get("job_id")
            if not job_id and attempt["state"] == "reserved":
                job_id, answered = sync.find_marked_job(sync.submission_marker(intent), wait_seconds=wait_seconds)
                if not job_id:
                    if worker_job_id or not answered:
                        return unknown
                    revoke(path, attempt)
                    return {"outcome": "not_submitted", "slurm_job_id": None}
                if not job_id.isdigit() or (worker_job_id and worker_job_id != job_id):
                    return unknown
                attempt["job_id"] = job_id
                record_job(path, attempt, adopted=True)
            if worker_job_id and worker_job_id != job_id:
                return unknown
            if attempt["state"] == "registering" and attempt["adopted"]:
                _adopt(path, attempt)
            if attempt["state"] == "revoked" or not activate(path, attempt):
                if worker_job_id or attempt["state"] == "committed":
                    return {**unknown, "error": "incomplete MPS registration"}
                warnings = revoke(path, attempt)
                if warnings:
                    return {**unknown, "error": "; ".join(warnings)}
                return {"outcome": "not_submitted", "slurm_job_id": None, "revoked": job_id}
            return {"outcome": "adopted" if attempt["adopted"] else "settled",
                    "slurm_job_id": job_id, "slots": attempt["slots"]}
    except BlockingIOError:
        return {**unknown, "busy": True, "error": "MPS registration still in progress"}
    except (FileNotFoundError, PermissionError) as exc:
        # A clean container may see only its own job directory. It must
        # still wait for the submitter to publish a local grant.
        return {**unknown, "busy": bool(worker_job_id), "error": str(exc)}
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        return {**unknown, "error": str(exc)}


def expand_records(records: list[dict], job_id: str, warnings: list[str]) -> None:
    """One surviving link suffices to observe the whole committed allocation."""
    from mdclaw.slurm.node_sync import _stamped_job_record

    # A tracker row locates a node. Slot membership and log paths come
    # from the registered grant, even for a partial or older tracker row.
    known = {(rec.get("job_dir"), rec.get("node_id")): rec for rec in records}
    seen = set()
    for rec in records.copy():
        jd, nid = rec.get("job_dir"), rec.get("node_id")
        if not jd or not nid:
            continue
        try:
            source = read_node(jd, nid)["metadata"]
            receipt = source.get("slurm_registration") or {}
            path = receipt.get("group")
            if not path or path in seen or source.get("slurm_job_id") != job_id:
                continue
            seen.add(path)
            group = load_attempt(Path(path), receipt["intent"], jd, nid)
            if group.get("job_id") != job_id or group["state"] != "committed":
                continue
            for idx, slot in enumerate(group["slots"]):
                job, node = slot["job_dir"], slot["members"][0]
                meta = source if (job, node) == (jd, nid) else read_node(job, node)["metadata"]
                if meta.get("slurm_submission_intent_id") == group["intent"]:
                    # A crash can interrupt publication after the durable decision.
                    with attempt_lock(Path(path)):
                        if not activate(Path(path), group):
                            raise ValueError("MPS membership changed during publication")
                    meta = read_node(job, node)["metadata"]
                if matches_slot(meta, group, idx) and not meta.get("slurm_submission_intent_id"):
                    stamp = _stamped_job_record(job, node, meta)
                    if (job, node) in known:
                        known[job, node].update(stamp)
                    else:
                        records.append(stamp)
                        known[job, node] = stamp
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            warnings.append(f"Could not recover MPS records for {job_id}: {exc}. Retry check_job.")
