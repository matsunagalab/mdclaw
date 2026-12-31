"""Node lifecycle: create, status writes, complete/fail, workflow state."""

import hashlib
import inspect
import json
import logging
import os
import shlex
import tempfile
import traceback
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial, wraps
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from mdclaw._event import write_event
from mdclaw._lock import file_lock
from mdclaw.node import publication

logger = logging.getLogger(__name__)

from mdclaw.node.constants import CANONICAL_FORWARD_NODE_TYPE, DAG_GUIDANCE, NODE_STATUSES, NODE_STATUS_ALIASES, NODE_TYPE_ORDER, OPERATIONAL_METADATA_KEYS, SAMPLING_SCHEMES, SCHEMA_VERSION, STAGE_CHAIN_TEXT, STRUCTURED_NODE_ID_RE, TERMINAL_NODE_STATUSES, _ALLOWED_PARENT_TYPES, _AUTO_PARENT_PREFERENCE, normalize_node_type, suggest_node_type  # noqa: E402
from mdclaw.node.condition_hints import comparable_condition_values, describe_condition_key, resolve_condition_key  # noqa: E402
from mdclaw.node.io import _atomic_write_json, _values_match, normalize_artifact_paths  # noqa: E402
from mdclaw.node.progress import _existing_progress_v3, _load_progress_v3, _next_node_id, _node_progress_summary  # noqa: E402
from mdclaw.node.snapshot import cap_ids, dag_snapshot, describe_nodes, node_missing_error, nodes_of_type  # noqa: E402
from mdclaw.node.validation import _node_is_terminal, _normalize_node_status, _terminal_node_sealed_response, _validate_analyze_conditions  # noqa: E402


class NodeSealedError(ValueError):
    """Raised when a write targets a terminal (sealed) node.json record."""


class NodeAlreadyRunningError(RuntimeError):
    """Raised by ``begin_node`` when a live process already runs the node."""


class SchemeClosedError(NodeAlreadyRunningError):
    """A round was closed before a worker could claim this node."""


def _scheme_id(metadata: Optional[dict]) -> Optional[str]:
    scheme = (metadata or {}).get("scheme")
    return scheme.get("scheme_id") if isinstance(scheme, dict) else None


def _closed_scheme(progress: dict, scheme_id: str) -> bool:
    schemes = (progress.get("params") or {}).get(SAMPLING_SCHEMES) or {}
    return isinstance((schemes.get(scheme_id) or {}).get("closed"), dict)


# This process's owner heartbeats, by (job_dir, node_id); stopped when the
# node reaches a terminal status.
_HEARTBEATS: dict = {}


# A process can run multiple CLI commands and a worker can finish after a
# competing command's preflight. Capture the actual seals at the locked write,
# independent of error codes, process IDs and the lifetime of owner.json.
_RESERVED_STARTS: ContextVar[Optional[set[Path]]] = ContextVar("reserved_starts", default=None)
_INVOCATION_SEALS: ContextVar[Optional[set[Path]]] = ContextVar("invocation_seals", default=None)


@contextmanager
def track_node_seals():
    """Track terminal transitions only for the duration of one invocation."""
    token = _INVOCATION_SEALS.set(set())
    try:
        yield
    finally:
        _INVOCATION_SEALS.reset(token)


def sealed_by_this_invocation(job_dir: str, node_id: str) -> bool:
    seals = _INVOCATION_SEALS.get()
    return seals is not None and (Path(job_dir) / "nodes" / node_id).resolve() in seals


def _sealed_node_error(data: dict) -> "NodeSealedError":
    status = _normalize_node_status(data.get("status"))
    return NodeSealedError(
        f"terminal node.json record is sealed (status={status!r}); "
        "write an event or create a new node instead"
    )


def _seq_of(node_id: str) -> int:
    """Best-effort sequence number from an id like ``prep_007`` (-> 7)."""
    _, _, tail = node_id.partition("_")
    try:
        return int(tail)
    except ValueError:
        return 0


_STUDY_CONTEXT_WARNING = (
    "study_context_missing: this job is not linked to a study (no study_dir in "
    "job params and no study.json in the canonical <study>/jobs/<job_id> "
    "layout). MDClaw expects every MD workflow to start from a study so that "
    "provenance, re-entry (inspect_job/trace_failure), and evidence tools all "
    "share one canonical layout. Run `mdclaw bootstrap_md_workflow --study-dir "
    "<study_dir> --question \"...\"` and create the source node under the "
    "returned job_dir."
)


def _job_has_study_context(job_dir: Path, params: dict) -> bool:
    """Return True when *job_dir* is linked to a study.

    Detected via the bootstrap-written job params (``study_dir`` /
    ``study_job_id``) or the canonical ``<study>/jobs/<job_id>/`` filesystem
    layout. Deliberately params- and filesystem-based so the DAG core stays
    decoupled from the study package (no import of ``mdclaw.study``).
    """
    if params.get("study_dir") or params.get("study_job_id"):
        return True
    parent = job_dir.parent
    if parent.name == "jobs" and (parent.parent / "study.json").exists():
        return True
    return False


_ELIGIBLE_PARENT_STATUSES = frozenset({"pending", "queued", "running", "completed"})


def _auto_resolve_parent(node_type: str, nodes_index: dict) -> Optional[str]:
    """Pick the canonical forward parent when none was supplied.

    Returns the resolved parent ``node_id`` only when the choice is
    *unambiguous*: exactly one eligible leaf node of the preferred forward
    type exists. Returns ``None`` when there is no candidate or more than one;
    ``create_node`` then rejects unresolved parents in canonical study jobs but
    preserves the legacy parent-less behavior for bare repair job directories.

    Eligible means pending, queued, running or completed. A pending parent is
    the normal case on a batch cluster, where ``min -> eq -> prod`` are created
    before any of them has run so that they can be submitted as one
    dependency chain; until 2026-09-10 only completed parents qualified, and
    every such chain failed at ``eq`` (11 of 33 skill-guided attempts in the
    MDDataBench campaign). A failed node is never a candidate.

    Only the preferred forward edge is considered, and leaf nodes (not already
    a parent of another node) are preferred so the new node attaches to the
    current frontier. A less-preferred parent type is only reached when the
    preferred one is absent from the job entirely: present-but-failed never
    falls through, so an ``eq`` cannot silently attach to ``topo`` and skip a
    failed ``min``.
    """
    referenced: set[str] = set()
    for info in nodes_index.values():
        referenced.update(info.get("parents", []))

    for parent_type in _AUTO_PARENT_PREFERENCE.get(node_type, ()):  # priority order
        present = [
            nid for nid, info in nodes_index.items()
            if info.get("type") == parent_type
        ]
        if not present:
            continue
        eligible = [
            nid for nid in present
            if nodes_index[nid].get("status") in _ELIGIBLE_PARENT_STATUSES
        ]
        if not eligible:
            # The preferred stage exists but every node of it failed. That
            # is a stage to redo, not a stage to skip: require an explicit
            # choice (in practice, a new node of the failed stage first).
            return None
        leaves = [nid for nid in eligible if nid not in referenced] or eligible
        if len(leaves) == 1:
            return leaves[0]
        # Ambiguous frontier (a branch point): let create_node require an
        # explicit --parent-node-ids choice for canonical study jobs.
        return None
    return None


def _auto_parent_candidates(node_type: str, nodes_index: dict) -> list[str]:
    """Eligible candidates from the first parent stage that exists at all.

    Stops at the first parent stage that exists, so a failed preferred stage
    is never papered over with candidates from a less-preferred one --
    matching ``_auto_resolve_parent``.
    """
    for parent_type in _AUTO_PARENT_PREFERENCE.get(node_type, ()):
        present = [
            nid for nid, info in nodes_index.items()
            if info.get("type") == parent_type
        ]
        if not present:
            continue
        return sorted(
            nid for nid in present
            if nodes_index[nid].get("status") in _ELIGIBLE_PARENT_STATUSES
        )
    return []


def _parent_required_error(node_type: str, nodes_index: dict, jd) -> dict:
    """Why no parent could be chosen, and the commands that would fix it."""

    preferred = _AUTO_PARENT_PREFERENCE.get(node_type, ())
    present_type = next((ptype for ptype in preferred if nodes_of_type(nodes_index, ptype)), None)
    all_candidates = _auto_parent_candidates(node_type, nodes_index)
    candidates, omitted = cap_ids(all_candidates)
    command_prefix = (
        f"mdclaw create_node --job-dir {jd} --node-type {node_type} --parent-node-ids"
    )
    candidate_commands = [f"{command_prefix} {candidate}" for candidate in candidates]
    if present_type is None:
        wanted = preferred[0] if preferred else "parent"
        reason = f"no {wanted} node exists yet"
        next_action = (f"Create the parent stage first: mdclaw create_node --job-dir {jd} "
                       f"--node-type {wanted}")
    elif not candidates:
        failed = nodes_of_type(nodes_index, present_type, {"failed"})
        reason = (f"the only {present_type} node(s) failed: {', '.join(failed)}; "
                  f"nodes run once, so create a new {present_type} node first")
        next_action = (f"mdclaw create_node --job-dir {jd} --node-type {present_type}"
                       f"  (then run it, then create the {node_type} node)")
    else:
        reason = (f"{len(all_candidates)} {present_type} nodes are candidates: "
                  f"{describe_nodes(nodes_index, candidates)}"
                  + (f" (+{omitted} more)" if omitted else ""))
        next_action = candidate_commands[0]
    message = (
        f"Cannot choose a parent for node type '{node_type}': {reason}. "
        "Pass --parent-node-ids explicitly."
    )
    return {
        "success": False,
        "code": "parent_required",
        "error": message,
        "message": message,
        "errors": [message],
        "hints": [
            f"A {node_type} node hangs from one {' or '.join(preferred) or 'parent'} node; "
            "pending and running parents are valid when building a chain to submit "
            "with Slurm dependencies.",
            *candidate_commands[:3],
        ],
        "candidate_parent_node_ids": candidates,
        "candidate_parent_count": len(all_candidates),
        "candidate_parents": [
            {"node_id": nid, "status": nodes_index.get(nid, {}).get("status")}
            for nid in candidates
        ],
        "candidate_commands": candidate_commands,
        "next_action": next_action,
        "dag": dag_snapshot(nodes_index),
    }


def _stages_between(parent_type: Optional[str], node_type: str) -> list[str]:
    """Stages a parent of an earlier type still has to pass through before
    it can carry a ``node_type`` child (topo before prod: min, eq)."""
    if parent_type not in NODE_TYPE_ORDER or node_type not in NODE_TYPE_ORDER:
        return []
    start, end = NODE_TYPE_ORDER.index(parent_type), NODE_TYPE_ORDER.index(node_type)
    # prod and fep are alternatives, not stages to pass through.
    alternatives = {"prod": {"fep"}, "fep": {"prod"}}.get(node_type, set())
    return [stage for stage in NODE_TYPE_ORDER[start + 1:end] if stage not in alternatives]


def _parent_type_error(node_type: str, parents: list[str], nodes_index: dict, jd) -> Optional[dict]:
    """Refuse a parent of a type the stage cannot consume.

    Until 2026-09-28 only the run-time context check applied
    ``_ALLOWED_PARENT_TYPES``, and it ran inside the Slurm job after the
    agent had left the session: 004_membrane_5zkb r3 of campaign v4 created
    ``prod`` under ``topo``, submitted it, and learnt nothing until the job
    failed (027 and 039 likewise). The same table is applied here, where the
    refusal reaches an agent that still has time to fix it.
    """
    allowed = _ALLOWED_PARENT_TYPES.get(node_type, frozenset())
    for pid in parents:
        ptype = nodes_index.get(pid, {}).get("type")
        if ptype in allowed:
            continue
        message = (
            f"A {node_type} node cannot hang from {pid} ({ptype}): its parent must be "
            f"a {' or '.join(sorted(allowed)) or 'root'} node. Stages run in order "
            f"{STAGE_CHAIN_TEXT}."
        )
        missing = _stages_between(ptype, node_type)
        if missing:
            message += f" {pid} still needs {', '.join(missing)} before a {node_type}."
        resolved = _auto_resolve_parent(node_type, nodes_index)
        if resolved is not None:
            next_action = (f"mdclaw create_node --job-dir {jd} --node-type {node_type} "
                           f"--parent-node-ids {resolved}")
            hints = [f"Omit --parent-node-ids and create_node picks {resolved} itself "
                     f"(the open {nodes_index[resolved].get('type')} leaf)."]
            candidates = [resolved]
        else:
            fallback = _parent_required_error(node_type, nodes_index, jd)
            next_action = fallback["next_action"]
            hints = fallback["hints"]
            candidates = fallback["candidate_parent_node_ids"]
        return {
            "success": False,
            "code": "parent_type_invalid",
            "error": message,
            "message": message,
            "errors": [message],
            "warnings": [],
            "hints": hints,
            "invalid_parent_node_id": pid,
            "invalid_parent_type": ptype,
            "allowed_parent_types": sorted(allowed),
            "candidate_parent_node_ids": candidates,
            "next_action": next_action,
            "dag": dag_snapshot(nodes_index),
            "recoverable": True,
        }
    return None


