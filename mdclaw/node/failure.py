"""Failure evidence helpers for schema-v3 DAG nodes.

The node core stores durable facts. This module keeps failure diagnostics as
node artifacts and computes recovery advice read-only from the current DAG.
"""

import json
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mdclaw._event import read_events, write_event
from mdclaw.node.io import _atomic_write_json
from mdclaw.node.lifecycle import _finalize_failed_node, read_node, reserve_during_validation
from mdclaw.node.progress import _load_progress_v3


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _failure_errors(result: dict[str, Any], default: str = "tool failed") -> list[str]:
    errors = _as_string_list(result.get("errors"))
    if errors:
        return errors
    for key in ("message", "error"):
        value = result.get(key)
        if value:
            return [str(value)]
    return [default]


def _write_text_if_present(path: Path, text: Optional[str]) -> bool:
    if text is None:
        return False
    path.write_text(str(text))
    return True


def _relative_to_node(node_dir: Path, path: Path) -> str:
    return str(path.relative_to(node_dir))


def _failure_bundle_dir(node_dir: Path, *, observation: bool) -> Path:
    root = node_dir / "artifacts" / "failure"
    if not observation:
        return root / "latest"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return root / "observations" / stamp


@reserve_during_validation(observe_terminal=True)
def record_node_failure(
    job_dir: str,
    node_id: str,
    result: dict[str, Any],
    *,
    tool: Optional[str] = None,
    argv: Optional[list[str]] = None,
    stdout_tail: Optional[str] = None,
    stderr_tail: Optional[str] = None,
    traceback_text: Optional[str] = None,
    exit_code: Optional[int | str] = None,
    same_invocation: bool = False,
    keep_pending: bool = False,
) -> dict[str, Any]:
    """Persist the structured failure evidence for ``node_id``.

    With ``keep_pending`` a node that is still ``pending`` is not sealed: the
    caller is a tool that refused before ``begin_node`` and nothing ran.
    Reserve mutable nodes before writing even the first evidence file.
    The claim covers the status update as well, so a stage cannot begin
    between a check for another live owner and sealing the node.

    The durable node state stays small: ``metadata.errors``,
    ``metadata.failure_code`` and ``artifacts.failure``. Full CLI/tool evidence
    lives under ``artifacts/failure/latest`` and can be inspected by
    :func:`trace_failure`.

    A node is normally sealed by the tool itself, so a second record for a
    terminal node is treated as a later third-party observation and filed under
    ``artifacts/failure/observations``. Pass ``same_invocation=True`` when the
    caller is the very run that just failed the node (the CLI wrapper knows the
    tool name, argv and exit code that the tool could not record itself). That
    evidence replaces ``latest`` instead of being demoted, so
    :func:`trace_failure` reports the real failure code rather than the
    stripped-down record the tool wrote on its way out. The sealed ``node.json``
    is still never rewritten.
    """
    if not isinstance(result, dict):
        result = {
            "success": False,
            "message": str(result),
            "errors": [str(result)],
            "warnings": [],
        }

    jd = Path(job_dir).resolve()
    node_dir = jd / "nodes" / node_id
    node = read_node(str(jd), node_id)
    terminal_status = node.get("status") if node.get("status") in {"completed", "failed"} else None
    enriches_latest = same_invocation and terminal_status == "failed"
    # A tool refuses *before* begin_node for argument-level reasons (declared
    # --conditions the call does not carry, an explicit file that is not the
    # DAG input, a disulfide plan that differs from the prep's). Nothing ran,
    # so the node keeps its pending status and the same node can be run again
    # with corrected arguments; only the evidence bundle and a small
    # ``metadata.last_refusal`` record change. Campaign v2 spent a prep node on
    # every such refusal (``chains``, ``solvent_regime``, ``ligands``,
    # ``ligand_net_charge``, ...), each followed by a fresh node.
    never_begun = keep_pending and node.get("status") == "pending"
    failure_dir = _failure_bundle_dir(
        node_dir,
        observation=terminal_status is not None and not enriches_latest,
    )
    failure_dir.mkdir(parents=True, exist_ok=True)

    tool_result_path = failure_dir / "tool_result.json"
    _atomic_write_json(tool_result_path, result)

    files: dict[str, str] = {
        "tool_result": _relative_to_node(node_dir, tool_result_path),
    }
    if _write_text_if_present(failure_dir / "stdout_tail.txt", stdout_tail):
        files["stdout_tail"] = _relative_to_node(node_dir, failure_dir / "stdout_tail.txt")
    if _write_text_if_present(failure_dir / "stderr_tail.txt", stderr_tail):
        files["stderr_tail"] = _relative_to_node(node_dir, failure_dir / "stderr_tail.txt")
    if _write_text_if_present(failure_dir / "traceback.txt", traceback_text):
        files["traceback"] = _relative_to_node(node_dir, failure_dir / "traceback.txt")

    code = result.get("code")
    if code is not None:
        code = str(code)
    errors = _failure_errors(result)
    warnings = _as_string_list(result.get("warnings"))
    # The remedy has to travel with the failure. Guardrails already compute a
    # `suggested_fix` - the water/forcefield one names ff14SB as the way to
    # keep TIP3P - but only `message` was ever written here, so the agent read
    # "Amber recommends OPC" and nothing about the exit it could actually take.
    # Measured 2026-08-25: ten attempts rebuilt the same solv node until their
    # wall clock ran out.
    remedies = _as_string_list(result.get("hints"))
    for key in ("suggested_fix", "next_action", "recommendation"):
        value = result.get(key)
        if value and str(value) not in remedies:
            remedies.append(str(value))
    for entry in result.get("guardrail_results") or []:
        if not isinstance(entry, dict):
            continue
        value = entry.get("suggested_fix")
        if value and str(value) not in remedies:
            remedies.append(str(value))

    manifest = {
        "schema_version": 1,
        "recorded_at": _now_iso(),
        "job_dir": str(jd),
        "node_id": node_id,
        "tool": tool,
        "argv": argv,
        "exit_code": exit_code,
        "code": code,
        "error_type": result.get("error_type"),
        "message": result.get("message") or result.get("error"),
        "errors": errors,
        "warnings": warnings,
        "next_action": remedies[0] if remedies else None,
        "hints": remedies,
        "files": files,
        "node_status_after": (
            terminal_status if terminal_status is not None
            else ("pending" if never_begun else "failed")
        ),
    }
    manifest_path = failure_dir / "failure_manifest.json"
    manifest_rel = _relative_to_node(node_dir, manifest_path)
    files["failure_manifest"] = manifest_rel
    _atomic_write_json(manifest_path, manifest)

    try:
        if terminal_status is not None:
            write_event(
                str(jd),
                node_id,
                "node_failure_evidence_enriched"
                if enriches_latest
                else "terminal_node_failure_observed",
                success=False,
                details={
                    "observation_artifact": manifest_rel,
                    "code": code,
                    "terminal_status": terminal_status,
                },
            )
        elif never_begun:
            from mdclaw.node.lifecycle import _apply_status

            # A pending refusal can still require a branch when the node's
            # declared inputs are immutable. Keep the remedy available on
            # re-entry without reading the whole failure bundle.
            recovery = {}
            if result.get("retry_same_node") is False:
                # Store the branch recipe. The original CLI command belongs
                # only in the historical evidence, as a job can move.
                recovery = {"retry_same_node": False}
                if result.get("recovery_branch"):
                    recovery["recovery_branch"] = result["recovery_branch"]
                else:
                    recovery["next_action"] = result.get("next_action")
            _apply_status(
                str(jd),
                node_id,
                "pending",
                payload={
                    "metadata": {
                        "last_refusal": {
                            **recovery,
                            "code": code,
                            "errors": errors[:3],
                            "failure_artifact": manifest_rel,
                            "at": manifest["recorded_at"],
                        },
                    },
                    "artifacts": {"failure": manifest_rel},
                },
            )
            write_event(
                str(jd),
                node_id,
                "node_refused_before_start",
                success=False,
                details={"code": code, "failure_artifact": manifest_rel},
            )
        else:
            _finalize_failed_node(
                str(jd),
                node_id,
                errors=errors,
                warnings=warnings or None,
                code=code,
                failure_artifact=manifest_rel,
            )
    except Exception as exc:  # noqa: BLE001
        manifest["node_recording_error"] = str(exc)
        # The status write may have succeeded before a later index or
        # event failure. Report the actual durable state when readable.
        try:
            manifest["node_status_after"] = read_node(str(jd), node_id).get("status")
        except (OSError, ValueError):
            manifest["node_status_after"] = None
        _atomic_write_json(manifest_path, manifest)

    return {
        "success": "node_recording_error" not in manifest,
        **({"node_recording_error": manifest["node_recording_error"]} if "node_recording_error" in manifest else {}),
        "job_dir": str(jd),
        "node_id": node_id,
        "failure_artifact": manifest_rel,
        "failure_dir": str(failure_dir),
        "code": code,
        "node_status": manifest["node_status_after"],
    }


