"""progress.json index: init, per-node sync, summaries, rebuild."""

import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from mdclaw._event import write_event
from mdclaw._lock import file_lock
from mdclaw.node import publication, round_registry

logger = logging.getLogger(__name__)

from mdclaw.node.constants import NODE_STATUSES, NODE_TYPES, SAMPLING_SCHEMES, SCHEMA_VERSION, TERMINAL_NODE_STATUSES  # noqa: E402
from mdclaw.node.io import _atomic_write_json, _load_json_settled, _read_node_json_path  # noqa: E402


def _node_progress_summary(node_data: dict) -> dict:
    """Build the lightweight ``progress.json.nodes`` entry for a node.

    ``node.json`` remains the source of truth. The progress entry is a
    discoverability index for agents, so it intentionally carries only small
    fields that help choose work without duplicating full artifacts/metadata.
    """
    metadata = node_data.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    artifacts = node_data.get("artifacts", {})
    if not isinstance(artifacts, dict):
        artifacts = {}

    entry = {
        "type": node_data.get("node_type"),
        "status": node_data.get("status"),
        "parents": node_data.get("parent_node_ids", []),
        "dependencies": node_data.get("dependency_node_ids", []),
    }

    label = node_data.get("label")
    if label is not None:
        entry["label"] = label

    conditions = node_data.get("conditions")
    if isinstance(conditions, dict) and conditions:
        entry["conditions"] = conditions

    if artifacts:
        entry["artifact_keys"] = sorted(artifacts.keys())

    failure_code = metadata.get("failure_code")
    if node_data.get("status") == "failed" and isinstance(failure_code, str) and failure_code:
        entry["failure_code"] = failure_code

    producer_agent = metadata.get("producer_agent")
    if isinstance(producer_agent, str) and producer_agent:
        entry["producer_agent"] = producer_agent

    open_needs = metadata.get("open_needs")
    if isinstance(open_needs, list) and open_needs:
        need_types = sorted({
            str(n.get("need_type") or n.get("artifact_type") or "")
            for n in open_needs
            if isinstance(n, dict) and (n.get("need_type") or n.get("artifact_type"))
        })
        attempt_node_ids: set[str] = set()
        attempt_count = 0
        for need in open_needs:
            if not isinstance(need, dict):
                continue
            attempts = need.get("attempts", [])
            if not isinstance(attempts, list):
                continue
            attempt_count += len(attempts)
            for attempt in attempts:
                if not isinstance(attempt, dict):
                    continue
                attempt_node_id = attempt.get("node_id")
                if isinstance(attempt_node_id, str) and attempt_node_id:
                    attempt_node_ids.add(attempt_node_id)
        entry["open_needs_count"] = len(open_needs)
        if need_types:
            entry["open_need_types"] = need_types
        if attempt_count:
            entry["open_need_attempts_count"] = attempt_count
        if attempt_node_ids:
            entry["attempted_node_ids"] = sorted(attempt_node_ids)

    return entry


def _sync_progress_node_entry(job_dir: str, node_id: str, node_data: dict) -> None:
    """Refresh one node's lightweight entry in ``progress.json``."""
    jd = Path(job_dir)
    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        progress = _existing_progress_v3(pj)
        nodes = progress.setdefault("nodes", {})
        node_json = jd / "nodes" / node_id / "node.json"
        latest_data = _read_node_json_path(node_json, strict=True)
        if latest_data is None:
            latest_data = node_data
        summary = _node_progress_summary(latest_data)
        if nodes.get(node_id) != summary:
            nodes[node_id] = summary
            _atomic_write_json(pj, progress)


def _verified_summary(jd: Path, node_id: str) -> dict:
    """Only a complete, matching node record may supply an index entry."""
    data = _read_node_json_path(jd / "nodes" / node_id / "node.json", strict=True)
    if (not isinstance(data, dict) or data.get("node_id") != node_id
            or data.get("node_type") not in NODE_TYPES or data.get("status") not in NODE_STATUSES):
        raise ValueError(f"Cannot verify node.json for {node_id}")
    return _node_progress_summary(data)


def reconcile_active_nodes(job_dir: str, index: dict, node_ids, *, publish: bool) -> None:
    """Refresh selected nonterminal entries in a private index snapshot.

    A worker can seal node.json but fail to publish progress.json. Inspection
    uses the corrected snapshot only. The driver repairs discrepancies in one
    write, rereading both records under the writer lock. Never acquire a node
    lock here (the opposite lock order), or write back a stale job snapshot.
    """
    jd = Path(job_dir)
    changed = {}
    for nid in node_ids:
        cached = index[nid]
        if cached.get("status") not in TERMINAL_NODE_STATUSES:
            actual = _verified_summary(jd, nid)
            if actual["status"] != cached.get("status"):
                changed[nid] = actual
    if publish and changed:
        path = jd / "progress.json"
        with file_lock(jd / "progress.lock"):
            progress = _existing_progress_v3(path)
            current = progress.get("nodes") or {}
            dirty = False
            for nid in changed:
                actual = _verified_summary(jd, nid)
                cached = current.get(nid)
                if not cached or (cached.get("status") in TERMINAL_NODE_STATUSES
                                  and cached.get("status") != actual["status"]):
                    raise ValueError(f"Cannot safely reconcile {nid} with progress.json")
                changed[nid] = actual
                if cached != actual:
                    current[nid] = actual
                    dirty = True
            if dirty:
                _atomic_write_json(path, progress)
    index.update(changed)