_EQ_UNDER_TOPO_WARNING = (
    "eq_parent_is_topo: {topo_id} has no min node, so this eq starts from the "
    "unminimized topology state. The canonical chain is topo > min > eq: "
    "mdclaw create_node --job-dir {jd} --node-type min --parent-node-ids {topo_id}, "
    "then the eq under that min (retire this one with update_workflow_state --abandon)."
)


def _eq_under_topo_error(topo_id: str, nodes_index: dict, jd) -> Optional[dict]:
    """Refuse ``eq`` directly under a ``topo`` that already has a ``min``.

    ``topo -> eq`` is kept for DAGs made before the min stage existed. A job
    whose topo carries a min node is not one of them: 004_membrane_5zkb r3
    created min, eq and prod all under topo_001, so the eq equilibrated the
    unminimized state and min_001 completed unused.
    """
    chain = {nid for nid, info in nodes_index.items()
             if info.get("type") == "min" and topo_id in (info.get("parents") or [])}
    if not chain:
        return None
    # min -> min chains under the topo: the eq hangs from a live tip (a min
    # no live min continues), as _auto_resolve_parent would pick it.
    queue = list(chain)
    while queue:
        nid = queue.pop()
        for cid, info in nodes_index.items():
            if (info.get("type") == "min" and nid in (info.get("parents") or [])
                    and cid not in chain):
                chain.add(cid)
                queue.append(cid)
    live_chain = [nid for nid in sorted(chain)
                  if nodes_index[nid].get("status") in _ELIGIBLE_PARENT_STATUSES]
    continued = {pid for nid in live_chain for pid in (nodes_index[nid].get("parents") or [])}
    live = [nid for nid in live_chain if nid not in continued]
    tips = sorted(chain)
    prefix = f"mdclaw create_node --job-dir {jd} --node-type eq --parent-node-ids"
    if len(live) == 1:
        next_action = f"{prefix} {live[0]}"
    elif live:
        next_action = f"{prefix} <one of {', '.join(live)}>"
    else:
        next_action = (
            f"mdclaw create_node --job-dir {jd} --node-type min --parent-node-ids {topo_id}"
            f"  (the min under {topo_id} failed; run the new min, then create the eq under it)"
        )
    message = (
        f"An eq node under {topo_id} would skip its min node "
        f"({describe_nodes(nodes_index, tips)}) and equilibrate the unminimized topology "
        "state; equilibration hangs from the min node (topo > min > eq). topo > eq is "
        "only for older DAGs that have no min."
    )
    return {
        "success": False,
        "code": "eq_parent_should_be_min",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": ["Omit --parent-node-ids and create_node picks the open min leaf itself."],
        "candidate_parent_node_ids": live,
        "next_action": next_action,
        "dag": dag_snapshot(nodes_index),
        "recoverable": True,
    }


def _referenced_node_missing_error(ref: str, node_type: str, parents: list[str], deps: list[str],
                                   nodes_index: dict, jd) -> dict:
    """A parent/dependency id that is not in the job, with the ids that are.

    Agents passed a stage name (``--parent-node-ids eq``) or a guessed id;
    the reply names the nodes of that type and the command with the one the
    DAG would choose.
    """
    ref_type = normalize_node_type(ref)
    if ref_type is None:
        prefix = str(ref).split("_", 1)[0]
        ref_type = normalize_node_type(prefix) if prefix != ref else None
    same = nodes_of_type(nodes_index, ref_type) if ref_type else []
    usable = [nid for nid in same if nodes_index[nid].get("status") != "failed"]
    referenced = {p for info in nodes_index.values() for p in (info.get("parents") or [])}
    leaves = [nid for nid in usable if nid not in referenced]
    pick = leaves[0] if len(leaves) == 1 else (usable[0] if len(usable) == 1 else None)
    is_type = normalize_node_type(ref) is not None
    message = (f"Referenced node '{ref}' does not exist in this job"
               + (f": '{ref}' is a node type; parents are node ids such as "
                  f"{', '.join(same[:3]) or ref_type + '_001'}" if is_type else ""))
    hints = []
    if ref_type:
        shown, omitted = cap_ids(same)
        hints.append(f"{ref_type} nodes in this job: "
                     + (describe_nodes(nodes_index, shown) + (f" (+{omitted} more)" if omitted else "")
                        if same else "none"))
    else:
        shown, omitted = cap_ids(list(nodes_index))
        hints.append("Nodes in this job: " + (describe_nodes(nodes_index, shown) or "none"))
    if pick:
        fixed_parents = [pick if p == ref else p for p in parents]
        fixed_deps = [pick if d == ref else d for d in deps]
        next_action = f"mdclaw create_node --job-dir {shlex.quote(str(jd))} --node-type {node_type}"
        if fixed_parents:
            next_action += " --parent-node-ids " + " ".join(fixed_parents)
        if fixed_deps:
            next_action += " --dependency-node-ids " + " ".join(fixed_deps)
    else:
        next_action = f"mdclaw create_node --job-dir {shlex.quote(str(jd))} --node-type {node_type}"
        hints.append("Without --parent-node-ids the parent is auto-resolved when the frontier is "
                     "unambiguous (parent_required lists the candidates otherwise).")
    return {
        "success": False,
        "code": "referenced_node_missing",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "candidate_parent_node_ids": usable[:20],
        "next_action": next_action,
        "dag": dag_snapshot(nodes_index),
        "recoverable": True,
    }


def _invalid_node_type_error(requested, job_dir) -> dict:
    order = " > ".join(NODE_TYPE_ORDER)
    suggestion = suggest_node_type(requested)
    message = (
        f"'{requested}' is not a node type. Node types in workflow order: {order}."
        + (f" '{requested}' looks like the {suggestion} stage." if suggestion else "")
    )
    hints = [
        "Node types name DAG stages, not tools: source (fetch/register a structure), "
        "prep (prepare_complex: split, clean, merge), solv (solvate_structure or "
        "embed_in_membrane), topo (build_amber_system or build_hybrid_system), min, eq, "
        "prod, fep (run_fep lambda windows), analyze.",
        "Stage tools per type: mdclaw --workflow",
    ]
    return {
        "success": False,
        "code": "invalid_node_type",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "valid_node_types": list(NODE_TYPE_ORDER),
        "suggested_node_type": suggestion,
        "next_action": (
            f"mdclaw create_node --job-dir {job_dir} --node-type {suggestion or '<type>'}"
        ),
        "recoverable": True,
    }


def _structured_node_id_error(candidate, node_type: str) -> Optional[dict]:
    """Refuse a driver-supplied id that does not follow the structured rule
    (``STRUCTURED_NODE_ID_RE``) or names another node type."""
    match = STRUCTURED_NODE_ID_RE.match(candidate) if isinstance(candidate, str) else None
    if match is not None and match.group("type") == node_type:
        return None
    message = (
        f"Node id {candidate!r} does not follow the structured rule "
        f"'{node_type}_<scope>_<letter><4 digits>...' (scope: a lowercase word of "
        "up to 16 letters and digits), e.g. 'prod_h3flip_r0013_w0050'"
    )
    return {
        "success": False,
        "code": "node_id_invalid",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "next_action": (
            "Omit _node_id for a sequential id, or fix the scope word and the "
            "numbered parts."
        ),
        "recoverable": True,
    }


def _split_node_id_list(values: Optional[list[str]]) -> Optional[list[str]]:
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for value in values:
        for part in str(value).replace(",", " ").split():
            if part not in out:
                out.append(part)
    return out


def create_node(
    job_dir: str,
    node_type: str,
    parent_node_ids: Optional[list[str]] = None,
    dependency_node_ids: Optional[list[str]] = None,
    label: Optional[str] = None,
    conditions: Optional[dict] = None,
    continue_from: Optional[str] = None,
    node_id: Optional[str] = None,
    _node_id: Optional[str] = None,
    _metadata: Optional[dict] = None,
) -> dict:
    """Create a new node directory and register it in ``progress.json``.

    ``continue_from`` is sugar for ``parent_node_ids=[<prod_id>]`` intended
    for ``prod`` nodes that extend a previous ``prod`` run. It documents
    intent in the call site and validates that the named ancestor is an
    actual ``prod`` node (so ``restart_from`` auto-resolution behaves as
    expected). It is mutually exclusive with ``parent_node_ids``; mixing
    the two is rejected to avoid ambiguity.

    ``node_id`` exists only so CLI callers who naturally pass the global or
    per-tool ``--node-id`` flag receive a structured error. IDs are always
    allocated by this function and are never caller-selectable.

    ``_node_id`` is for Python drivers that create many nodes under one
    naming rule (the rounds of a sampling scheme): a structured id
    ``<type>_<scope>_<letter><4 digits>...`` such as
    ``prod_h3flip_r0013_w0050`` (``STRUCTURED_NODE_ID_RE``), which sorts a
    directory listing by scheme, round and replica and leaves sequential
    allocation untouched. Underscore-prefixed, so it never becomes a CLI
    flag; agents do not choose ids. ``_metadata`` is the same drivers'
    creation-time metadata (the round, replica and weight of a segment): it
    is merged into ``node.json.metadata`` next to ``continued_from`` and
    survives completion, unlike ``conditions``, which are a contract the
    stage tool must cross-check.

    Returns::

        {
            "success": True,
            "node_id": "eq_001",
            "node_dir": "<job_dir>/nodes/eq_001",
            "artifacts_dir": "<job_dir>/nodes/eq_001/artifacts",
            "next_command": "mdclaw explain_node --job-dir ... --node-id eq_001",
        }
    """
    prepared = _create_node_prepare(job_dir, node_type, parent_node_ids, dependency_node_ids,
                                    continue_from, node_id, _node_id, _metadata)
    if not prepared.get("ok"):
        return prepared
    jd = prepared["jd"]
    screened = _screen_conditions(jd, prepared, conditions, label)
    if screened.get("success") is False:
        return screened
    conditions = screened["conditions"]
    jd.mkdir(parents=True, exist_ok=True)
    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        progress = _load_progress_v3(pj, create_if_missing=True)
        outcome = _create_node_in_progress(
            jd, progress, node_type=prepared["node_type"], parents=prepared["parents"], deps=prepared["deps"],
            label=label, conditions=conditions, continue_from=prepared["continue_from"],
            _node_id=_node_id, _metadata=_metadata)
        if not outcome.get("_created"):
            return outcome
        if conflict := _publish_new_nodes(jd, progress, [outcome]):
            return conflict
    result = _create_node_finish(job_dir, jd, outcome)
    if screened["warnings"]:
        result["warnings"] = [*result.get("warnings", []), *screened["warnings"]]
    return result