def record_started_failure(job_dir: str, node_id: str, result: dict, **evidence) -> dict:
    """Retry a transient failure write under the caller's execution claim.

    A later index or event write may fail after node.json was sealed. Never
    repeat a terminal transition or replace the original failure evidence.
    """
    for _ in range(2):
        try:
            record = record_node_failure(job_dir, node_id, result, **evidence)
        except OSError as exc:
            record = {"success": False, "node_recording_error": str(exc)}
        if record.get("success") or read_node(job_dir, node_id).get("status") != "running":
            break
    return record


def _load_node_artifact_json(node_dir: Path, rel_path: str) -> dict[str, Any] | None:
    try:
        path = node_dir / rel_path
        if path.is_file():
            return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return None
    return None


def _read_failure_bundle(job_dir: str, node: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, str]]:
    node_dir = Path(job_dir) / "nodes" / str(node.get("node_id"))
    rel_manifest = (node.get("artifacts") or {}).get("failure")
    manifest = None
    tool_result = None
    evidence_files: dict[str, str] = {}
    if isinstance(rel_manifest, str) and rel_manifest:
        manifest = _load_node_artifact_json(node_dir, rel_manifest)
        evidence_files["failure_manifest"] = str(node_dir / rel_manifest)
    if manifest:
        files = manifest.get("files") or {}
        if isinstance(files, dict):
            for key, rel_path in files.items():
                if isinstance(rel_path, str):
                    evidence_files[key] = str(node_dir / rel_path)
            rel_tool_result = files.get("tool_result")
            if isinstance(rel_tool_result, str):
                tool_result = _load_node_artifact_json(node_dir, rel_tool_result)
    return manifest, tool_result, evidence_files


