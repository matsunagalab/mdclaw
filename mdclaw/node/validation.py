"""Node status normalization and analyze-conditions validation."""

import logging
import shlex
from typing import Any, Optional


logger = logging.getLogger(__name__)

from mdclaw.node.constants import ANALYSIS_DATA_SCOPES, COMPARISON_MAPPING_TYPES, NODE_STATUSES, NODE_STATUS_ALIASES, TERMINAL_NODE_STATUSES  # noqa: E402


def fixed_condition_error(node_type: str, conditions: Optional[dict]) -> Optional[dict]:
    """Validate immutable choices at creation and on re-entry to older jobs."""
    if not conditions or not isinstance(conditions, dict):
        return None
    from mdclaw._common import create_choice_error
    from mdclaw.node.condition_hints import normalize_solvent_condition, solvent_choices

    for name, choices in solvent_choices(node_type).items():
        if name not in conditions:
            continue
        value = conditions[name]
        if normalize_solvent_condition(name, value) not in choices:
            error = create_choice_error(f"conditions.{name}", value, choices)
            error["next_action"] = f"Omit {name} from --conditions or choose one of {', '.join(choices)}."
            return error
    return None


def _validate_analysis_subjects(value: Any, *, required: bool) -> tuple[bool, set[str], str]:
    if value is None:
        if required:
            return False, set(), (
                "analysis_subjects is required when "
                "analysis_data_scope='comparison'"
            )
        return True, set(), ""
    if not isinstance(value, list) or not value:
        return False, set(), "analysis_subjects must be a non-empty list"

    labels: set[str] = set()
    for idx, subject in enumerate(value):
        if not isinstance(subject, dict):
            return False, set(), f"analysis_subjects[{idx}] must be an object"
        label = subject.get("label")
        if not isinstance(label, str) or not label.strip():
            return False, set(), (
                f"analysis_subjects[{idx}].label must be a non-empty string"
            )
        if label in labels:
            return False, set(), f"duplicate analysis_subjects label: {label!r}"
        labels.add(label)
    return True, labels, ""


def _subject_label_from_mapping_ref(value: Any) -> Optional[str]:
    if not isinstance(value, str) or ":" not in value:
        return None
    label, suffix = value.split(":", 1)
    if not label or not suffix:
        return None
    return label


def _validate_comparison_mapping(value: Any, subject_labels: set[str]) -> Optional[str]:
    if not isinstance(value, dict):
        return "comparison_mapping is required when analysis_data_scope='comparison'"

    mapping_type = value.get("type")
    if mapping_type not in COMPARISON_MAPPING_TYPES:
        return (
            "comparison_mapping.type must be one of "
            f"{sorted(COMPARISON_MAPPING_TYPES)}"
        )

    if mapping_type == "residue_number":
        pairs = value.get("pairs")
        if not isinstance(pairs, list) or not pairs:
            return "comparison_mapping.pairs must be a non-empty list"
        for pair_idx, pair in enumerate(pairs):
            if not isinstance(pair, list) or len(pair) != 2:
                return (
                    f"comparison_mapping.pairs[{pair_idx}] must be a "
                    "two-item list"
                )
            pair_labels: set[str] = set()
            for ref in pair:
                label = _subject_label_from_mapping_ref(ref)
                if label is None:
                    return (
                        "comparison_mapping residue references must use "
                        "'<subject_label>:<residue_id>'"
                    )
                if label not in subject_labels:
                    return (
                        "comparison_mapping references unknown "
                        f"analysis_subjects label {label!r}"
                    )
                pair_labels.add(label)
            if pair_labels != subject_labels:
                return (
                    "comparison_mapping.pairs must reference both binary "
                    "analysis_subjects exactly once"
                )
        return None

    selections = value.get("selections")
    if not isinstance(selections, dict) or not selections:
        return (
            "comparison_mapping.selections must be a non-empty object "
            "for type='atom_selection'"
        )
    selection_labels = set(selections.keys())
    if selection_labels != subject_labels:
        return (
            "comparison_mapping.selections must include exactly the two "
            "binary analysis_subjects"
        )
    for label, selection in selections.items():
        if not isinstance(selection, str) or not selection.strip():
            return (
                "comparison_mapping.selections values must be non-empty "
                "atom-selection strings"
            )
    return None