def _screen_conditions(jd: Path, prepared: dict, conditions, label: Optional[str]) -> dict:
    """Refuse declared conditions no stage tool of the node type can verify.

    ``condition_key_unknown`` before anything is written, with the reported
    key (and the value converted to its unit) each refused key most likely
    meant and the corrected ``create_node`` command. Curated aliases
    (``chains`` -> ``select_chains``) are recorded under the reported key.
    """
    if not isinstance(conditions, dict) or not conditions:
        return {"conditions": conditions, "warnings": []}
    from mdclaw.node.condition_hints import screen_declared_conditions
    from mdclaw.node.condition_vocabulary import node_types_reporting, stage_condition_vocabulary

    node_type = prepared["node_type"]
    vocabulary = stage_condition_vocabulary(node_type)
    if vocabulary is None:
        return {"conditions": conditions, "warnings": []}
    screened = screen_declared_conditions(vocabulary, conditions)
    warnings = [f"declared condition {old!r} recorded as {new!r} (the key the stage tool reports)"
                for old, new in screened["renamed"].items()]
    if not screened["unknown"]:
        return {"conditions": screened["conditions"], "warnings": warnings}
    suggested = dict(screened["conditions"])
    described, dropped = [], []
    for entry in screened["unknown"]:
        key = entry["key"]
        if "suggested_key" in entry:
            suggested[entry["suggested_key"]] = entry["suggested_value"]
            described.append(f"{key!r} (use {entry['suggested_key']!r}: {entry['suggested_value']!r})")
            continue
        dropped.append(key)
        text = repr(key)
        if entry.get("did_you_mean"):
            text += f" (did you mean {' or '.join(repr(k) for k in entry['did_you_mean'])}?)"
        elsewhere = [t for t in node_types_reporting(key) if t != node_type]
        if elsewhere:
            text += f" (a {'/'.join(elsewhere)} condition: declare it on that node)"
        described.append(text)
    message = (f"--conditions of a {node_type} node: {', '.join(described)} "
               f"{'is' if len(described) == 1 else 'are'} not reported by any {node_type} stage tool, "
               "so the node could never run (a declared condition must be cross-checked). "
               "Nothing was created.")
    command = f"mdclaw create_node --job-dir {shlex.quote(str(jd))} --node-type {node_type}"
    if prepared.get("continue_from"):
        command += f" --continue-from {prepared['continue_from']}"
    elif prepared.get("parents"):
        command += " --parent-node-ids " + " ".join(prepared["parents"])
    if prepared.get("deps"):
        command += " --dependency-node-ids " + " ".join(prepared["deps"])
    if label:
        command += f" --label {shlex.quote(label)}"
    if suggested:
        command += f" --conditions {shlex.quote(json.dumps(suggested))}"
    hints = [f"Keys a {node_type} node can declare: {', '.join(sorted(vocabulary))}",
             "Declare only values you also pass to the stage tool; record other intent in --label "
             "or the study plan."]
    if dropped:
        hints.insert(0, f"The corrected command drops {', '.join(repr(k) for k in dropped)}.")
    return {
        "success": False,
        "code": "condition_key_unknown",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": warnings,
        "hints": hints,
        "unknown_condition_keys": [entry["key"] for entry in screened["unknown"]],
        "suggested_conditions": suggested,
        "accepted_condition_keys": sorted(vocabulary),
        "next_action": command,
        "recoverable": True,
    }


def _node_id_conflict(jd: Path, node_id: str, nodes_index: Optional[dict] = None) -> dict:
    indexed = nodes_index is not None and node_id in nodes_index
    message = f"Node id '{node_id}' already exists in this job"
    job_arg = shlex.quote(str(jd))
    return {
        "success": False,
        "code": "node_id_exists",
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "existing_node_id": node_id,
        "next_action": (
            f"Use the existing node: mdclaw explain_node --job-dir {job_arg} --node-id {node_id}"
            if indexed else
            f"Check that the original {node_id}/node.json is accessible and complete, "
            f"then run mdclaw rebuild_progress_index --job-dir {job_arg} before retrying."
        ),
        **({"dag": dag_snapshot(nodes_index)} if nodes_index is not None else {}),
    }


def _publish_new_nodes(jd: Path, progress: dict, created: list[dict]) -> Optional[dict]:
    """Stage before publishing. A round has a durable, replayable decision."""
    if publication.pending(jd):
        message = "An earlier node publication has not finished."
        return {"success": False, "code": "progress_unreadable", "message": message,
                "errors": [message], "next_action": f"Run mdclaw rebuild_progress_index --job-dir {shlex.quote(str(jd))}."}
    with tempfile.TemporaryDirectory(dir=jd, prefix=".creating-") as tmp:
        stage = Path(tmp) / "nodes"
        records = {entry["node_id"]: entry.pop("_record") for entry in created}
        for node_id, record in records.items():
            staged = stage / node_id
            (staged / "artifacts").mkdir(parents=True)
            _atomic_write_json(staged / "node.json", record)
        batch = len(records) > 1 or any(_scheme_id(r["metadata"]) for r in records.values())
        if batch:
            publication.publish_batch(jd, stage, records)
        else:
            path = created[0]["node_dir"]
            try:
                path.mkdir(parents=True)
            except FileExistsError:
                return _node_id_conflict(jd, path.name)
            try:
                os.rename(stage / path.name, path)
            except BaseException:
                try:
                    path.rmdir()
                except OSError:
                    logger.warning("Preserved nonempty or inaccessible node directory %s", path)
                raise
        _atomic_write_json(jd / "progress.json", progress)
        if batch:
            publication.finish_batch(jd, Path(tmp))


def _create_nodes_bulk(
    job_dir: str, specs: list[dict], *, validate_progress: Optional[Callable[[dict], None]] = None,
) -> list[dict]:
    """Create several nodes under one ``progress.lock`` with one index write
    and no per-node preflight: a driver creating a round of segments on a
    large DAG (a 26k-node index rewritten per node made the driver's own
    work most of a round's wall time). Each spec holds the keyword
    arguments of ``create_node`` (``node_type``, ``parent_node_ids``,
    ``dependency_node_ids``, ``label``, ``conditions``, ``continue_from``,
    ``_node_id``, ``_metadata``). Stops at the first failure; the nodes made
    before it are registered, and the results (one per spec processed) say
    which. A planned round must pass validation as a whole. The planner
    can reject a stale plan under the publication lock via validate_progress."""
    results: list[dict] = []
    prepared_specs: list[tuple[dict, dict]] = []
    for spec in specs:
        prepared = _create_node_prepare(
            job_dir, spec["node_type"], spec.get("parent_node_ids"), spec.get("dependency_node_ids"),
            spec.get("continue_from"), None, spec.get("_node_id"), spec.get("_metadata"))
        if not prepared.get("ok"):
            results.append(prepared)
            return results
        prepared_specs.append((spec, prepared))
    if not prepared_specs:
        return results
    jd = prepared_specs[0][1]["jd"]
    jd.mkdir(parents=True, exist_ok=True)
    created: list[dict] = []
    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        progress = _load_progress_v3(pj, create_if_missing=True)
        if validate_progress is not None:
            validate_progress(progress)
        for spec, prepared in prepared_specs:
            outcome = _create_node_in_progress(
                jd, progress, node_type=prepared["node_type"], parents=prepared["parents"],
                deps=prepared["deps"], label=spec.get("label"), conditions=spec.get("conditions"),
                continue_from=prepared["continue_from"], _node_id=spec.get("_node_id"),
                _metadata=spec.get("_metadata"))
            if outcome.get("_created"):
                created.append(outcome)
            else:
                results.append(outcome)
                break
        if results and any(_scheme_id(spec.get("_metadata")) for spec in specs):
            return results
        if created and (conflict := _publish_new_nodes(jd, progress, created)):
            return [conflict]
    finished = [_create_node_finish(job_dir, jd, outcome, preflight=False) for outcome in created]
    return finished + results


def _create_node_prepare(
    job_dir: str,
    node_type: str,
    parent_node_ids: Optional[list[str]],
    dependency_node_ids: Optional[list[str]],
    continue_from: Optional[str],
    node_id: Optional[str],
    _node_id: Optional[str],
    _metadata: Optional[dict],
) -> dict:
    """The checks of ``create_node`` that need no index: an error dict
    (``success`` False) or the normalized arguments (``ok`` True)."""
    if node_id is not None:
        message = (
            "create_node assigns the node id automatically; do not supply "
            f"node_id={node_id!r}. Use the node_id returned by create_node."
        )
        return {
            "success": False,
            "code": "create_node_id_not_allowed",
            "error": message,
            "message": message,
            "errors": [message],
            "warnings": [],
            "next_action": (
                "Omit --node-id, run create_node, and use the node_id it returns."
            ),
            "recoverable": True,
        }

    requested_node_type = node_type
    node_type = normalize_node_type(node_type)
    if node_type is None:
        return _invalid_node_type_error(requested_node_type, job_dir)
    if _node_id is not None:
        structured_error = _structured_node_id_error(_node_id, node_type)
        if structured_error is not None:
            return structured_error
    if _metadata is not None and (
        not isinstance(_metadata, dict)
        or set(_metadata) & set(OPERATIONAL_METADATA_KEYS)
        or "continued_from" in _metadata
    ):
        raise ValueError(
            "_metadata must be a dict without operational keys "
            f"{OPERATIONAL_METADATA_KEYS} or continued_from"
        )

    # The CLI collects ``--parent-node-ids a b c`` with nargs='+'; agents also
    # write ``a,b,c`` (one token), which used to fail as a missing node named
    # "a,b,c". Node ids never contain commas or spaces, so split.
    parent_node_ids = _split_node_id_list(parent_node_ids)
    dependency_node_ids = _split_node_id_list(dependency_node_ids)

    # continue_from sugar: only for prod nodes, and only one of
    # continue_from / parent_node_ids may be given.
    if continue_from is not None:
        if node_type != "prod":
            return {
                "success": False,
                "code": "continue_from_invalid_node_type",
                "error": (
                    "continue_from is only valid for node_type='prod' "
                    f"(got '{node_type}')"
                ),
            }
        if parent_node_ids:
            return {
                "success": False,
                "code": "continue_from_parents_conflict",
                "error": (
                    "continue_from and parent_node_ids are mutually "
                    "exclusive — pass one or the other"
                ),
            }
        parent_node_ids = [continue_from]

    jd = Path(job_dir).resolve()
    parents = parent_node_ids or []
    deps = dependency_node_ids or []

    # Invariant: ``source`` is the DAG root for structure acquisition. It
    # records a structural source bundle (PDB/AlphaFold/local file/prediction)
    # and must not depend on any other node. A job_dir is limited to one source
    # bundle root so prep can select a concrete structure unambiguously.
    if node_type == "source":
        if parents:
            return {
                "success": False,
                "code": "source_cannot_have_parents",
                "error": (
                    "source nodes are DAG roots and cannot have "
                    f"parent_node_ids (got {parents})"
                ),
            }
        if deps:
            return {
                "success": False,
                "code": "source_cannot_have_dependencies",
                "error": (
                    "source nodes are DAG roots and cannot have "
                    f"dependency_node_ids (got {deps})"
                ),
            }

    return {"ok": True, "node_type": node_type, "parents": parents, "deps": deps,
            "continue_from": continue_from, "jd": jd}