def _create_node_command(job_dir: str, node_type: str, parents: list[str]) -> str:
    cmd = ["mdclaw", "create_node", "--job-dir", job_dir, "--node-type", node_type]
    if parents:
        cmd.extend(["--parent-node-ids", *parents])
    return shlex.join(cmd)


def _branch_recovery(job_dir, node_type, parents, action) -> dict:
    """Render a create command in the current job from portable branch data."""
    command = _create_node_command(str(Path(job_dir).resolve()), node_type, parents)
    return {
        "retry_same_node": False,
        "recovery_branch": {"node_type": node_type, "parents": parents, "action": action},
        "next_command": command,
        "next_action": f"Branch with {command}. {action}",
    }


def preflight_recovery(job_dir, node_id, action: str) -> dict:
    """Match a correctable refusal to record_node_failure(keep_pending=True).

    The stage holds its validation reservation here. Only an unstarted,
    pending node survives the refusal. A submitted worker needs a sibling
    even if the tool has not yet called begin_node.
    """
    from mdclaw.node.io import _read_node_json

    node = _read_node_json(job_dir, node_id) if job_dir and node_id else None
    if not node:
        return {"next_action": action}
    if node["status"] == "pending":
        return {"next_action": f"{action} Retry this pending node."}
    return _branch_recovery(job_dir, node["node_type"], node["parent_node_ids"], action)


def fixed_condition_refusal(job_dir, node) -> Optional[dict]:
    """A malformed immutable value cannot be corrected by rerunning this node."""
    from mdclaw.node.validation import fixed_condition_error

    error = fixed_condition_error(node.get("node_type"), node.get("conditions"))
    if error:
        return {**error, **_branch_recovery(job_dir, node["node_type"], node["parent_node_ids"],
                                            error["next_action"])}
    return None


def refusal_recovery(job_dir, node, *, bundle=None) -> dict:
    """Rebuild a refusal's remedy in the current job, including sealed workers."""
    if node.get("status") == "pending":
        fixed = fixed_condition_refusal(job_dir, node)
        if fixed:
            return fixed
        refusal = (node.get("metadata") or {}).get("last_refusal") or {}
    elif node.get("status") == "failed":
        # A queued worker seals the node even on preflight refusal. Only
        # the final failure bundle describes that invocation. last_refusal
        # can still refer to an earlier attempt while the node was pending.
        manifest, result, _ = bundle or _read_failure_bundle(job_dir, node)
        if ((manifest or {}).get("node_status_after") != "failed"
                or not isinstance(result, dict) or result.get("retry_same_node") is not False):
            return {}
        refusal = result
    else:
        return {}
    if refusal.get("retry_same_node") is not False:
        return refusal
    branch = refusal.get("recovery_branch")
    if branch:
        return _branch_recovery(job_dir, **branch)
    # Older fixed-condition refusals recorded a sibling command twice.
    # Rebuild it from this node and replace it in the human advice too.
    old = refusal.get("next_command")
    if old:
        command = _create_node_command(str(Path(job_dir).resolve()), node["node_type"], node["parent_node_ids"])
        return {**refusal, "next_command": command,
                "next_action": (refusal.get("next_action") or "").replace(old, command)}
    return refusal


