"""Recoverable node publication. All mutations here hold progress.lock.

A batch becomes recoverable by a single rename of its staging directory.
A member then exists either in staging or at its final path, never as an
empty reservation. Only the index commit retires the plan. A retry verifies
*all* destinations before moving any more directories.
"""

import json
import os
from pathlib import Path

from mdclaw.node.io import _atomic_write_json

_PENDING = ".node-publication"


def legacy_lock_only(directory: Path) -> bool:
    """An unindexed slot occupied by an old lookup. Never delete or reuse it."""
    lock = directory / "node.lock"
    try:
        return (not directory.is_symlink() and not lock.is_symlink() and lock.is_file()
                and lock.stat().st_size == 0 and list(directory.iterdir()) == [lock])
    except OSError:
        return False


def pending(job: Path) -> bool:
    return (job / _PENDING).is_dir()


def _publish(job: Path, node_id: str) -> None:
    destination = job / "nodes" / node_id
    if os.path.lexists(destination):
        raise FileExistsError(f"Node directory already exists: {destination}")
    os.rename(job / _PENDING / node_id, destination)


def publish_batch(job: Path, stage: Path, records: dict) -> None:
    """Commit the decision before exposing any of its members."""
    (job / "nodes").mkdir(exist_ok=True)
    _atomic_write_json(stage / "plan.json", records)
    os.rename(stage, job / _PENDING)
    for node_id in records:
        _publish(job, node_id)


def _matches_plan(data: dict, planned: dict) -> bool:
    """Status, owner and artifacts can change once a directory is visible."""
    identity = ("node_id", "schema_version", "created_at", "node_type", "parent_node_ids",
                "dependency_node_ids", "label", "conditions")
    return (isinstance(data, dict) and isinstance(data.get("metadata"), dict)
            and all(data.get(key) == planned.get(key) for key in identity)
            and data["metadata"].get("scheme") == planned["metadata"].get("scheme"))


def recover_batch(job: Path) -> set[str]:
    """Replay only moves that did not take place, never regenerate a node."""
    directory = job / _PENDING
    if not pending(job):
        return set()
    plan_path = directory / "plan.json"
    if directory.is_symlink() or plan_path.is_symlink():
        raise ValueError("Unexpected link in node publication")
    plan = json.loads(plan_path.read_text())
    if not isinstance(plan, dict) or not plan:
        raise ValueError("Unreadable node publication plan")
    if any(child != plan_path and child.name not in plan for child in directory.iterdir()):
        raise ValueError("Unplanned file in node publication")
    remaining = []
    for node_id, record in plan.items():
        if (not node_id or Path(node_id).name != node_id or node_id in (".", "..")
                or not isinstance(record, dict) or record.get("node_id") != node_id
                or not isinstance(record.get("metadata"), dict) or record.get("status") != "pending"):
            raise ValueError(f"Invalid planned node {node_id!r}")
        staged = directory / node_id
        destination = job / "nodes" / node_id
        if os.path.lexists(staged):
            if os.path.lexists(destination):
                raise ValueError(f"Occupied destination for planned node {node_id}")
            remaining.append(node_id)
            source = staged
        else:
            source = destination
        path = source / "node.json"
        if source.is_symlink() or path.is_symlink() or not (source / "artifacts").is_dir():
            raise ValueError(f"Invalid publication directory for {node_id}")
        actual = json.loads(path.read_text())
        matches = actual == record if source == staged else _matches_plan(actual, record)
        if not matches:
            raise ValueError(f"Node {node_id} differs from its publication plan")
    for node_id in remaining:
        _publish(job, node_id)
    return set(plan)


def finish_batch(job: Path, scratch: Path) -> None:
    """Retire atomically into private scratch space, after writing the index."""
    os.rename(job / _PENDING, scratch / "committed")