def _validate_analyze_conditions(conditions: Optional[dict]) -> Optional[str]:
    if not isinstance(conditions, dict):
        return "analyze nodes require conditions with analysis_data_scope"

    scope = conditions.get("analysis_data_scope")
    if scope not in ANALYSIS_DATA_SCOPES:
        return (
            "analysis_data_scope must be one of "
            f"{sorted(ANALYSIS_DATA_SCOPES)}"
        )

    subjects_ok, subject_labels, subject_error = _validate_analysis_subjects(
        conditions.get("analysis_subjects"),
        required=False,
    )
    if not subjects_ok:
        return subject_error

    mapping = conditions.get("comparison_mapping")
    if scope != "comparison":
        if mapping is not None:
            return (
                "comparison_mapping is only valid when "
                "analysis_data_scope='comparison'"
            )
        return None

    # A comparison consumes exactly two analyze parents. Subjects and the
    # atom/residue mapping are optional at creation: a tool that needs them
    # (trajectory comparisons) asks for them itself, while a tool that can
    # tell its two inputs apart from the DAG (estimate_ddg reads the legs'
    # prep leg_role) needs neither.
    if subject_labels and len(subject_labels) != 2:
        return (
            "comparison analyses are binary/pairwise and require exactly "
            "two analysis_subjects"
        )
    if mapping is None:
        return None
    if not subject_labels:
        return (
            "comparison_mapping references analysis_subjects labels; declare "
            "the two analysis_subjects together with the mapping"
        )
    return _validate_comparison_mapping(mapping, subject_labels)


def _normalize_node_status(status: str) -> Optional[str]:
    """Return a canonical node status, accepting a small compatibility alias set."""
    if not isinstance(status, str):
        return None
    normalized = status.strip().lower()
    normalized = NODE_STATUS_ALIASES.get(normalized, normalized)
    return normalized if normalized in NODE_STATUSES else None

def _node_is_terminal(data: dict) -> bool:
    return _normalize_node_status(data.get("status")) in TERMINAL_NODE_STATUSES


def _terminal_node_sealed_response(node_id: str, status: Optional[str] = None,
                                   node: Optional[dict] = None,
                                   job_dir: Optional[str] = None) -> dict:
    from mdclaw.node.failure import _create_node_command, refusal_recovery

    status = _normalize_node_status(status) if status is not None else None
    label = f"{status.capitalize()} node" if status else "Terminal node"
    message = (
        f"{label} '{node_id}' is sealed: nodes run once and their records are "
        "immutable after completion or failure."
    )
    node_type = (node or {}).get("node_type") or (node or {}).get("type")
    parents = list((node or {}).get("parent_node_ids") or [])
    jd = str(job_dir or "<job_dir>")
    # A sealed worker may have refused its inputs. The remedy can start
    # upstream, or have no runnable branch if the original source is missing.
    recovery = refusal_recovery(jd, node) if status == "failed" and node and job_dir else {}
    trace = (shlex.join(["mdclaw", "trace_failure", "--job-dir", jd, "--node-id", node_id])
             if status == "failed" else None)
    if recovery.get("retry_same_node") is False:
        action = recovery.get("next_action") or "The refusal requires a new branch."
        hints = [action]
    else:
        branch = _create_node_command(jd, node_type or "<type>", parents)
        hints = ["Changed scientific state goes on a new node. Operational observations go to events.",
                 f"Branch: {branch}"]
        action = f"{trace}, then branch: {branch}" if trace else f"Branch a new node: {branch}"
    if trace:
        hints.append(f"Why it failed: {trace}")
    return {
        "success": False,
        "code": "node_terminal",
        "node_id": node_id,
        "status": status,
        "error": message,
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "next_action": action,
        "recoverable": True,
    }