def _create_node_in_progress(
    jd: Path,
    progress: dict,
    *,
    node_type: str,
    parents: list[str],
    deps: list[str],
    label: Optional[str],
    conditions: Optional[dict],
    continue_from: Optional[str],
    _node_id: Optional[str],
    _metadata: Optional[dict],
) -> dict:
    """Validate against the loaded index, write ``node.json`` and register
    the node in ``progress`` (not yet written to disk). Called under
    ``progress.lock`` by ``create_node`` (one node, one index write) and by
    ``_create_nodes_bulk`` (a round of segments, one index write)."""
    from mdclaw.node.validation import fixed_condition_error

    error = fixed_condition_error(node_type, conditions)
    if error:
        return error
    scheme_id = _scheme_id(_metadata)
    if scheme_id and _closed_scheme(progress, scheme_id):
        return {
            "success": False, "code": "rounds_scheme_closed",
            "message": f"Scheme {scheme_id!r} was closed before node creation.",
            "next_action": "Analyze completed segments or set up a new scheme.",
        }
    nodes_index = progress.get("nodes", {})

    # Soft study-first check: the source node is the entry point of a job
    # DAG, so this is the one place to flag a job created outside a study.
    # Non-blocking by design — bare job_dirs remain valid for tests, repair,
    # and advanced use — but weak agents get an actionable, branchable signal
    # instead of a silent convention violation. See the study-first design
    # decision in docs/developer/architecture.md.
    study_context_missing = node_type == "source" and not _job_has_study_context(
        jd, progress.get("params", {}) or {}
    )

    # Auto-resolve the canonical forward parent when none was supplied.
    # Removes the most common weak-agent failure: hardcoding a literal
    # example id (e.g. ``topo_001``) that does not match the real DAG.
    auto_parent_node_id: Optional[str] = None
    if (
        not parents
        and continue_from is None
        and node_type in _AUTO_PARENT_PREFERENCE
    ):
        resolved = _auto_resolve_parent(node_type, nodes_index)
        if resolved is not None:
            parents = [resolved]
            auto_parent_node_id = resolved

    # Canonical study jobs must not accumulate non-runnable parentless
    # nodes. Bare job directories remain available to low-level repair and
    # tests, but normal CLI workflows get an actionable error before any
    # node directory or progress entry is written.
    if (
        node_type != "source"
        and not parents
        and _job_has_study_context(jd, progress.get("params", {}) or {})
    ):
        return _parent_required_error(node_type, nodes_index, jd)

    # Validate parent/dependency references
    for ref in parents + deps:
        if ref not in nodes_index:
            return _referenced_node_missing_error(ref, node_type, parents, deps, nodes_index, jd)

    # If continue_from was used, the referenced node must be a prod node.
    if continue_from is not None:
        ref_type = nodes_index.get(continue_from, {}).get("type")
        if ref_type != "prod":
            return {
                "success": False,
                "code": "continue_from_not_prod",
                "error": (
                    f"continue_from='{continue_from}' must reference a "
                    f"prod node (got type='{ref_type}')"
                ),
            }

    # A parent the stage cannot consume is refused now, not only when the
    # tool runs (analyze keeps its own check, with the layer advice, below).
    if node_type != "analyze":
        type_error = _parent_type_error(node_type, parents, nodes_index, jd)
        if type_error is not None:
            return type_error
    creation_warnings: list[str] = []
    if node_type == "eq":
        for pid in parents:
            if nodes_index[pid].get("type") != "topo":
                continue
            legacy_error = _eq_under_topo_error(pid, nodes_index, jd)
            if legacy_error is not None:
                return legacy_error
            if _job_has_study_context(jd, progress.get("params", {}) or {}):
                creation_warnings.append(_EQ_UNDER_TOPO_WARNING.format(topo_id=pid, jd=jd))

    existing_source_nodes = [
        nid for nid, info in nodes_index.items()
        if info.get("type") == "source"
    ]
    if node_type == "source" and existing_source_nodes:

        existing = existing_source_nodes[0]
        existing_status = nodes_index.get(existing, {}).get("status")
        if existing_status == "pending" and not parents and not deps:
            # bootstrap_md_workflow creates the source node; an agent or
            # skill page that then asks for one wants that node, not a
            # duplicate and not an error. Hand it back unchanged.
            node_dir = jd / "nodes" / existing
            return {
                "success": True,
                "node_id": existing,
                "node_dir": str(node_dir),
                "artifacts_dir": str(node_dir / "artifacts"),
                "reused_existing_node": True,
                "warnings": [
                    f"{existing} already exists and is pending; a job has one "
                    "source node, so it is reused instead of creating another."
                ],
                "next_command": (
                    f"mdclaw explain_node --job-dir {jd} --node-id {existing}"
                ),
                "dag": dag_snapshot(nodes_index),
            }
        message = (
            f"This job's source is {describe_nodes(nodes_index, [existing])}; "
            "one source per job. Continue from it instead of creating another, "
            "or use another study job for a distinct source."
        )
        if existing_status == "completed":
            next_action = (
                f"mdclaw create_node --job-dir {jd} --node-type prep "
                f"--parent-node-ids {existing}"
            )
        else:
            next_action = (
                f"mdclaw explain_node --job-dir {jd} --node-id {existing}"
                "  (then run the source tool on it)"
            )
        return {
            "success": False,
            "code": "source_already_exists",
            "error": message,
            "message": message,
            "errors": [message],
            "existing_node_id": existing,
            "existing_node_status": existing_status,
            "hints": [next_action],
            "next_action": next_action,
            "dag": dag_snapshot(nodes_index),
        }

    # Analyze nodes accept N ≥ 1 parents — multiple prods for
    # comparing replicates/temperatures (Phase 3 multi-branch), or
    # multiple analyze nodes to compose previously-concatenated
    # branches downstream. Mixed shapes (one prod + one analyze)
    # are rejected because the DAG semantics diverge: prods need
    # chain-walking, analyze already expose a ready trajectory.
    if node_type == "analyze":
        if len(parents) < 1:
            return {
                "success": False,
                "code": "analyze_requires_parent",
                "error": (
                    "analyze nodes require at least 1 parent. For "
                    "downstream analyses, parent the analyze node "
                    "whose trajectory you want to consume; for "
                    "concatenation, parent one or more prod nodes."
                ),
            }
        parent_types: list[str] = []
        for pid in parents:
            parent_entry = nodes_index.get(pid)
            if parent_entry is None:
                return {
                    "success": False,
                    "code": "analyze_parent_missing",
                    "error": (
                        f"analyze parent '{pid}' does not exist in "
                        "this job's progress.json"
                    ),
                }
            pt = parent_entry.get("type")
            if pt not in ("prod", "fep", "analyze"):
                message = (
                    f"analyze parent must be a 'prod', 'fep' or "
                    f"'analyze' node; got '{pid}' of type "
                    f"'{pt}'. For DCD concatenation from the "
                    "prod chain, parent one or more prods. For "
                    "alchemical free energies, parent the fep "
                    "window nodes. For downstream analyses, "
                    "parent the analyze node(s) whose outputs "
                    "you want to consume. To evaluate the structure "
                    f"of '{pid}' itself, run a short prod from it and "
                    "analyze that (a rounds scheme evaluates its start "
                    "node's pcoord in setup_rounds)."
                )
                return {
                    "success": False,
                    "code": "analyze_parent_invalid_type",
                    "error": message,
                    "message": message,
                    "errors": [message],
                    "next_action": (
                        f"mdclaw create_node --job-dir {jd} --node-type prod "
                        f"--parent-node-ids {pid}  (then run it and analyze the prod)"
                    ),
                }
            parent_types.append(pt)
        if len(set(parent_types)) > 1:
            return {
                "success": False,
                "code": "analyze_parents_mixed",
                "error": (
                    "analyze nodes cannot mix prod, fep and analyze "
                    f"parents; got {parent_types}. Decide which "
                    "layer you're operating at: concatenate prod "
                    "chains (all parents = prod), estimate a free "
                    "energy (all parents = fep), OR consume "
                    "already-produced analyze outputs (all "
                    "parents = analyze)."
                ),
            }
        conditions_error = _validate_analyze_conditions(conditions)
        if conditions_error:
            return {
                "success": False,
                "code": "analyze_conditions_invalid",
                "error": conditions_error,
            }
        if (
            isinstance(conditions, dict)
            and conditions.get("analysis_data_scope") == "alchemical"
            and (not parent_types or set(parent_types) != {"fep"})
        ):
            return {
                "success": False,
                "code": "analyze_conditions_invalid",
                "error": (
                    "analysis_data_scope 'alchemical' requires fep parents "
                    f"(got {sorted(set(parent_types))}); parent the analyze node to the "
                    "completed run_fep nodes."
                ),
            }
        if (
            isinstance(conditions, dict)
            and conditions.get("analysis_data_scope") != "alchemical"
            and parent_types and set(parent_types) == {"fep"}
        ):
            return {
                "success": False,
                "code": "analyze_conditions_invalid",
                "error": (
                    "analyze nodes over fep parents use analysis_data_scope "
                    "'alchemical' (analyze_fep runs MBAR; there is no production chain)."
                ),
            }
        if (
            isinstance(conditions, dict)
            and conditions.get("analysis_data_scope") == "comparison"
            and (len(parents) != 2 or set(parent_types) != {"analyze"})
        ):
            return {
                "success": False,
                "code": "comparison_requires_two_analyze",
                "error": (
                    "comparison analyze nodes require exactly two "
                    "analyze parents. Create one production_chain "
                    "analyze node per branch first, then compare "
                    "those analyze nodes."
                ),
            }

    if node_type == "prep":
        source_lineages = set()
        queue = list(parents)
        seen = set()
        while queue:
            ref = queue.pop(0)
            if ref in seen:
                continue
            seen.add(ref)
            info = nodes_index.get(ref, {})
            if info.get("type") == "source":
                source_lineages.add(ref)
            queue.extend(info.get("parents", []))
        if len(source_lineages) > 1:
            return {
                "success": False,
                "code": "multiple_source_roots",
                "error": (
                    "prep nodes must descend from at most one source root; "
                    f"got multiple source ancestors {sorted(source_lineages)}. "
                    "Use one source bundle per job."
                ),
            }

    # Check both id formats before staging. Publication also requires an
    # exclusive directory claim, even when both cached reads miss the node.
    node_id = _node_id or _next_node_id(nodes_index, node_type)
    while not _node_id and publication.legacy_lock_only(jd / "nodes" / node_id):
        node_id = f"{node_type}_{int(node_id.rsplit('_', 1)[1]) + 1:03d}"
    node_dir = jd / "nodes" / node_id
    indexed = node_id in nodes_index
    if indexed or os.path.lexists(node_dir):
        return _node_id_conflict(jd, node_id, nodes_index)

    artifacts_dir = node_dir / "artifacts"

    now = datetime.now(timezone.utc).isoformat()

    # Write node.json
    node_metadata: dict = dict(_metadata or {})
    if continue_from is not None:
        node_metadata["continued_from"] = continue_from
    node_data = {
        "schema_version": SCHEMA_VERSION,
        "node_id": node_id,
        "node_type": node_type,
        "status": "pending",
        "parent_node_ids": parents,
        "dependency_node_ids": deps,
        "label": label,
        "created_at": now,
        "updated_at": now,
        "conditions": conditions or {},
        "artifacts": {},
        "metadata": node_metadata,
        "warnings": ([_STUDY_CONTEXT_WARNING] if study_context_missing else []) + creation_warnings,
    }
    # Reserve the ID in this batch. The caller publishes all prepared records.
    nodes_index[node_id] = _node_progress_summary(node_data)
    progress["nodes"] = nodes_index
    return {"success": True, "_created": True, "_record": node_data, "node_id": node_id, "node_dir": node_dir,
            "artifacts_dir": artifacts_dir, "parents": parents, "label": label, "node_type": node_type,
            "auto_parent_node_id": auto_parent_node_id, "study_context_missing": study_context_missing,
            "warnings": creation_warnings}


def _create_node_finish(job_dir: str, jd: Path, outcome: dict, *, preflight: bool = True) -> dict:
    """Event, log and result of a node ``_create_node_in_progress`` made;
    ``preflight`` adds the read-only ``explain_node`` (an index load and
    input resolution per node — drivers creating a round skip it)."""
    node_id = outcome["node_id"]
    node_type = outcome["node_type"]
    parents = outcome["parents"]
    label = outcome["label"]
    node_dir = outcome["node_dir"]
    artifacts_dir = outcome["artifacts_dir"]
    auto_parent_node_id = outcome["auto_parent_node_id"]
    study_context_missing = outcome["study_context_missing"]
    # Event (outside lock — append-only, no race)
    write_event(job_dir, node_id, "node_created", details={
        "node_type": node_type,
        "parent_node_ids": parents,
        "label": label,
    })

    logger.info(f"Node created: {node_id} (type={node_type}, parents={parents})")
    result = {
        "success": True,
        "dag_guidance": DAG_GUIDANCE,
        "node_id": node_id,
        "node_dir": str(node_dir),
        "artifacts_dir": str(artifacts_dir),
        "parent_node_ids": parents,
        "next_command": (
            "mdclaw explain_node "
            f"--job-dir {shlex.quote(str(jd))} --node-id {shlex.quote(node_id)}"
        ),
    }
    # Include the same read-only preflight that next_command exposes. Agents
    # can act on create_node's result without losing validation when they omit
    # the separate discovery call.
    if preflight:
        from mdclaw.node.inputs import explain_node

        result["preflight"] = explain_node(str(jd), node_id)
    if auto_parent_node_id is not None:
        result["auto_resolved_parent"] = auto_parent_node_id
    if outcome.get("warnings"):
        result["warnings"] = list(outcome["warnings"])
    if study_context_missing:
        result["warnings"] = [_STUDY_CONTEXT_WARNING, *result.get("warnings", [])]
        result["study_context"] = {
            "code": "study_context_missing",
            "linked": False,
            "recommendation": (
                "Bootstrap a study with `mdclaw bootstrap_md_workflow` and create "
                "the source node under the returned job_dir."
            ),
        }
    return result


# ── Node JSON helpers ──────────────────────────────────────────────────────


