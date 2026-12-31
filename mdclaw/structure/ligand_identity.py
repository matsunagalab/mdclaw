"""Bind portable ligand chemistry and component ranges to one prepared PDB."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

from mdclaw._common import sha256_file


def _chemistry(record: dict) -> str:
    # A DAG resolves its paths relative to the owning prep. The chemistry
    # and the atom correspondence are invariant when the job is moved.
    content = dict(record)
    for key in ("sdf", "sdf_file", "pdb", "coordinate_file"):
        if location := record.get(key):
            file = Path(location)
            content[key] = sha256_file(file) if file.is_file() else None
    conversion = record.get("source_conversion")
    if isinstance(conversion, dict):
        content["source_conversion"] = {k: v for k, v in conversion.items()
                                        if k not in {"source_file", "prepared_file"}}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bind_map(mapping: dict, pdb: Path, records: list) -> dict:
    """Stamp this prep's own records and return a new, coordinate-specific map."""
    if not records:
        return mapping
    digest = sha256_file(pdb)
    for record in records:
        record["merged_pdb_sha256"] = digest
    return {**mapping, "merged_pdb_sha256": digest, "ligand_record_sha256": [_chemistry(r) for r in records]}


def _locations(source: Path):
    local = source.parent / "chain_identity_map.json"
    specific = source.with_suffix(".chain_identity_map.json")
    if source.name == "merged.pdb" and source.parent.name.split("_")[0] == "merge":
        # The enriched merge-local map replaces the old raw sidecar.
        # Only older jobs kept a single map above multiple merge folders.
        yield local
        yield specific
        yield source.parent.parent / "chain_identity_map.json"
    else:
        yield specific
        yield local


def _legacy_extraction(source: Path, mapping: dict, content: bytes | None) -> dict:
    """Recover source labels from a sealed solvent prep, verifying its exact parent slice."""
    from mdclaw.node.io import _read_artifact_from_node, _read_node_json_path
    from mdclaw.structure.source_io import pdb_component_blocks

    if mapping.get("pdb_chain_id_policy") != "inherited_from_parent_prep" or len(mapping["components"]) != 1:
        return mapping
    component = mapping["components"][0]
    if not isinstance(component, dict) or component.get("source_label_asym_id") or component.get("source_auth_asym_id"):
        return mapping
    prep = source.resolve().parent.parent.parent
    if prep.parent.name != "nodes":
        return mapping
    jd = str(prep.parent.parent)
    child = _read_node_json_path(prep / "node.json") or {}
    meta = child.get("metadata") or {}
    parent = meta.get("derived_from_prep_node_id")
    if (meta.get("tool") != "extract_ligand" or child.get("status") != "completed"
            or not parent or child.get("parent_node_ids") != [parent]
            or _read_artifact_from_node(jd, prep.name, "merged_pdb") != str(source.resolve())):
        return mapping
    recorded = meta.get("ligand") or {}
    original = _read_artifact_from_node(jd, parent, "merged_pdb")
    if not original or not recorded.get("residue_name"):
        raise ValueError("Missing the parent of the legacy solvent preparation.")
    rows = Path(original).read_text().splitlines()
    blocks = pdb_component_blocks(rows, recorded["residue_name"], recorded.get("resnum"))
    lines = (source.read_bytes() if content is None else content).decode().splitlines()
    atoms = [line for line in lines if line.startswith(("ATOM  ", "HETATM"))]
    if len(blocks) != 1 or [rows[i] for i in blocks[0].rows] != atoms:
        raise ValueError("Solvent coordinates differ from the selected parent ligand.")
    owner = dict(component, source_label_asym_id=recorded.get("chain_id"),
                 source_auth_asym_id=recorded.get("author_chain"))
    return {**mapping, "components": [owner]}


def read_map(pdb: Path, parent_map=None, *, records=None, content: bytes | None = None, subset=False) -> dict | None:
    """Read one authoritative map. Never fall through a failed verification."""
    source = Path(pdb)
    records = records or []
    mapping = parent_map
    if mapping is None:
        mapping = next((path for path in _locations(source) if path.is_file()), None)
    try:
        if isinstance(mapping, (str, Path)):
            mapping = json.loads(Path(mapping).read_text())
        if mapping is not None and (not isinstance(mapping, dict) or not isinstance(mapping.get("components"), list)):
            raise ValueError("Invalid component map.")
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise ValueError("Invalid ligand chemistry records.")
        digest = (mapping or {}).get("merged_pdb_sha256")
        if digest is not None or any("merged_pdb_sha256" in r for r in records):
            actual = hashlib.sha256(source.read_bytes() if content is None else content).hexdigest()
            if digest != actual or any(r.get("merged_pdb_sha256") != actual for r in records):
                raise ValueError("The component map and chemistry must identify the same coordinate set.")
            allowed = mapping.get("ligand_record_sha256")
            received = Counter(_chemistry(r) for r in records)
            if not isinstance(allowed, list) or not received or not (received <= Counter(allowed) if subset
                                                                     else received == Counter(allowed)):
                raise ValueError("The ligand chemistry does not belong to this prepared structure.")
        elif mapping:
            mapping = _legacy_extraction(source, mapping, content)
    except (OSError, TypeError) as exc:
        raise ValueError(f"Cannot verify ligand identity: {exc}") from exc
    return mapping