# ── Progress JSON helpers ──────────────────────────────────────────────────


def _load_progress_v3(
    progress_path: Path,
    *,
    create_if_missing: bool = False,
    locked: bool = False,
) -> Optional[dict]:
    """Read ``progress.json`` and require schema v3.

    Returns ``None`` only when the file is missing and ``create_if_missing``
    is False. All present files must declare ``schema_version == 3``. A
    miss is retried first (``_load_json_settled``): on a shared file system
    another host's rename can hide the file for a moment, and initializing a
    fresh index on such a miss would erase the job's index.
    """
    try:
        data = _load_json_settled(progress_path)
    except (ValueError, OSError) as exc:
        raise ValueError(f"Unreadable progress.json: {progress_path}") from exc
    if data is None:
        if not create_if_missing:
            return None
        # Only a new DAG may bootstrap its index. A prolonged visibility
        # gap must never erase the plan or any existing node summaries.
        if any((progress_path.parent / "nodes").glob("*/node.json")):
            raise ValueError(f"Missing progress.json for an existing job: {progress_path}")
        init_progress_v3(str(progress_path.parent))
        data = _load_json_settled(progress_path)
        if data is None:
            raise ValueError(f"Unreadable progress.json: {progress_path}")

    if not isinstance(data, dict):
        raise ValueError(f"Expected a progress.json object at {progress_path}")
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            "Unsupported progress.json schema_version "
            f"{version!r} at {progress_path}. MDClaw now supports schema v3 only."
        )
    try:
        return round_registry.restore(progress_path, data, locked=locked or create_if_missing)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot verify sampling schemes: {exc}") from exc


# ── Init progress ──────────────────────────────────────────────────────────


def _existing_progress_v3(path: Path) -> dict:
    """Updating an existing node can never initialize a new job index."""
    progress = _load_progress_v3(path, locked=True)
    if progress is None:
        raise ValueError(f"Missing progress.json for an existing job: {path}")
    return progress


def init_progress_v3(job_dir: str, job_id: Optional[str] = None) -> None:
    """Create an initial schema-3 ``progress.json``.

    Called by :func:`create_node` when no ``progress.json`` exists yet.
    """
    jd = Path(job_dir)
    jd.mkdir(parents=True, exist_ok=True)
    if job_id is None:
        job_id = jd.name

    progress = {
        "schema_version": SCHEMA_VERSION,
        "job_id": job_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "system": {},
        "preparation": {},
        "params": {},
        "nodes": {},
        "warnings": [],
    }
    _atomic_write_json(jd / "progress.json", progress)
    logger.info(f"Initialized progress.json v{SCHEMA_VERSION}: {jd / 'progress.json'}")


# ── Node ID allocation ─────────────────────────────────────────────────────


def _next_node_id(nodes_index: dict, node_type: str) -> str:
    """Compute the next sequential node ID for *node_type*.

    Scans existing IDs in *nodes_index* like ``eq_001``, ``eq_002`` and
    returns the next one (``eq_003``).
    """
    prefix = node_type + "_"
    max_seq = 0
    for nid in nodes_index:
        if nid.startswith(prefix):
            try:
                seq = int(nid[len(prefix):])
                max_seq = max(max_seq, seq)
            except ValueError:
                continue
    return f"{node_type}_{max_seq + 1:03d}"


def _job_params_error(params: dict) -> Optional[dict]:
    """Validate a generic params merge before any part of a tool call runs."""
    if not isinstance(params, dict):
        raise TypeError("params must be a dict")
    if SAMPLING_SCHEMES in params:
        message = f"{SAMPLING_SCHEMES} is managed by the round tools."
        return {
            "success": False, "code": "rounds_scheme_invalid", "error": message, "errors": [message],
            "next_action": "Omit sampling_schemes. Use setup_rounds with a new scheme_id or close_rounds.",
        }
    mode = params.get("execution_mode")
    if mode is not None and mode not in ("autonomous", "human_in_the_loop"):
        return {"success": False,
                "error": f"execution_mode must be one of ['autonomous', 'human_in_the_loop'] (got {mode!r})"}
    return None


def update_job_summaries(
    job_dir: str,
    *,
    system: Optional[dict] = None,
    preparation: Optional[dict] = None,
    params: Optional[dict] = None,
) -> dict:
    """Merge cached summary fields into ``progress.json``; return the result.

    Tools call this after :func:`complete_node` to update job-level metadata
    (e.g. system info from prepare_complex, solvation params from solvate).
    """
    if params is not None and (invalid := _job_params_error(params)):
        raise ValueError(invalid["error"])
    jd = Path(job_dir)
    jd.mkdir(parents=True, exist_ok=True)
    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        progress = _load_progress_v3(pj, create_if_missing=True)
        if system:
            progress.setdefault("system", {}).update(system)
        if preparation:
            progress.setdefault("preparation", {}).update(preparation)
        if params:
            progress.setdefault("params", {}).update(params)
        _atomic_write_json(pj, progress)
    return progress