def _commit_status_locked(node_dir: Path, data: dict) -> OSError | None:
    """Publish an already validated transition while its caller holds node.lock.

    Raise before the node commit. Return a persistent index error afterwards
    so the caller can finalize ownership or audit evidence exactly once.
    """
    # Validate the index under both locks before publishing a node
    # transition. Even failure recording must preserve an unseen index.
    jd = node_dir.parent.parent
    node_id = node_dir.name
    canonical_status = data["status"]
    with file_lock(jd / "progress.lock"):
        pj = jd / "progress.json"
        progress = _existing_progress_v3(pj)
        nodes = progress.setdefault("nodes", {})
        nodes[node_id] = _node_progress_summary(data)
        _atomic_write_json(node_dir / "node.json", data)
        starts = _RESERVED_STARTS.get()
        if starts is not None and canonical_status == "running":
            starts.add(node_dir.resolve())
        seals = _INVOCATION_SEALS.get()
        if seals is not None and canonical_status in TERMINAL_NODE_STATUSES:
            seals.add(node_dir.resolve())
        # Both locks still protect the exact validated snapshot. A
        # transient index fault must not cause a second node transition
        # or the replacement of evidence on an already sealed node.
        for attempt in range(2):
            try:
                _atomic_write_json(pj, progress)
                break
            except OSError as exc:
                if attempt:
                    return exc
    return None


def _apply_status(
    job_dir: str,
    node_id: str,
    status: str,
    *,
    payload: Optional[dict] = None,
    clear_metadata_keys: Optional[list[str]] = None,
    artifact_paths_to_verify: Optional[dict] = None,
    observed_slurm_job_id: Optional[str] = None,
) -> None:
    """Check and publish a stage transition using the shared locked writer.

    1. Optionally drop stale fields from ``metadata`` (caller-controlled
       via ``clear_metadata_keys``) — used by :func:`begin_node` to wipe
       a prior failure's ``metadata.errors`` at the start of a fresh
       attempt so a subsequent ``complete_node`` doesn't leave the
       successful node carrying old error strings.
    2. Merge ``status`` + ``updated_at`` (and any caller-supplied
       ``payload`` — e.g. artifacts / metadata / warnings) into
       ``node.json`` under ``node.lock``.
    3. Mirror ``status`` into the ``progress.json`` index under
       ``progress.lock``.

    :func:`update_node_status` (public/CLI), :func:`begin_node`,
    :func:`complete_node`, and :func:`fail_node` all delegate here. Once
    node.json commits, only the derived index may be retried.
    """
    canonical_status = _normalize_node_status(status)
    if canonical_status is None:
        raise ValueError(
            f"Invalid node status {status!r}. Must be one of: {sorted(NODE_STATUSES)}"
        )
    merged: dict = dict(payload or {})
    merged["_status_write"] = canonical_status  # sentinel the node.json writer recognises
    merged["updated_at"] = datetime.now(timezone.utc).isoformat()

    node_dir = Path(job_dir) / "nodes" / node_id
    node_json = node_dir / "node.json"
    with file_lock(node_dir / "node.lock"):
        data = json.loads(node_json.read_text())
        if _node_is_terminal(data):
            raise _sealed_node_error(data)
        if observed_slurm_job_id is not None and not slurm_submission_matches(
                data.get("metadata") or {}, observed_slurm_job_id):
            raise NodeAlreadyRunningError(f"Node '{node_id}' belongs to another Slurm submission.")
        if artifact_paths_to_verify:
            for key, rel_path in artifact_paths_to_verify.items():
                if not isinstance(rel_path, str) or not rel_path:
                    continue
                full_path = node_dir / rel_path
                if not full_path.is_file():
                    raise ValueError(
                        f"complete_node: artifact '{key}' file missing: {rel_path} "
                        f"(expected at {full_path})"
                    )
        if clear_metadata_keys and isinstance(data.get("metadata"), dict):
            for k in clear_metadata_keys:
                data["metadata"].pop(k, None)
        for key, value in merged.items():
            if key == "_status_write":
                data["status"] = value
                continue
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key].update(value)
            elif isinstance(value, list) and key == "warnings":
                existing = data.get("warnings", [])
                existing.extend(value)
                data["warnings"] = existing
            else:
                data[key] = value
        index_error = _commit_status_locked(node_dir, data)
    if canonical_status in TERMINAL_NODE_STATUSES:
        _release_owner(job_dir, node_id)
    if index_error is not None:
        raise OSError(
            f"Node {node_id} committed {canonical_status}, but progress.json could not be updated: "
            f"{index_error}. Restore write access and run mdclaw rebuild_progress_index "
            f"--job-dir {shlex.quote(str(job_dir))}."
        ) from index_error


def update_node_status(job_dir: str, node_id: str, status: str) -> dict:
    """CLI-facing status writer.

    Delegates to :func:`_apply_status` so that every status edit in the
    system flows through the same single path. Returns
    ``{"success": True, "node_id", "status"}`` so it can be exposed as
    a CLI tool. Direct terminal transitions are rejected because their
    evidence must be finalized before the node is sealed.
    """
    canonical_status = _normalize_node_status(status)
    if canonical_status is None:
        return {
            "success": False,
            "error_type": "ValidationError",
            "code": "invalid_node_status",
            "message": (
                f"Invalid node status {status!r}. Must be one of: "
                f"{sorted(NODE_STATUSES)}"
            ),
            "errors": [
                f"status: Invalid node status {status!r}. Must be one of: "
                f"{sorted(NODE_STATUSES)}"
            ],
            "warnings": [],
            "hints": [
                "Use one of the canonical statuses: pending, queued, running, completed, failed",
                "The legacy status 'submitted' is accepted as an alias for 'queued'.",
            ],
            "context": {
                "field": "status",
                "actual": status,
                "expected": sorted(NODE_STATUSES),
                "aliases": NODE_STATUS_ALIASES,
                "code": "invalid_node_status",
            },
            "recoverable": True,
        }
    current = read_node(job_dir, node_id)
    if _node_is_terminal(current):
        return _terminal_node_sealed_response(
            node_id, current.get("status"), node=current, job_dir=job_dir)
    if canonical_status in TERMINAL_NODE_STATUSES:
        node_type = current.get("node_type") or "<type>"
        # explain_node answers with the exact stage-tool command for this node;
        # a "<stage tool> ..." template here got pasted verbatim (v5, 2026-10-29).
        run_command = f"mdclaw explain_node --job-dir {job_dir} --node-id {node_id}"
        message = (
            f"Status {canonical_status!r} is set by the node's stage tool when it "
            "finishes, not by update_workflow_state. Standalone helpers do not "
            f"complete nodes. Run the stage tool for this {node_type} node; "
            f"{run_command} prints its exact command"
        )
        return {
            "success": False,
            "error_type": "ValidationError",
            "code": "node_terminal_transition_reserved",
            "message": message,
            "errors": [message],
            "warnings": [],
            "hints": [
                "A node becomes completed only through its stage tool (see the "
                "'next' block or 'mdclaw --workflow' for the tool of each stage).",
                "update_workflow_state is for operational statuses "
                "(pending/queued/running) and job params.",
            ],
            "next_action": run_command,
            "context": {
                "node_id": node_id,
                "requested_status": canonical_status,
                "code": "node_terminal_transition_reserved",
            },
            "recoverable": True,
        }
    try:
        _apply_status(job_dir, node_id, canonical_status)
    except NodeSealedError as exc:
        # The node became terminal between the pre-check above and the
        # locked write; report it the same way as the pre-check.
        message = str(exc)
        return {
            "success": False,
            "error_type": "ValidationError",
            "code": "node_terminal",
            "message": message,
            "errors": [message],
            "warnings": [],
            "hints": [
                "Create a new node for changed scientific state.",
                "Write operational observations as events instead of mutating terminal node.json records.",
            ],
            "context": {
                "node_id": node_id,
                "requested_status": canonical_status,
                "code": "node_terminal",
            },
            "recoverable": True,
        }
    return {"success": True, "node_id": node_id, "status": canonical_status}


def update_workflow_state(
    job_dir: str,
    node_id: Optional[str] = None,
    status: Optional[str] = None,
    params: Optional[dict] = None,
    clear_slurm_metadata: bool = False,
    abandon: bool = False,
    reason: Optional[str] = None,
) -> dict:
    """Update node status and/or job-level params in one tool.

    Consolidates the former ``update_node_status`` (per-node status) and
    ``update_job_params`` (job-level params, e.g. ``execution_mode``) tools:

    - Pass ``node_id`` + ``status`` to set an operational node status.
    - Pass ``params`` to merge job-level params.
    - Pass ``node_id`` + ``clear_slurm_metadata`` to free a node whose SLURM
      job died without running the tool: the stale ``slurm_job_id`` is removed
      and the node returns to ``pending`` so ``submit_job`` accepts it again
      (refused while squeue still lists the job).
    - Pass ``node_id`` + ``abandon`` to retire a node that never ran and never
      will (created under the wrong parent, superseded by a rebuilt chain). It
      is sealed as ``failed`` with code ``node_abandoned`` and ``reason``, so
      parent auto-resolution and ``parent_required`` candidates skip it.

    ``completed`` is reserved for producer tools calling :func:`complete_node`.
    """
    if status is None and params is None and not clear_slurm_metadata and not abandon:
        return {
            "success": False,
            "code": "update_state_no_target",
            "errors": ["Provide status (with node_id), params, clear_slurm_metadata or abandon."],
            "warnings": [],
        }

    result: dict = {"success": True, "warnings": [], "errors": []}

    # Reject invalid job params before any accompanying node transition.
    if params is not None:
        from mdclaw.node.progress import _job_params_error, update_job_params

        invalid = _job_params_error(params)
        if invalid:
            return invalid

    if (clear_slurm_metadata or abandon) and not node_id:
        return {
            "success": False,
            "code": "update_state_status_requires_node_id",
            "errors": ["clear_slurm_metadata and abandon require node_id."],
            "warnings": [],
        }

    if abandon:
        if status is not None or clear_slurm_metadata:
            return {
                "success": False,
                "code": "invalid_parameter_value",
                "errors": ["abandon cannot be combined with status or clear_slurm_metadata."],
                "warnings": [],
            }
        abandon_result = _abandon_node(job_dir, node_id, reason)
        if not abandon_result.get("success"):
            return abandon_result
        result["abandon_result"] = abandon_result

    if clear_slurm_metadata:
        from mdclaw.slurm.node_sync import clear_slurm_submission_on_node

        clear_result = clear_slurm_submission_on_node(job_dir, node_id)
        if not clear_result.get("success"):
            return clear_result
        result["clear_result"] = clear_result
        result["warnings"].extend(clear_result.get("warnings") or [])

    if status is not None:
        if not node_id:
            return {
                "success": False,
                "code": "update_state_status_requires_node_id",
                "errors": ["status requires node_id."],
                "warnings": [],
            }
        status_result = update_node_status(job_dir, node_id, status)
        result["status_result"] = status_result
        if not status_result.get("success"):
            return status_result

    if params is not None:
        params_result = update_job_params(job_dir, params)
        result["params_result"] = params_result
        if not params_result.get("success", True):
            return params_result

    return result


def _abandon_node(job_dir: str, node_id: str, reason: Optional[str]) -> dict:
    """Seal a never-run node as ``failed`` / ``node_abandoned``.

    Only ``pending`` nodes without children and without a SLURM submission
    qualify: a queued or running node has a job to cancel first, and a node
    with children is part of a chain that still resolves through it.
    """
    from mdclaw.node.failure import record_node_failure

    current = read_node(job_dir, node_id)
    if _node_is_terminal(current):
        return _terminal_node_sealed_response(
            node_id, current.get("status"), node=current, job_dir=job_dir)
    blockers = []
    if current.get("status") != "pending":
        blockers.append(f"status is {current.get('status')!r}, not 'pending'")
    if (current.get("metadata") or {}).get("slurm_job_id"):
        blockers.append("it carries a slurm_job_id (cancel the job, then --clear-slurm-metadata)")
    nodes_index = (_load_progress_v3(Path(job_dir) / "progress.json") or {}).get("nodes") or {}
    children = sorted(nid for nid, info in nodes_index.items()
                      if node_id in (info.get("parents") or [])
                      and info.get("status") != "failed")
    if children:
        blockers.append(f"it has live children ({', '.join(children)}); abandon them first")
    if blockers:
        message = f"Node '{node_id}' cannot be abandoned: " + "; ".join(blockers) + "."
        return {
            "success": False, "error_type": "ValidationError", "code": "node_abandon_refused",
            "message": message, "errors": [message], "warnings": [], "recoverable": True,
        }
    message = "Abandoned before running" + (f": {reason}" if reason else ".")
    recorded = record_node_failure(
        job_dir, node_id,
        {"success": False, "error_type": "NodeAbandoned", "code": "node_abandoned",
         "message": message, "errors": [message], "warnings": []},
        tool="update_workflow_state",
    )
    if not recorded.get("success") or recorded.get("node_status") != "failed":
        reason = recorded.get("node_recording_error") or "could not confirm the failed status"
        return {"success": False, "code": "node_abandon_refused", "node_id": node_id,
                "errors": [f"Could not abandon {node_id}: {reason}"],
                "next_action": "Inspect the node and its failure record before retrying abandonment."}
    return {"success": True, "node_id": node_id, "status": "failed", "code": "node_abandoned"}


