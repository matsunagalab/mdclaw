"""Carry prep identity through edits that preserve the order of chain blocks."""
from __future__ import annotations

import json
from collections import Counter
from itertools import groupby
from pathlib import Path


IDENTITY_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def identity_failure(result, job_dir, node_id, exc, *, output=None):
    """Keep invalid input pending and never publish a mismatched child."""
    from mdclaw._node import fail_tool

    if output is not None:
        output.unlink(missing_ok=True)
    return fail_tool(result, "input_resolution_blocked", f"Cannot preserve prep identity: {exc}",
                     job_dir=job_dir, node_id=node_id,
                     extra={"next_action": "Use the merged PDB, chain map and ligand chemistry of one prep."})


def shift_conversion(item: dict, old_start: int, old_stop: int, new_start: int) -> None:
    """Translate the merged indices of an unchanged converted ligand in place."""
    for atom in (item.get("source_conversion") or {}).get("heavy_atom_mapping", []):
        index = atom.get("merged_atom_index")
        if (type(index) is not int or not old_start <= index < old_stop
                or index - old_start != atom["prepared"]["atom_index"]):
            raise ValueError("Converted ligand has inconsistent merged atom indices.")
        atom["merged_atom_index"] = new_start + index - old_start


def parent_identity(pdb: Path, job_dir, node_id, content: bytes):
    """Read only the immediate prep's map and chemistry, never older offsets."""
    from mdclaw.structure.ligand_identity import read_map

    parent_map = records = None
    if job_dir and node_id:
        from mdclaw._node import _find_ancestor_node_id, _read_artifact_from_node

        prep = _find_ancestor_node_id(job_dir, node_id, "prep")
        if prep:
            parent_map = _read_artifact_from_node(job_dir, prep, "chain_identity_map")
            records = _read_artifact_from_node(job_dir, prep, "ligand_chemistry")
    else:
        path = pdb.with_suffix(".ligand_chemistry.json")
        if not path.is_file() and pdb.name == "merged.pdb":
            path = pdb.parent / "ligand_chemistry.json"
            if not path.is_file() and pdb.parent.name.split("_")[0] == "merge":
                # A DAG stores the chemistry at the root of the prep's artifacts.
                # Only borrow this copy when its binding can be verified.
                if (pdb.parent / "chain_identity_map.json").is_file():
                    path = pdb.parent.parent / "ligand_chemistry.json"
        if path.is_file():
            records = json.loads(path.read_text())
    mapping = read_map(pdb, parent_map, records=records, content=content)
    if mapping is None:
        return None
    blocks = list(_blocks(content))
    old = 0
    for idx, (component, (chain, previous)) in enumerate(zip(mapping["components"], blocks, strict=True)):
        stop = old + len(previous)
        if (chain != component["pdb_chain_id"] or component.get("topology_chain_index", idx) != idx
                or component["atom_index_start"] != old or component["atom_index_end_exclusive"] != stop
                or component.get("atom_count", len(previous)) != len(previous)):
            raise ValueError(f"Chain {idx} disagrees with the prep component map.")
        old = stop
    return mapping, records or [], blocks


def _blocks(content: bytes):
    # merge writes one contiguous run per topology chain, even when a label
    # occurs again after the 62-character chain pool wraps. Ignore serials.
    rows = (line for line in content.decode().splitlines() if line.startswith(("ATOM  ", "HETATM")))
    for chain, block in groupby(rows, key=lambda row: row[21].strip()):
        yield chain, [row[11:].rstrip() for row in block]


def rebase_ranges(mapping: dict, output: Path, blocks=None) -> dict:
    """Reindex the actual chain runs after atom edits that preserve chain order."""
    new = 0
    conversions = {}
    after = _blocks(output.read_bytes())
    for i, (component, (chain, updated)) in enumerate(zip(mapping["components"], after, strict=True)):
        if chain != component["pdb_chain_id"]:
            raise ValueError("Preparation changed the chain order.")
        ligand = (component.get("prepared_fragment_role") == "ligand" or component.get("ligand_instance_id")
                  or component.get("source_conversion"))
        if ligand and blocks is not None and blocks[i][1] != updated:
            raise ValueError("Preparation would change ligand atoms.")
        if component.get("source_conversion"):
            old, stop = component["atom_index_start"], component["atom_index_end_exclusive"]
            shift_conversion(component, old, stop, new)
            instance = component["ligand_instance_id"]
            if instance in conversions:
                raise ValueError("Ambiguous converted ligand component.")
            conversions[instance] = old, stop, new
        component.update(atom_index_start=new, atom_index_end_exclusive=new + len(updated), atom_count=len(updated))
        new += len(updated)
    return conversions


def _rebase_water_chains(mapping, kept):
    """A merge appends water chains in groups of up to 9999 residues."""
    counts = Counter(w["merged_chain"] for w in kept)
    components = []
    start = None
    for component in mapping["components"]:
        if component.get("prepared_fragment_role") == "crystal_water":
            if start is None:
                start = component.get("residue_index_start")
            count = counts.pop(component["pdb_chain_id"], 0)
            if not count:
                continue
            component.update(topology_chain_index=len(components), residue_count=count)
            if start is not None:
                component.update(residue_index_start=start, residue_index_end_exclusive=start + count)
                start += count
        components.append(component)
    mapping["components"] = components


def publish_edit(identity, output: Path, result: dict, water_record: dict, node_id) -> dict:
    """Finish any coordinate edits before binding all child records to the same PDB."""
    from mdclaw.structure.crystal_waters import derive_water_record

    artifacts = derive_water_record(result, water_record, output, output.parent, node_id=node_id)
    if identity is None:
        return artifacts
    from mdclaw.structure.ligand_identity import bind_map

    mapping, records, blocks = identity
    if water_record.get("dropped_in_step"):
        _rebase_water_chains(mapping, water_record["kept"])
    conversions = rebase_ranges(mapping, output, blocks)
    for record in records:
        if record.get("source_conversion"):
            shift_conversion(record, *conversions[record["ligand_instance_id"]])
    mapping = bind_map(mapping, output, records)
    path = output.with_suffix(".chain_identity_map.json")
    path.write_text(json.dumps(mapping, indent=2))
    result.update(chain_identity_map=mapping, chain_identity_map_file=str(path))
    artifacts["chain_identity_map"] = f"artifacts/{path.name}"
    if records:
        output.with_suffix(".ligand_chemistry.json").write_text(json.dumps(records, indent=2))
        result["ligand_chemistry"] = artifacts["ligand_chemistry"] = records
    return artifacts
