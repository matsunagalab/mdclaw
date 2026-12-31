"""Atomic sampling scheme registry. Writers hold the job's progress lock."""
import os
import tempfile
from pathlib import Path

from mdclaw.node.constants import SAMPLING_SCHEMES, SCHEMA_VERSION
from mdclaw.node.io import _atomic_write_json, _load_json_settled

REGISTRY_NAME = "sampling_schemes.json"
LEGACY_CLOSURES = "closed_schemes"
_REVISION = "round_registry_version"


def _confirmed(path: Path, first, project=lambda record: record, read=_load_json_settled):
    """Require consecutive agreement before importing mutable shared-file state."""
    for _ in range(2):
        current = read(path)
        if current is None:
            break
        if project(first) == project(current):
            return first
        first = current
    raise ValueError(f"Cannot confirm sampling schemes in {path}. Check storage and retry.")


def _legacy_settings(progress: dict):
    if not isinstance(progress, dict) or progress.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Invalid legacy progress schema")
    params = progress.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("Invalid job parameters")
    return params.get(SAMPLING_SCHEMES, {})


def _closures(directory: Path):
    try:
        return {p for p in directory.iterdir() if p.suffix == ".json"}
    except FileNotFoundError:
        return set()


def _validate(schemes):
    if not isinstance(schemes, dict):
        raise ValueError("Invalid sampling scheme registry")
    for name, scheme in schemes.items():
        start = scheme.get("start") if isinstance(scheme, dict) else None
        if (not isinstance(start, dict) or scheme.get("scheme_id") != name
                or not isinstance(start.get("node_ids"), list) or not start["node_ids"]
                or type(start.get("n_replicas")) is not int or start["n_replicas"] < 1
                or type(scheme.get("seed")) is not int
                or not all(isinstance(scheme.get(k), str) and scheme[k] for k in ("stage_tool", "policy"))
                or not isinstance(scheme.get("stage_args"), dict)
                or ("closed" in scheme and not isinstance(scheme["closed"], dict))):
            raise ValueError(f"Invalid sampling scheme {name!r}")


def _commit(job: Path, progress: dict, schemes: dict) -> None:
    _validate(schemes)
    revision = progress.get(_REVISION, 0) + 1
    record = {"version": revision, "schemes": schemes}
    if revision == 1:
        # A missed lookup cannot replace a published record. Even after
        # SIGKILL no subsequent writer reuses the staging file as scratch.
        with tempfile.TemporaryDirectory(dir=job) as directory:
            staged = Path(directory) / REGISTRY_NAME
            _atomic_write_json(staged, record)
            os.link(staged, job / REGISTRY_NAME)
    else:
        _atomic_write_json(job / REGISTRY_NAME, record)
    progress[_REVISION] = revision


def publish(job: Path, progress: dict, *, changed: bool = True) -> None:
    """Commit settings first. A failed index refresh is recoverable via rebuild."""
    if changed:
        _commit(job, progress, progress["params"][SAMPLING_SCHEMES])
    _atomic_write_json(job / "progress.json", progress)


def restore(path: Path, progress: dict, *, locked: bool) -> dict:
    """Project the registry into a v3 index. Only a writer may migrate a legacy job."""
    job = path.parent
    registry = job / REGISTRY_NAME
    first = _load_json_settled(registry, attempts=1)
    if first is not None or _REVISION in progress:
        record = _confirmed(registry, first)
        if not isinstance(record, dict):
            raise ValueError(f"Invalid sampling registry at {registry}")
        version = record.get("version")
        cached = progress.get(_REVISION, 0)
        if type(version) is not int or type(cached) is not int or version < max(1, cached):
            raise ValueError(f"Missing or stale sampling scheme revision at {registry}")
        schemes = record.get("schemes")
        _validate(schemes)
        if not schemes:
            raise ValueError(f"Empty registry at {registry}")
        progress[_REVISION] = version
    else:
        # Progress-only writers predate independent records. Compare just the
        # settings, never reconcile or replace unrelated node summaries here.
        if locked or _legacy_settings(progress):
            progress = _confirmed(path, progress, _legacy_settings)
        schemes = _legacy_settings(progress)
        _validate(schemes)
        directory = job / LEGACY_CLOSURES
        for closed in _confirmed(directory, _closures(directory), read=_closures):
            scheme = _load_json_settled(closed)
            _validate({closed.stem: scheme})
            if "closed" not in scheme:
                raise ValueError(f"Invalid closure at {closed}")
            schemes[closed.stem] = scheme
        if schemes and locked:
            _commit(job, progress, schemes)
    if schemes:
        if not isinstance(progress.setdefault("params", {}), dict):
            raise ValueError("Invalid job parameters")
        progress["params"][SAMPLING_SCHEMES] = schemes
    return progress