def _release_owner(job_dir: str, node_id: str, *, only_ours: bool = False,
                   stale_owner: Optional[dict] = None) -> None:
    """Stop the heartbeat. A mutable node may already have a new owner."""
    from mdclaw.node.owner import clear_owner, owner_is_this_process, owner_path, read_owner

    beat = _HEARTBEATS.pop((str(Path(job_dir).resolve()), node_id), None)
    if beat is not None:
        beat.stop()
    with file_lock(Path(job_dir) / "nodes" / node_id / "node.lock"):
        record = read_owner(job_dir, node_id) if only_ours else None
        if only_ours and not owner_is_this_process(record):
            return
        if only_ours and read_node(job_dir, node_id).get("status") == "running":
            # Failed to seal before relinquishing this claim. Keep evidence
            # that a future driver can verify, even in the same process.
            released = stale_owner or {**record, "released_at": datetime.now(timezone.utc).isoformat()}
            _atomic_write_json(owner_path(job_dir, node_id), released)
            return
        clear_owner(job_dir, node_id)


def cleared_slurm_job_ids(metadata: dict) -> set[str]:
    """All retired execution IDs, including the single marker in older jobs."""
    ids = set(metadata.get("cleared_slurm_job_ids") or ())
    if previous := metadata.get("last_cleared_slurm_job_id"):
        ids.add(str(previous))
    return ids


def slurm_submission_matches(metadata: dict, job_id: str) -> bool:
    """A child stamped as parent_task can also be monitored by its array parent."""
    if metadata.get("slurm_submission_intent_id"):
        return False
    recorded = metadata.get("slurm_job_id")
    # Keep legacy tracker-only jobs working, but a deliberate clear
    # disconnects all previous tracker entries until the next stamp.
    if not recorded and (cleared_slurm_job_ids(metadata) or metadata.get("cleared_slurm_intent_id")):
        return False
    if not recorded or not job_id:
        return True
    ids = {str(recorded), str(metadata.get("slurm_parent_job_id") or recorded)}
    return str(job_id) in ids or any(job.split("_", 1)[0] == str(job_id) for job in ids)


def allocation_end_path(job_dir: str, metadata: dict) -> Optional[Path]:
    """One local end record per MPS attempt, shared by all its slots.

    The worker may see only its job directory. The leader's receipt stays
    immutable after the stage seals, even while the allocation is live.
    """
    job_id = metadata.get("slurm_job_id")
    if not job_id or metadata.get("slurm_mps_slot") is None:
        return None
    receipt = metadata.get("slurm_registration")
    if receipt is not None and not isinstance(receipt, dict):
        raise ValueError("Invalid MPS registration")
    # Pre-registration wrappers had only a per-slot submission timestamp.
    identity = (receipt or {}).get("intent") or ["legacy", metadata.get("slurm_submitted_at")]
    key = hashlib.sha256(json.dumps([identity, job_id]).encode()).hexdigest()
    return Path(job_dir) / f".mdclaw-mps-ended-{key}.json"


def _check_active_allocation(job_dir: str, task: dict, worker: str, leader: Optional[str]) -> None:
    """Under progress.lock, serialize the final grant check with retirement and clear."""
    try:
        if leader:
            # Only the follower is under node.lock. A clear can have changed
            # the leader since its registration was validated.
            current = read_node(job_dir, leader).get("metadata") or {}
            keys = ("slurm_job_id", "slurm_submitted_at", "slurm_submission_intent_id",
                    "slurm_mps_slot", "slurm_registration")
            if any(task.get(key) != current.get(key) for key in keys):
                raise NodeAlreadyRunningError(f"MPS task '{leader}' changed during claim.")
        end = allocation_end_path(job_dir, task)
        if end:
            try:
                end.stat()
            except FileNotFoundError:
                return
            raise NodeAlreadyRunningError(f"MPS job {worker} has ended.")
    except (OSError, ValueError) as exc:
        raise NodeAlreadyRunningError(f"Cannot verify MPS job {worker}: {exc}") from exc


def _check_mps_grant(task: dict, members: tuple[str, ...], worker: Optional[str], slot: Optional[str]) -> None:
    """Verify one slot's ordered grant, whether it runs one tool or a batch."""
    leader = members[0]
    grant = task.get("slurm_job_id")
    # Slotless hand launches may inherit an interactive allocation. A
    # tracked or retired task must still have its own grant.
    managed = grant or (worker and (cleared_slurm_job_ids(task) or task.get("cleared_slurm_intent_id")))
    if task.get("slurm_submission_intent_id") or (managed and grant != worker):
        raise NodeAlreadyRunningError(f"Worker does not own MPS task '{leader}'.")
    registration = task.get("slurm_registration")
    if slot is not None and (not slot.isdecimal() or not worker or grant != worker
                             or str(task.get("slurm_mps_slot")) != slot or registration is None):
        raise NodeAlreadyRunningError(f"Slot {slot} does not own MPS task '{leader}'.")
    if registration is not None and (
            not isinstance(registration, dict) or registration.get("members") != list(members)):
        raise NodeAlreadyRunningError(f"Batch does not match the registration of '{leader}'.")


def _claim_node(job_dir: str, node_id: str, *, observe_terminal: bool = False,
                ended_slurm_job_id: Optional[str] = None, stale_owner: Optional[dict] = None,
                mps_batch: Optional[tuple[str, ...]] = None, rounds_owner: Optional[tuple[str, str, str]] = None) -> bool:
    """Claim execution under node.lock. Return whether this call acquired the owner."""
    from mdclaw.node.owner import (
        OwnerHeartbeat, owner_is_this_process, owner_record_liveness, read_owner, slurm_execution_id, write_owner,
    )

    node_dir = Path(job_dir) / "nodes" / node_id
    worker = None if ended_slurm_job_id is not None or stale_owner is not None else slurm_execution_id()
    waiting = False
    if worker:
        metadata = read_node(job_dir, node_id).get("metadata") or {}
        if metadata.get("slurm_submission_intent_id"):
            from mdclaw.slurm.node_sync import wait_for_worker_stamp

            waiting = True
            wait_for_worker_stamp(job_dir, node_id, metadata, worker)
    with file_lock(node_dir / "node.lock"):
        data = read_node(job_dir, node_id)
        if _node_is_terminal(data):
            # A failure observer can add evidence beside a sealed node.
            # It must neither claim execution nor change the node itself.
            if observe_terminal:
                return False
            raise _sealed_node_error(data)
        try:
            record = read_owner(job_dir, node_id, strict=True)
        except (OSError, ValueError) as exc:
            raise NodeAlreadyRunningError(f"Cannot verify the owner of '{node_id}': {exc}") from exc
        ours = owner_is_this_process(record)
        if rounds_owner and (data.get("status") != "pending" or ours):
            raise NodeAlreadyRunningError(f"Node '{node_id}' is no longer free to start.")
        # The scheduler knows a job ended before its last heartbeat expires.
        # Recheck both identities under the claim lock: a resubmission between
        # the scheduler observation and this write must not be failed.
        metadata = data.get("metadata") or {}
        submitted = metadata.get("slurm_job_id")
        if (data.get("status") == "running" and record is None
                and ended_slurm_job_id is None and not (worker and submitted == worker)):
            # Only an exact Slurm stamp can explain RUNNING before the first
            # heartbeat. A missing record is no evidence that an owner died.
            raise NodeAlreadyRunningError(f"Node '{node_id}' is running without a verifiable owner.")
        # Slurm tracks a packed task by its first segment. Followers are
        # reserved through registration but intentionally stay pending, so
        # a worker that dies leaves them eligible for a fresh submission.
        # Require the exact task grant even if the first segment has sealed.
        # --cleanenv also forwards an empty value for non-MPS allocations.
        slot = os.environ.get("MDCLAW_MPS_SLOT") or None
        # A tagged direct invocation is the one-member case. Nested stage
        # calls under a batch claim already hold the full grant, including
        # for followers that have no individual Slurm stamp.
        observing = ended_slurm_job_id is not None or stale_owner is not None
        if slot is not None and not mps_batch and not observing and not ours:
            mps_batch = (node_id,)
        mps_task = mps_batch[0] if mps_batch else None
        follower = mps_task and mps_task != node_id
        if mps_task:
            task = (read_node(job_dir, mps_task).get("metadata") or {}) if follower else metadata
            grant = task.get("slurm_job_id")
            _check_mps_grant(task, mps_batch, worker, slot)
            # The scheduler can mark a leader running before its process
            # starts. Only its exact worker can claim that transition.
            if data.get("status") == "running" and (follower or not worker or submitted != worker):
                raise NodeAlreadyRunningError(f"Node '{node_id}' is already running.")
        if stale_owner is not None:
            # A rounds driver observed a lost worker, not necessarily an
            # ended job. Never take over a newer worker of the same job.
            if (data.get("status") != "running" or record != stale_owner
                    or (submitted and str(submitted) != stale_owner.get("slurm_job_id"))
                    or owner_record_liveness(record).get("alive") is not False):
                raise NodeAlreadyRunningError(f"Node '{node_id}' no longer has the lost owner.")
            ended_slurm_job_id = submitted
        if ended_slurm_job_id is not None:
            # An old tracker without an ID cannot observe a newer named submission.
            if ((not ended_slurm_job_id and submitted)
                    or not slurm_submission_matches(metadata, ended_slurm_job_id)):
                raise NodeAlreadyRunningError(f"Node '{node_id}' belongs to another Slurm submission.")
        elif metadata.get("slurm_submission_intent_id") or (waiting and not submitted and not follower):
            raise NodeAlreadyRunningError(f"Node '{node_id}' has a Slurm submission in progress.")
        elif worker and not submitted and worker in cleared_slurm_job_ids(metadata):
            raise NodeAlreadyRunningError(f"Slurm job {worker} no longer owns node '{node_id}'.")
        elif worker and not submitted and metadata.get("cleared_slurm_intent_id") and not (
            (follower and grant == worker)
            or (ours and record.get("executor") == "mps" and record.get("slurm_job_id") == worker)
        ):
            raise NodeAlreadyRunningError(f"Slurm job {worker} has no confirmed grant for '{node_id}'.")
        elif submitted and not (ours and record.get("pid") == os.getpid() and record.get("role") == "slurm_observer"):
            # An array parent can monitor every child. Only the exact task
            # can run the tool or record a preflight refusal on this node.
            if str(submitted) != worker:
                raise NodeAlreadyRunningError(f"Node '{node_id}' is reserved for Slurm job {submitted}.")
        owner_ended = bool(ended_slurm_job_id and record and record.get("slurm_job_id")
                           and slurm_submission_matches(record, ended_slurm_job_id))
        if record is not None and not owner_ended and (not ours or ended_slurm_job_id is not None):
            liveness = owner_record_liveness(record)
            if liveness.get("alive") is not False:
                started = record.get("started_at")
                raise NodeAlreadyRunningError(
                    f"Node '{node_id}' is already running: {liveness.get('reason')}"
                    + (f" (started {started})" if started else "")
                    + ". This run stops here; the other run completes the node."
                )
        if not ours or owner_ended:
            # The scheduler can seal the node from a host outside the job.
            # Its nested failure recorder runs under this same claim.
            scheme_id = _scheme_id(metadata)
            starting = scheme_id and not observe_terminal and ended_slurm_job_id is None and stale_owner is None
            # Serialize new claims with close_rounds, in the same node ->
            # progress lock order as publication. Already claimed work and
            # scheduler observations can still finish after a close.
            mps_start = worker and (mps_task or metadata.get("slurm_mps_slot") is not None)
            with file_lock(Path(job_dir) / "progress.lock") if starting or mps_start else nullcontext():
                if mps_start:
                    _check_active_allocation(job_dir, task if follower else metadata, worker, mps_task if follower else None)
                if starting:
                    try:
                        progress = _existing_progress_v3(Path(job_dir) / "progress.json")
                    except ValueError as exc:
                        raise NodeAlreadyRunningError(f"Cannot verify scheme {scheme_id!r}: {exc}") from exc
                    if publication.pending(Path(job_dir)):
                        raise NodeAlreadyRunningError("Incomplete round publication. Run rebuild_progress_index.")
                    if _closed_scheme(progress, scheme_id):
                        raise SchemeClosedError(f"Scheme {scheme_id!r} was closed before claiming {node_id}.")
                if rounds_owner:
                    executor, scheme_id, role = rounds_owner
                    write_owner(job_dir, node_id, executor=executor, scheme_id=scheme_id, role=role)
                elif mps_task:
                    write_owner(job_dir, node_id, executor="mps", scheme_id=scheme_id, role="segment")
                else:
                    role = "slurm_observer" if ended_slurm_job_id is not None else "stage"
                    write_owner(job_dir, node_id, executor="stage_tool", scheme_id=None, role=role)
            ours = False
    if not ours:
        key = (str(Path(job_dir).resolve()), node_id)
        old = _HEARTBEATS.pop(key, None)
        if old is not None:
            old.stop()
        _HEARTBEATS[key] = OwnerHeartbeat(job_dir, node_id).start()
    return not ours


