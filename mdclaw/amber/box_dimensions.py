"""Resolve one unpadded periodic box before any topology builder starts."""

import json
import math
from pathlib import Path

_LENGTHS = ("box_a", "box_b", "box_c")
_ANGLES = ("alpha", "beta", "gamma")


def _cryst1(pdb: Path):
    # A malformed cell is different from an absent one (normal for Packmol).
    with pdb.open() as stream:
        for line in stream:
            if line.startswith("CRYST1"):
                try:
                    return {key: float(line[start:end]) for key, start, end in zip(
                        _LENGTHS + _ANGLES, (6, 15, 24, 33, 40, 47), (15, 24, 33, 40, 47, 54))}
                except ValueError as exc:
                    raise ValueError("invalid CRYST1 record") from exc
    return None


def _check_dimensions(boxes: dict, *, allow_skew: bool) -> None:
    # PDB stores lengths to .001 A and angles to .01 degrees. Keep the
    # original JSON precision for builders that add their own packing margin.
    for key in _LENGTHS + _ANGLES:
        values = {}
        for name, box in boxes.items():
            if not isinstance(box, dict):
                raise ValueError(f"{name} must contain a box_dimensions object")
            # A lengths-only legacy record makes no assertion about the
            # angles of the actual periodic vectors read from the PDB.
            if allow_skew and key in _ANGLES and key not in box:
                continue
            value = box.get(key, 90 if key in _ANGLES else None)
            if (isinstance(value, bool) or not isinstance(value, (float, int))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} requires a positive finite number for {key}")
            values[name] = value
        tolerance = (0.0005 if key in _LENGTHS else 0.005) + 1e-9
        if max(values.values()) - min(values.values()) > tolerance:
            detail = ", ".join(f"{name}={value}" for name, value in values.items())
            raise ValueError(f"conflicting {key} values ({detail})")
        if key in _ANGLES and not allow_skew and any(abs(v - 90) > tolerance for v in values.values()):
            raise ValueError("this builder requires an orthorhombic solvation box")


def resolve_box_record(pdb_file, record, *, job_dir, solv_id, node_box, requested=None,
                       legacy_sidecar=False, openmm=False, required=False) -> dict:
    """Cross-check declarations only for the same solvated structure.

    A bare prep can have a crystallographic unit cell or share a directory
    with another system. Neither establishes that this prep was solvated.
    """
    if "refusal" in record:
        return record
    bound = record.get("solvated")
    boxes = {}
    try:
        if requested is not None:
            boxes["box_dimensions argument"] = requested
        if node_box is not None:
            boxes["solv artifact"] = node_box
        if "box_dimensions" in record:
            boxes["solvation bundle"] = record["box_dimensions"]
        if solv_id:
            from mdclaw._node import _read_artifact_from_node, _read_metadata_field

            # The DAG resolver omits JSON artifacts it could not decode.
            # Check nonstandard artifact names as well as the portable file.
            if node_box is None:
                artifact = _read_artifact_from_node(job_dir, solv_id, "box_dimensions")
                if isinstance(artifact, str) and Path(artifact).is_file():
                    boxes["solv artifact"] = json.loads(Path(artifact).read_text())
                elif artifact is not None and not isinstance(artifact, str):
                    boxes["solv artifact"] = artifact

            metadata = _read_metadata_field(job_dir, solv_id, "box_dimensions")
            if metadata is not None:
                boxes["solv metadata"] = metadata
        if bound or (legacy_sidecar and not boxes):
            pdb = Path(pdb_file).resolve()
            sidecar = pdb.parent / "box_dimensions.json"
            if sidecar.is_file():
                boxes[sidecar.name] = json.loads(sidecar.read_text())
            if bound and (cell := _cryst1(pdb)) is not None:
                boxes["CRYST1"] = cell
        if not boxes:
            if required:
                raise ValueError("no box_dimensions or CRYST1 record for explicit solvent")
            return record
        _check_dimensions(boxes, allow_skew=openmm and "CRYST1" in boxes)
        return {**record, "box_dimensions": next(iter(boxes.values()))}
    except (OSError, ValueError, OverflowError) as exc:
        message = f"Invalid solvation box: {exc}"
        return {**record, "refusal": {
            "success": False, "error_type": "ValidationError",
            "code": "explicit_solvent_box_dimensions_missing",
            "message": message, "errors": [message], "warnings": [],
            "next_action": "Use matching box dimensions and PDB from the same solvation, "
                           "or create a new solv branch and build from it.",
        }}