def condition_recovery(job_dir, node_id, field: str | tuple[str, ...], action: str,
                       *, corrected: Optional[dict] = None) -> dict:
    """Branch if any option that must change is fixed by the current node."""
    if not job_dir or not node_id:
        return {"next_action": action}
    node = read_node(job_dir, node_id)
    fields = (field,) if isinstance(field, str) else field
    declared = node.get("conditions") or {}
    fixed = [f for f in fields if declared.get(f) is not None]
    if fixed and corrected:
        from mdclaw.node.lifecycle import validate_declared_conditions

        if validate_declared_conditions({f: declared[f] for f in fixed}, corrected)["success"]:
            return {"next_action": action}
    if not fixed:
        return {"next_action": action}
    return _branch_recovery(job_dir, node["node_type"], node["parent_node_ids"],
                            f"The node conditions fix {', '.join(fixed)}. {action}")


def prep_branch_recovery(job_dir, node_id, action: str) -> dict:
    """Change a preparation decision at its source, before derived preps."""
    from mdclaw.node.graph import _iter_ancestor_ids

    if job_dir and node_id:
        nodes = (_load_progress_v3(Path(job_dir) / "progress.json") or {}).get("nodes", {})
        for ancestor in _iter_ancestor_ids(nodes, node_id):
            entry = nodes.get(ancestor, {})
            parents = entry.get("parents") or []
            if (entry.get("type") == "prep" and len(parents) == 1
                    and nodes.get(parents[0], {}).get("type") == "source"):
                return _branch_recovery(job_dir, "prep", parents, action)
    return {"retry_same_node": False, "next_action": action}


def _recovery_from_input_resolution(job_dir: str, node_id: str) -> dict[str, Any] | None:
    try:
        from mdclaw.node.inputs import input_resolution_recovery

        hint = input_resolution_recovery(job_dir, node_id)
    except Exception:  # noqa: BLE001
        return None
    if not hint:
        return None
    return {
        "action": "create_node",
        "reason": hint.get("code") or "parent_node_not_completed",
        "node_type": hint.get("node_type"),
        "parent_node_ids": hint.get("suggested_parent_node_ids", []),
        "blocking_node_id": hint.get("blocking_node_id"),
        "blocking_status": hint.get("blocking_status"),
        "next_command": hint.get("next_command"),
        "message": hint.get("message"),
        "source": "input_resolution_recovery",
    }