@contextmanager
def _node_reservation(job_dir, node_id, *, observe_terminal=False, ended_slurm_job_id=None, stale_owner=None,
                      mps_batch=None, rounds_owner=None):
    """Reserve a node for a guarded write and release only this invocation's claim."""
    acquired = _claim_node(job_dir, node_id, observe_terminal=observe_terminal,
                           ended_slurm_job_id=ended_slurm_job_id, stale_owner=stale_owner, mps_batch=mps_batch,
                           rounds_owner=rounds_owner)
    try:
        yield
    finally:
        if acquired:
            _release_owner(job_dir, node_id, only_ours=True, stale_owner=stale_owner)


def reserve_during_validation(tool=None, *, observe_terminal: bool = False):
    """Protect validation and failure recording before begin_node.

    A validation refusal must keep the status pending, but a second process
    must not record a failure against the first process's active node.
    """
    if tool is None:
        return partial(reserve_during_validation, observe_terminal=observe_terminal)
    signature = inspect.signature(tool)

    @wraps(tool)
    def reserved(*args, **kwargs):
        bound = signature.bind(*args, **kwargs).arguments
        job_dir, node_id = bound.get("job_dir"), bound.get("node_id")
        if not job_dir or not node_id:
            return tool(*args, **kwargs)
        # A transient miss during a remote rename must never switch a DAG
        # call to unreserved execution. Check before creating the lock path.
        try:
            node = read_node(job_dir, node_id)
        except FileNotFoundError:
            return node_missing_error(job_dir, node_id)
        except (ValueError, OSError) as exc:
            from mdclaw._common import create_validation_error

            return create_validation_error("node_id", f"Cannot read node {node_id!r}: {exc}",
                                           code="node_execution_context_invalid",
                                           hints=["Restore node.json before retrying."])
        with _node_reservation(job_dir, node_id, observe_terminal=observe_terminal):
            if not observe_terminal:
                from mdclaw.node.failure import fixed_condition_refusal

                refusal = fixed_condition_refusal(job_dir, node)
                if refusal:
                    return fail_node_from_result(job_dir, node_id, refusal)
            if observe_terminal:
                return tool(*args, **kwargs)
            # A stage can return a failure directly or raise after begin_node.
            # Seal it under this claim. Once released, a running node without
            # an owner cannot safely be reclaimed by CLI failure recording.
            started = set()
            token = _RESERVED_STARTS.set(started)

            def finish_failure(result, trace=None):
                if (Path(job_dir) / "nodes" / node_id).resolve() not in started:
                    return
                if read_node(job_dir, node_id).get("status") != "running":
                    return
                from mdclaw.node.failure import record_started_failure

                record = record_started_failure(job_dir, node_id, result, tool=tool.__name__, traceback_text=trace)
                if not record.get("success"):
                    reason = record.get("node_recording_error") or "failure not confirmed"
                    result["node_recording_error"] = reason
                    logger.error("Could not record failure of %s: %s", node_id, reason)

            try:
                result = tool(*args, **kwargs)
            except BaseException as exc:
                try:
                    finish_failure({"success": False, "errors": [str(exc) or type(exc).__name__]},
                                   traceback.format_exc())
                except Exception:
                    logger.exception("Could not record failure of %s", node_id)
                raise
            else:
                if isinstance(result, dict) and result.get("success") is False:
                    finish_failure(result)
                return result
            finally:
                _RESERVED_STARTS.reset(token)

    return reserved


def begin_node(job_dir: str, node_id: str) -> None:
    """Mark a mutable node as ``running`` at the start of execution, after
    claiming it: a node that another live process is running is refused.

    010_membrane_6kux r3 of campaign v4: sbatch lost its answer, the agent
    submitted the prod node again, and two Slurm jobs computed prod_001 side
    by side for three minutes; the second to finish died on the sealed node.
    The claim is the owner record of ``mdclaw/node/owner.py`` (host, pid,
    Slurm job, heartbeat), written under ``node.lock`` and kept fresh by a
    daemon thread until the node completes or fails. A record whose owner is
    gone (process dead, Slurm job ended, heartbeat stale) is taken over; this
    process's own record (an in-process rounds driver) is kept as it is.
    """
    _claim_node(job_dir, node_id)
    _apply_status(job_dir, node_id, "running")
    write_event(job_dir, node_id, "tool_started")


def complete_node(
    job_dir: str,
    node_id: str,
    artifacts: dict,
    *,
    metadata: Optional[dict] = None,
    warnings: Optional[list[str]] = None,
) -> None:
    """Mark a node as ``completed`` and record its outputs.

    *artifacts* maps logical names to paths **relative to the node directory**
    (e.g. ``{"solvated_pdb": "artifacts/solvated.pdb"}``).

    Each registered str-typed artifact path must exist on disk; a missing
    file raises ``ValueError`` so artifact registration mistakes surface
    immediately rather than producing a completed node with broken outputs.
    """
    # A topology without its parameter/provenance envelope is runnable by the
    # XML consumers but not auditable or scoreable. Two 2026-08-25 benchmark
    # attempts reached ``completed`` in exactly that state. Enforce the
    # invariant here as well as in both current builders so a future topology
    # path cannot reintroduce it.
    node = read_node(job_dir, node_id)
    if node.get("node_type") == "topo":
        metadata_path = (Path(job_dir) / "nodes" / node_id / "artifacts" /
                         "amber_metadata.json")
        if not metadata_path.is_file():
            raise ValueError(
                "A topo node cannot complete without artifacts/amber_metadata.json")
        try:
            topology_metadata = json.loads(metadata_path.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                "A topo node cannot complete with an unreadable "
                f"artifacts/amber_metadata.json: {exc}") from exc
        required_metadata = {"parameters", "forcefield_provenance"}
        if (not isinstance(topology_metadata, dict)
                or not required_metadata.issubset(topology_metadata)):
            raise ValueError(
                "A topo node cannot complete unless amber_metadata.json "
                "contains parameters and forcefield_provenance")
        artifacts = {**artifacts, "amber_metadata": "artifacts/amber_metadata.json"}

    artifacts = normalize_artifact_paths(job_dir, node_id, artifacts)
    payload: dict = {"artifacts": artifacts}
    merged_metadata = dict(metadata or {})
    operational_metadata = sorted(set(merged_metadata) & set(OPERATIONAL_METADATA_KEYS))
    if operational_metadata:
        raise ValueError(
            "complete_node() metadata must not include operational fields "
            f"{operational_metadata}; completed node.json records are sealed."
        )
    if merged_metadata:
        payload["metadata"] = merged_metadata
    if warnings:
        payload["warnings"] = warnings

    _apply_status(
        job_dir,
        node_id,
        "completed",
        payload=payload,
        clear_metadata_keys=list(OPERATIONAL_METADATA_KEYS),
        artifact_paths_to_verify=artifacts,
    )
    write_event(job_dir, node_id, "tool_completed", success=True)


def _finalize_failed_node(
    job_dir: str,
    node_id: str,
    *,
    errors: Optional[list[str]] = None,
    warnings: Optional[list[str]] = None,
    code: Optional[str] = None,
    failure_artifact: Optional[str] = None,
) -> None:
    """Seal a node as failed after its failure evidence has been written."""
    payload: dict = {}
    if warnings:
        payload["warnings"] = warnings
    # Store errors in metadata (node.json doesn't have a top-level errors key).
    metadata: dict = {}
    if errors:
        metadata["errors"] = errors
    if code:
        metadata["failure_code"] = str(code)
    if metadata:
        payload["metadata"] = metadata
    if failure_artifact:
        payload["artifacts"] = {"failure": failure_artifact}

    # Failure is a guarded state transition, not an attempt to execute
    # the stage. Invalid fixed arguments can be the reason for the failure.
    with _node_reservation(job_dir, node_id):
        _apply_status(
            job_dir,
            node_id,
            "failed",
            payload=payload,
            clear_metadata_keys=list(OPERATIONAL_METADATA_KEYS),
        )
        write_event(job_dir, node_id, "tool_failed", success=False,
                    details={
                        "errors": errors or [],
                        "code": code,
                        "failure_artifact": failure_artifact,
                    })


def fail_node(
    job_dir: str,
    node_id: str,
    *,
    errors: Optional[list[str]] = None,
    warnings: Optional[list[str]] = None,
    code: Optional[str] = None,
    failure_artifact: Optional[str] = None,
) -> None:
    """Record failure evidence and seal a node as ``failed``."""
    if failure_artifact:
        _finalize_failed_node(
            job_dir,
            node_id,
            errors=errors,
            warnings=warnings,
            code=code,
            failure_artifact=failure_artifact,
        )
        return

    from mdclaw.node.failure import record_node_failure

    record_node_failure(
        job_dir,
        node_id,
        {
            "success": False,
            "code": code,
            "errors": errors or ["tool failed"],
            "warnings": warnings or [],
        },
    )


def fail_node_from_result(
    job_dir: str | None,
    node_id: str | None,
    result: dict,
    *,
    default_error: str = "tool failed",
) -> dict:
    """Mark ``node_id`` failed from a structured tool result and return it."""
    if job_dir and node_id:
        if not result.get("errors"):
            result = {
                **result,
                "errors": [
                    result.get("message") or result.get("error") or default_error
                ],
            }
        from mdclaw.node.failure import record_node_failure
        record = record_node_failure(job_dir, node_id, result, keep_pending=True)
        if record.get("node_status") == "pending":
            result["node_status"] = "pending"
            if result.get("retry_same_node") is False:
                return result
            hints = list(result.get("hints") or [])
            hints.insert(0, (
                "Nothing ran: this node is still pending. Fix the arguments and run the "
                "same node again; no new node is needed."
            ))
            result["hints"] = hints
    return result


