"""study.plans submodule (behavior-preserving split)."""

from __future__ import annotations
import json
import os
from pathlib import Path
from typing import Any, Optional
from mdclaw._lock import file_lock

from mdclaw.study._base import (
    _atomic_write_json,
    _load_study,
    _now_iso,
    _resolve_study_dir,
    _solvent_regime,
    _study_plan_path,
    _validate_study_plan,
    logger,
)


def _plan_job_ids(plan: dict) -> list[str]:
    return [str(j.get("job_id")) for j in (plan or {}).get("jobs", []) if isinstance(j, dict) and j.get("job_id")]


def record_study_plan(
    study_dir: str,
    plan: dict,
    plan_id: Optional[str] = None,
    status: str = "active",
    rationale: Optional[str] = None,
    metadata: Optional[dict] = None,
    overwrite: bool = True,
) -> dict:
    """Persist a small study-level MD research plan.

    The plan records scientific intent and design. It does not create workflow
    nodes or replace per-job DAG state.
    """
    result: dict[str, Any] = {
        "success": False,
        "study_dir": None,
        "plan_file": None,
        "plan": None,
        "errors": [],
        "warnings": [],
    }
    errors = _validate_study_plan(plan)
    if errors:
        result["errors"].extend(errors)
        return result
    try:
        sd = _resolve_study_dir(study_dir)
        plan_key = plan_id or "active"
        plan_file = _study_plan_path(sd, plan_key)
        now = _now_iso()
        sd.mkdir(parents=True, exist_ok=True)
        with file_lock(sd / "study.lock"):
            study = _load_study(sd)
            if plan_file.exists() and not overwrite:
                result["code"] = "study_plan_exists"
                result["errors"].append(
                    f"study plan already exists at {plan_file}; pass --overwrite true to revise it"
                )
                return result
            plan_payload = {
                "plan_schema_version": plan.get("plan_schema_version", 2),
                **plan,
            }
            record = {
                "record_type": "study_plan",
                "plan_id": plan_key,
                "status": status,
                "created_at": now,
                "updated_at": now,
                "rationale": rationale,
                "metadata": metadata or {},
                "plan": plan_payload,
            }
            _atomic_write_json(plan_file, record)
            study["updated_at"] = now
            _atomic_write_json(sd / "study.json", study)

        result.update({
            "success": True,
            "study_dir": str(sd),
            "plan_file": str(plan_file),
            "plan": record,
            # The record nests the plan (``plan.plan.jobs``); the job ids are
            # what callers check after adding a job, so surface them flat.
            "job_ids": _plan_job_ids(plan_payload),
            "warnings": result["warnings"],
        })
        return result
    except Exception as exc:  # noqa: BLE001
        logger.error(f"record_study_plan failed: {exc}")
        result["errors"].append(f"record_study_plan failed: {type(exc).__name__}: {exc}")
        return result


def get_study_plan(study_dir: str, plan_id: Optional[str] = None) -> dict:
    """Read a study plan using the same validation as record_study_plan."""
    from mdclaw.node.io import _load_json_settled

    result: dict[str, Any] = {
        "success": False,
        "study_dir": None,
        "plan_file": None,
        "plan": None,
        "errors": [],
        "warnings": [],
    }
    try:
        sd = _resolve_study_dir(study_dir)
        _load_study(sd)
        plan_file = _study_plan_path(sd, plan_id or "active")
        data = _load_json_settled(plan_file)
        if data is None:
            result["errors"].append(f"study plan not found at {plan_file}")
            return result
        plan = data.get("plan") if isinstance(data, dict) else None
        errors = _validate_study_plan(plan)
        if errors:
            result.update({
                "code": "study_plan_invalid",
                "errors": errors,
                "next_action": "Restore the plan or correct the reported fields with record_study_plan.",
            })
            return result
        result.update({
            "success": True,
            "study_dir": str(sd),
            "plan_file": str(plan_file),
            "plan": data,
            "job_ids": _plan_job_ids(plan),
        })
        return result
    except Exception as exc:  # noqa: BLE001
        logger.error(f"get_study_plan failed: {exc}")
        result["errors"].append(f"get_study_plan failed: {type(exc).__name__}: {exc}")
        return result


def job_solvent_route(job: Path, params: dict) -> tuple[str | None, dict]:
    """Resolve the job and its linked plan identically for prep and CLI guidance.

    An explicit link is mandatory once recorded. For old, unlinked jobs,
    discover plans from the directory entries, independent of a negative stat
    during an atomic rename. A moved study takes precedence over a cached path.
    """
    study = params.get("study_dir")
    plan_id = params.get("study_plan_id")
    try:
        if job.parent.name == "jobs":
            root = job.parent.parent
            entries = os.listdir(root)
            if "study.json" in entries or "study_plan.json" in entries:
                study = root
        if plan_id and not study:
            raise ValueError("The linked study directory is missing")
        plan = {}
        if study and (plan_id or "study_plan.json" in os.listdir(study)):
            stored = get_study_plan(str(study), plan_id=plan_id)
            if not stored["success"]:
                raise ValueError(" ".join(stored["errors"]))
            plan = stored["plan"]["plan"]
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f"Cannot determine the solvent route from the study plan for {job}. {exc}") from exc
    return _solvent_regime(params, plan), plan


def prep_solvent_route(planned: str | None, prepared: str | None) -> str | None:
    """Resolve a prep branch, including a direct request to skip solvation.

    A plan without a solv step cannot accept an explicit prep. In particular,
    the latter can retain ions that the implicit topology must exclude.
    Membrane and free-energy routes use explicit prep but retain their own
    restrictions on crystal waters.
    """
    if prepared is None:
        return planned
    if prepared in ("implicit", "vacuum"):
        return prepared
    if prepared != "explicit":
        raise ValueError(f"Unrecognized prep_solvent_type {prepared!r}.")
    if planned in ("implicit", "vacuum"):
        raise ValueError(f"The {planned} plan skips solvation and conflicts with --solvent-type explicit.")
    return planned or prepared


def list_study_plans(study_dir: str) -> dict:
    """List persisted study plans for a study directory."""
    result: dict[str, Any] = {
        "success": False,
        "study_dir": None,
        "plans": [],
        "errors": [],
        "warnings": [],
    }
    try:
        sd = _resolve_study_dir(study_dir)
        _load_study(sd)
        plan_files: list[Path] = []
        active = sd / "study_plan.json"
        if active.exists():
            plan_files.append(active)
        plans_dir = sd / "plans"
        if plans_dir.is_dir():
            plan_files.extend(sorted(plans_dir.glob("*.json")))

        plans: list[dict] = []
        for plan_file in plan_files:
            try:
                data = json.loads(plan_file.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                result["warnings"].append(f"could not read {plan_file}: {exc}")
                continue
            plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
            plans.append({
                "plan_id": data.get("plan_id"),
                "status": data.get("status"),
                "plan_file": str(plan_file),
                "question": plan.get("question"),
                "md_goal": plan.get("md_goal"),
                "updated_at": data.get("updated_at"),
            })

        result.update({
            "success": True,
            "study_dir": str(sd),
            "plans": plans,
            "warnings": result["warnings"],
        })
        return result
    except Exception as exc:  # noqa: BLE001
        logger.error(f"list_study_plans failed: {exc}")
        result["errors"].append(f"list_study_plans failed: {type(exc).__name__}: {exc}")
        return result