def _workflow_recommendation_option(tool_result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not tool_result:
        return None
    recommendation = tool_result.get("workflow_recommendation")
    if not recommendation and not tool_result.get("recommended_next_action"):
        return None
    return {
        "action": "follow_workflow_recommendation",
        "reason": "tool_workflow_recommendation",
        "workflow_recommendation": recommendation,
        "recommended_next_action": tool_result.get("recommended_next_action"),
        "recommended_next_skills": tool_result.get("recommended_next_skills", []),
        "source": "tool_result",
    }


def trace_failure(job_dir: str, node_id: str) -> dict[str, Any]:
    """Explain a failed node and compute read-only recovery options."""
    jd = Path(job_dir).resolve()
    node_json = jd / "nodes" / node_id / "node.json"
    if not node_json.exists():
        from mdclaw.node.snapshot import node_missing_error

        return node_missing_error(str(jd), node_id)

    node = read_node(str(jd), node_id)
    metadata = node.get("metadata") or {}
    artifacts = node.get("artifacts") or {}
    bundle = _read_failure_bundle(str(jd), node)
    manifest, tool_result, evidence_files = bundle
    progress = _load_progress_v3(jd / "progress.json") or {}
    nodes_index = progress.get("nodes", {})

    parents = list(node.get("parent_node_ids") or [])
    deps = list(node.get("dependency_node_ids") or [])
    parent_statuses = {
        parent_id: (nodes_index.get(parent_id) or {}).get("status")
        for parent_id in parents
    }
    dependency_statuses = {
        dep_id: (nodes_index.get(dep_id) or {}).get("status")
        for dep_id in deps
    }
    blocked_by = [
        {"kind": "parent", "node_id": ref_id, "status": status}
        for ref_id, status in parent_statuses.items()
        if status != "completed"
    ] + [
        {"kind": "dependency", "node_id": ref_id, "status": status}
        for ref_id, status in dependency_statuses.items()
        if status != "completed"
    ]

    failure_code = (
        metadata.get("failure_code")
        or (manifest or {}).get("code")
        or (tool_result or {}).get("code")
    )
    errors = _as_string_list(metadata.get("errors"))
    if not errors and manifest:
        errors = _as_string_list(manifest.get("errors"))
    if not errors and tool_result:
        errors = _failure_errors(tool_result)

    recovery_options: list[dict[str, Any]] = []
    input_option = _recovery_from_input_resolution(str(jd), node_id)
    if input_option:
        recovery_options.append(input_option)
    workflow_option = _workflow_recommendation_option(tool_result)
    if workflow_option:
        recovery_options.append(workflow_option)

    node_type = str(node.get("node_type") or "")
    non_branch_codes = {"tool_not_available", "missing_required_arguments", "node_context_required"}
    refusal = refusal_recovery(jd, node, bundle=bundle)
    refused = node.get("status") == "pending" and bool(refusal or manifest)
    requires_branch = refusal.get("retry_same_node") is False
    can_retry = refused and not requires_branch
    retry_message = refusal.get("next_action")
    if can_retry:
        retry_message = (
            "The tool refused before starting. Run the same pending node with corrected arguments "
            "or the values its --conditions declare. No new node is needed."
        )
    if requires_branch:
        # Only rebase the actionable fields in the returned view. The evidence
        # under artifacts/failure still describes the invocation as it ran.
        if tool_result and refusal.get("next_command"):
            original = tool_result.get("next_action")
            tool_result = {**tool_result, "next_command": refusal["next_command"],
                           "next_action": retry_message}
            if original and tool_result.get("hints"):
                tool_result["hints"] = [retry_message if hint == original else hint
                                        for hint in tool_result["hints"]]
        # Without a known branch point (e.g. a legacy job with no source),
        # only the remedy is known. Do not suggest the same unusable parents.
        branch = refusal.get("recovery_branch") or {}
        command = refusal.get("next_command")
        recovery_options.append({
            "action": "create_node",
            "reason": "retry_as_new_branch",
            "node_type": branch.get("node_type", node_type) if command else None,
            "parent_node_ids": branch.get("parents", parents) if command else None,
            "next_command": command,
            "message": refusal.get("next_action"),
            "source": "trace_failure",
        })
    if can_retry:
        recovery_options.append({
            "action": "run_node",
            "reason": "refused_before_start",
            "node_id": node_id,
            "node_type": node_type,
            "message": retry_message,
            "source": "trace_failure",
        })
    if (
        node.get("status") == "failed"
        and not requires_branch
        and node_type
        and node_type != "source"
        and not blocked_by
        and failure_code not in non_branch_codes
    ):
        recovery_options.append({
            "action": "create_node",
            "reason": "retry_as_new_branch",
            "node_type": node_type,
            "parent_node_ids": parents,
            "next_command": _create_node_command(str(jd), node_type, parents),
            "message": (
                "Create a fresh branch from the same completed parent nodes; "
                "do not mutate the failed node in place."
            ),
            "source": "trace_failure",
        })

    return {
        "success": True,
        "code": "ok",
        "job_dir": str(jd),
        "node_id": node_id,
        "node_type": node_type,
        "status": node.get("status"),
        "failure_code": failure_code,
        "errors": errors,
        "warnings": node.get("warnings", []),
        "failure_manifest": evidence_files.get("failure_manifest"),
        "evidence_files": evidence_files,
        "tool_result": tool_result,
        "parent_statuses": parent_statuses,
        "dependency_statuses": dependency_statuses,
        "blocked_by": blocked_by,
        "recent_events": read_events(str(jd), node_id=node_id)[-10:],
        "can_retry_same_node": can_retry,
        "same_node_retry_message": (
            retry_message if refused or requires_branch else
            "Do not rerun a failed workflow node in place with changed inputs; "
            "create a new branch node from an appropriate completed ancestor."
        ),
        "recovery_options": recovery_options,
        "next_commands": [
            option["next_command"]
            for option in recovery_options
            if isinstance(option.get("next_command"), str)
        ],
        "artifact_keys": sorted(artifacts.keys()),
    }


def cli_argv(argv: Optional[list[str]] = None) -> list[str]:
    """Return a compact argv list suitable for failure artifacts."""
    if argv is not None:
        return [str(part) for part in argv]
    return [Path(sys.argv[0]).name or "mdclaw", *[str(part) for part in sys.argv[1:]]]