def update_job_params(job_dir: str, params: dict) -> dict:
    """Merge job-level params into ``progress.json``.

    This is the public, CLI-exposed writer for lightweight job metadata
    that is not tied to a specific node — currently only
    ``execution_mode`` (``autonomous`` / ``human_in_the_loop``). If the
    job has not been initialized yet, schema v3 ``progress.json`` is
    created first.
    """
    if invalid := _job_params_error(params):
        return invalid

    jd = Path(job_dir).resolve()
    progress = update_job_summaries(str(jd), params=params)
    return {
        "success": True,
        "job_dir": str(jd),
        "progress_file": str(jd / "progress.json"),
        "params": progress.get("params", {}),
    }


def rebuild_progress_index(job_dir: str) -> dict:
    """Rebuild ``progress.json.nodes`` from on-disk ``node.json`` files.

    This keeps ``progress.json`` useful as a multi-agent global view while
    making it repairable from the per-node source of truth.
    """
    jd = Path(job_dir).resolve()
    nodes_dir = jd / "nodes"
    warnings: list[str] = []
    rebuilt_nodes: dict[str, dict] = {}
    if not jd.is_dir():
        return {"success": False, "code": "progress_unreadable", "errors": [f"Missing job directory: {jd}"],
                "next_action": "Restore access to the original job and retry rebuild_progress_index."}

    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        # Node files can restore the index but not the job parameters (in
        # particular, the selected study_plan_id). Never replace a temporarily
        # invisible index with an unlinked job.
        try:
            progress = _existing_progress_v3(pj)
        except ValueError as exc:
            return {
                "success": False, "code": "progress_unreadable", "errors": [str(exc)],
                "job_dir": str(jd), "progress_file": str(pj),
                "next_action": "Restore access to the original progress.json with its job parameters "
                               "and retry rebuild_progress_index.",
            }
        # Serialize the snapshot with publication. Read atomically replaced
        # node files without acquiring node.lock here: writers take node.lock
        # before progress.lock and will publish any later change themselves.
        # A valid node id may disappear from a directory listing just as
        # its node.json can disappear during rename. Never interpret either
        # as deletion. Still allow repair of non-node keys in a stale index.
        known = {nid for nid in progress.get("nodes") or {} if nid.partition("_")[0] in NODE_TYPES}
        try:
            batch = publication.recover_batch(jd)
            known.update(batch)
            if nodes_dir.is_dir():
                directories = sorted(nodes_dir.iterdir())
            else:
                warnings.append(f"nodes directory missing under {jd}")
                directories = []
            for node_dir in directories:
                if not node_dir.is_dir():
                    continue
                node_json = node_dir / "node.json"
                if not node_json.exists():
                    warnings.append(f"missing node.json for {node_dir.name}")
                    continue
                data = _read_node_json_path(node_json)
                if (not isinstance(data, dict) or str(data.get("node_type")) not in NODE_TYPES
                        or str(data.get("status")) not in NODE_STATUSES):
                    warnings.append(f"unreadable node.json for {node_dir.name}")
                    continue
                node_id = data.get("node_id")
                if node_id != node_dir.name:
                    warnings.append(
                        f"node_id mismatch for {node_dir.name}: node.json says {node_id}"
                    )
                    continue
                rebuilt_nodes[node_id] = _node_progress_summary(data)
            missing = sorted(known - rebuilt_nodes.keys())
            if missing:
                raise OSError(f"Cannot verify {len(missing)} indexed node(s): {', '.join(missing[:10])}")
            progress["nodes"] = rebuilt_nodes
            if warnings:
                progress.setdefault("warnings", []).extend(warnings)
            progress["updated_at"] = datetime.now(timezone.utc).isoformat()
            _atomic_write_json(pj, progress)
            if batch:
                with tempfile.TemporaryDirectory(dir=jd) as tmp:
                    publication.finish_batch(jd, Path(tmp))
        except (OSError, ValueError) as exc:
            return {
                "success": False, "code": "progress_unreadable", "errors": [str(exc)],
                "job_dir": str(jd), "progress_file": str(pj), "warnings": warnings,
                "next_action": "Check the publication plan and restore access to matching "
                               "node.json files, then retry rebuild_progress_index.",
            }

    write_event(
        str(jd),
        "progress",
        "progress_index_rebuilt",
        success=True,
        details={
            "num_nodes": len(rebuilt_nodes),
            "warnings": warnings,
        },
    )
    return {
        "success": True,
        "job_dir": str(jd),
        "progress_file": str(jd / "progress.json"),
        "num_nodes": len(rebuilt_nodes),
        "warnings": warnings,
    }


# ── Read helpers ───────────────────────────────────────────────────────────