def fail_tool(
    result: dict,
    code: str,
    message: str,
    *,
    job_dir: str | None = None,
    node_id: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Stamp a structured failure (``code`` / ``message`` / ``errors``) on a
    tool result and, in node mode, record it on the node.

    A node that has not started stays ``pending`` (fix the arguments and run
    it again); a running node becomes ``failed``. Returns ``result`` so call
    sites can ``return fail_tool(...)``.
    """
    result.update({"success": False, "code": code, "message": message, "error_type": "ValidationError"})
    result.setdefault("errors", []).append(message)
    if extra:
        result.update(extra)
    return fail_node_from_result(job_dir, node_id, result, default_error=message)


# ── Progress-level cached summaries ────────────────────────────────────────


def read_node(job_dir: str, node_id: str) -> dict:
    """Read and return a node's ``node.json`` (FileNotFoundError when the
    node does not exist; a transient miss during another host's rename is
    retried first)."""
    from mdclaw.node.io import _load_json_settled

    node_json = Path(job_dir) / "nodes" / node_id / "node.json"
    data = _load_json_settled(node_json)
    if data is None:
        raise FileNotFoundError(f"No such node: {node_json}")
    return data


def validate_node_execution_context(
    job_dir: str,
    node_id: str,
    expected_node_type: str,
    *,
    actual_conditions: Optional[dict] = None,
    validate_conditions: bool = True,
) -> dict:
    """Validate that a workflow node is ready to run.

    This is a runtime guard rather than a hard create-time restriction:
    users may sketch or repair DAGs, but tools refuse to execute against
    incomplete parents, wrong node types, or declared ``conditions`` that
    disagree with the actual parameters for this run.
    """
    errors: list[str] = []
    blocking_codes: list[str] = []

    def add_error(code: str, message: str) -> None:
        errors.append(message)
        if code not in blocking_codes:
            blocking_codes.append(code)

    jd = Path(job_dir)
    node_json = jd / "nodes" / node_id / "node.json"
    if not node_json.exists():
        return node_missing_error(
            job_dir, node_id, expected_type=expected_node_type,
            extra={"blocking_codes": ["node_missing"]},
        )

    node = read_node(job_dir, node_id)
    node_type = node.get("node_type")
    blockers: list[tuple[str, str, Optional[str], Optional[str]]] = []
    if _node_is_terminal(node):
        status = _normalize_node_status(node.get("status"))
        add_error(
            "node_terminal",
            f"Node '{node_id}' is terminal (status={status!r}); create a new node instead",
        )
    if node_type != expected_node_type:
        add_error(
            "node_type_mismatch",
            f"Node '{node_id}' has type '{node_type}', expected '{expected_node_type}'"
        )

    progress = _load_progress_v3(jd / "progress.json")
    index = (progress or {}).get("nodes", {})
    if node_id not in index:
        add_error("node_missing_from_progress", f"Node '{node_id}' is missing from progress.json")

    allowed_parent_types = _ALLOWED_PARENT_TYPES.get(expected_node_type, frozenset())
    if expected_node_type != "source" and not node.get("parent_node_ids"):
        add_error(
            "parent_required",
            f"Node '{node_id}' of type '{expected_node_type}' requires a parent; "
            "create a new node with --parent-node-ids",
        )
    for parent_id in node.get("parent_node_ids", []):
        parent_entry = index.get(parent_id)
        parent_type = parent_entry.get("type") if parent_entry else None
        if parent_type not in allowed_parent_types:
            add_error(
                "parent_type_invalid",
                f"Node '{node_id}' cannot run with parent '{parent_id}' "
                f"of type '{parent_type}'; expected one of {sorted(allowed_parent_types)}"
            )
        if parent_entry is None:
            add_error("parent_missing_from_progress", f"Parent node '{parent_id}' is missing from progress.json")
            continue
        if parent_entry.get("status") != "completed":
            blockers.append(("parent", parent_id, parent_entry.get("status"), parent_type))
            add_error(
                "parent_not_completed",
                f"Parent node '{parent_id}' must be completed before running "
                f"'{node_id}' (status={parent_entry.get('status')!r})"
            )

    for dep_id in node.get("dependency_node_ids", []):
        dep_entry = index.get(dep_id)
        if dep_entry is None:
            add_error("dependency_missing_from_progress", f"Dependency node '{dep_id}' is missing from progress.json")
            continue
        if dep_entry.get("status") != "completed":
            blockers.append(("dependency", dep_id, dep_entry.get("status"), dep_entry.get("type")))
            add_error(
                "dependency_not_completed",
                f"Dependency node '{dep_id}' must be completed before running "
                f"'{node_id}' (status={dep_entry.get('status')!r})"
            )

    if expected_node_type == "source":
        if node.get("parent_node_ids") or node.get("dependency_node_ids"):
            add_error(
                "source_has_parent_or_dependency",
                "source nodes are DAG roots and cannot have parents/dependencies",
            )

    condition_aliases: dict = {}
    if validate_conditions:
        checked = validate_declared_conditions(node.get("conditions"), actual_conditions)
        errors.extend(checked["errors"])
        blocking_codes.extend(c for c in checked["blocking_codes"] if c not in blocking_codes)
        condition_aliases = checked.get("condition_aliases") or {}
    if not errors:
        return {"success": True, "code": "ok", "blocking_codes": [], "errors": [],
                "condition_aliases": condition_aliases,
                "warnings": [f"declared condition {k!r} was read as {v!r}"
                             for k, v in condition_aliases.items()]}
    next_action, hints = _context_fix(
        str(jd), node_id, node, expected_node_type, blocking_codes, blockers, index,
    )
    return {
        "success": False,
        "code": "node_execution_context_invalid",
        "message": errors[0],
        "blocking_codes": blocking_codes,
        "errors": errors,
        "warnings": [],
        "hints": hints,
        "next_action": next_action,
        "blocking_nodes": [
            {"role": role, "node_id": nid, "status": status, "type": ntype}
            for role, nid, status, ntype in blockers
        ],
        "dag": dag_snapshot(index),
    }


def _context_fix(job_dir, node_id, node, expected_node_type, blocking_codes, blockers, index):
    """One concrete next step for a failed execution-context check.

    The check used to return only the list of violated invariants; agents then
    re-ran the same blocked node (18 ``node_execution_context_invalid`` errors
    on 2026-09-10, most of them a pending parent). Say what to run instead.
    """
    node_type = node.get("node_type") or expected_node_type
    parents = list(node.get("parent_node_ids") or [])
    branch = f"mdclaw create_node --job-dir {job_dir} --node-type {node_type}"
    if parents:
        branch += f" --parent-node-ids {' '.join(parents)}"
    hints: list[str] = []
    if "node_terminal" in blocking_codes:
        hints.append("Nodes run once; a completed or failed node is sealed.")
        if _normalize_node_status(node.get("status")) == "failed":
            trace = f"mdclaw trace_failure --job-dir {job_dir} --node-id {node_id}"
            hints.append(f"Why it failed: {trace}")
            return f"{trace}, then branch: {branch}", hints
        forward = CANONICAL_FORWARD_NODE_TYPE.get(node_type)
        if forward:
            return (f"This stage is done; continue: mdclaw create_node --job-dir {job_dir} "
                    f"--node-type {forward} --parent-node-ids {node_id}"), hints
        return f"Branch a variant: {branch}", hints
    if "node_type_mismatch" in blocking_codes:
        same = nodes_of_type(index, expected_node_type)
        open_same = [nid for nid in same if index[nid].get("status") in ("pending", "queued", "running")]
        hints.append(
            f"This tool runs on {expected_node_type} nodes; "
            + (f"existing: {describe_nodes(index, same)}" if same
               else f"this job has no {expected_node_type} node yet")
        )
        if len(open_same) == 1:
            return f"Run it on --node-id {open_same[0]}", hints
        return (f"mdclaw create_node --job-dir {job_dir} --node-type {expected_node_type} "
                "(parent auto-resolved), then run the tool on the returned node_id"), hints
    if "parent_type_invalid" in blocking_codes:
        # A node keeps its parents: this one is retired and a new one made
        # under the stage the table allows (create_node names the leaf).
        hints.append(f"Retire the wrongly parented node once nothing runs on it: "
                     f"mdclaw update_workflow_state --job-dir {job_dir} --node-id {node_id} "
                     "--abandon --reason 'wrong parent type'")
        resolved = _auto_resolve_parent(node_type, index)
        target = f"--parent-node-ids {resolved}" if resolved else "(parent auto-resolved)"
        return (f"mdclaw create_node --job-dir {job_dir} --node-type {node_type} {target}, "
                "then run the tool on the returned node_id"), hints
    if blockers:
        role, bid, status, btype = blockers[0]
        if status in ("pending", "queued", None):
            hints.append("Parents must be completed first; the CLI does not run them for you. "
                         "To chain stages in one Slurm submission use --dependency afterok.")
            return (f"Run {role} '{bid}' ({btype}, {status or 'pending'}) first "
                    f"(its exact command: mdclaw explain_node --job-dir {job_dir} --node-id {bid}), "
                    f"then rerun this node"), hints
        if status == "running":
            return (f"Wait for {role} '{bid}' ({btype}, running): "
                    f"mdclaw wait_node --job-dir {job_dir} --node-id {bid}; then rerun this node"), hints
        if status == "failed":
            hints.append(f"Re-running '{node_id}' will keep failing while '{bid}' is failed.")
            return (f"mdclaw trace_failure --job-dir {job_dir} --node-id {bid}, then create a NEW "
                    f"{btype} node from its parents, run it, and create a NEW {node_type} node from that"), hints
    if "parent_required" in blocking_codes:
        return (f"Create a new {node_type} node with --parent-node-ids <completed parent>: "
                f"mdclaw create_node --job-dir {job_dir} --node-type {node_type}"), hints
    if any(code.startswith("condition_") for code in blocking_codes):
        hints.append("Declared --conditions are a contract the tool cross-checks; declare "
                     "only values you pass, or pass the declared values.")
        if node.get("status") == "pending" and blocking_codes == ["condition_mismatch"]:
            from mdclaw.node.condition_hints import fixed_solvent_flags

            flags = fixed_solvent_flags(node_type, node.get("conditions"))
            if flags:
                return (f"Retry pending node {node_id} with {shlex.join(flags)} "
                        "and the other declared conditions."), hints
        return f"Branch a node whose --conditions match the arguments: {branch}", hints
    return f"mdclaw explain_node --job-dir {job_dir} --node-id {node_id}", hints


def validate_declared_conditions(declared_conditions, actual_conditions):
    """Read-only condition comparison shared by runtime and submission checks."""
    errors, blocking_codes = [], []

    def add_error(code, message):
        errors.append(message)
        if code not in blocking_codes:
            blocking_codes.append(code)

    actual_conditions = actual_conditions or {}
    condition_items = (declared_conditions or {}).items()
    # Only keys with a concrete value can actually be cross-checked; a key
    # reported as None is rejected below, so listing it as available would send
    # the caller straight back into the same failure.
    verifiable = sorted(k for k, v in actual_conditions.items() if v is not None)
    branch_advice = (
        (f" This invocation cross-checked: {', '.join(verifiable)}."
         if verifiable else "")
        + " Branch a new node declaring only keys with a concrete value here,"
          " and record other intent in --label or the study plan."
    )
    aliases: dict[str, str] = {}
    for key, expected in condition_items:
        if key not in actual_conditions:
            # A natural spelling of a reported key is read as that key and
            # recorded (``chains`` for ``select_chains``,
            # ``salt_concentration_molar`` for ``saltcon``: 018, 019 and 057
            # in campaign v2 each lost a node and rebuilt it with the same
            # arguments). Anything else stays the strict contract: a declared
            # condition the tool does not cross-check is refused.
            meant = resolve_condition_key(verifiable, key)
            if meant is not None:
                aliases[key] = meant
                key = meant
            else:
                add_error(
                    "condition_missing",
                    f"Tool did not include declared condition "
                    f"{describe_condition_key(verifiable, key)} in "
                    f"actual_conditions; node declared {key}={expected!r} but "
                    f"the runtime call provided no value to cross-check."
                    + branch_advice
                )
                continue
        actual = actual_conditions[key]
        if actual is None:
            # A declared condition is only useful if the runtime call can
            # verify it. ``None`` means the tool did not have a concrete
            # value to check against the declared contract.
            add_error(
                "condition_unverifiable",
                f"actual_conditions[{key!r}] is None; node declared "
                f"{key}={expected!r} but the condition cannot be cross-checked."
                + branch_advice
            )
            continue
        # Equivalent forms ("A,B" / "A B" for a list, chain-less ranges, force
        # field spellings) compare equal; join-group boundaries are kept.
        comparable_expected, comparable_actual = comparable_condition_values(key, expected, actual)
        if not _values_match(comparable_expected, comparable_actual):
            add_error(
                "condition_mismatch",
                f"Node condition mismatch for '{key}': declared {expected!r}, "
                f"actual {actual!r}. Declare the value the tool will actually "
                f"use, or pass the declared value to the tool."
            )

    return {
        "success": not errors,
        "code": "node_execution_context_invalid" if errors else "ok",
        "blocking_codes": blocking_codes,
        "errors": errors,
        "condition_aliases": aliases,
    }
