"""Prep and assembly must retain the deposited water site partitions."""

from pathlib import Path

import gemmi
import pytest

from mdclaw._node import read_node
from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.solvation.preflight import SolutePositions
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_site_partition_roundtrip import _alt_water, _ions
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _job, _source


def _pair(mixed):
    ion = _ions("MG2", 14).splitlines(keepends=True)[0]
    return (ion if mixed else _alt_water("HOH", "A", -2.1, .3)) + _alt_water("WAT", "B", 2.1, .7)


@pytest.mark.parametrize("mixed", [True, False])
@pytest.mark.parametrize("route", ["pdb", "override", "assembly"])
def test_prep_one_site_across_water_aliases_and_ions(tmp_path, mixed, route):
    header = BIOMT_PDB.split("ATOM  ")[0]
    anchor = _ions("MG2", 14).splitlines(keepends=True)[0].replace("A 101", "A 102").replace("A MG", "  MG")
    source = _source(tmp_path, header + _pair(mixed) + ("" if mixed else anchor), ".pdb")
    if route == "assembly":
        result = generate_biological_assembly_candidates(
            structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format="cif")
        source = Path(result["candidates"][0]["file_path"])
    job, node = _job(tmp_path, source)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"],
                             **({"structure_file": str(source)} if route == "override" else {}))
    if mixed:
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
        assert "altloc" in result["next_action"] and read_node(job, node)["status"] == "pending"
    else:
        assert result["success"], result.get("errors")
        assert result["crystal_waters"]["kept_count"] == (2 if route == "assembly" else 1)
        assert all(w["altloc"] == "B" and w["resname"] == "WAT" for w in result["crystal_waters"]["kept"])


@pytest.mark.parametrize("mixed", [True, False])
def test_independent_water_label_survives_pdb_assembly(tmp_path, mixed):
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + _pair(mixed), ".cif")
    doc = gemmi.cif.read(str(source))
    block = doc.sole_block()
    labels = block.find_values("_atom_site.label_asym_id")
    for i, alt in enumerate(block.find_values("_atom_site.label_alt_id")):
        labels[i] = alt
    block.find_values("_pdbx_struct_assembly_gen.asym_id_list")[0] = "A,B"
    doc.write_file(str(source))
    result = generate_biological_assembly_candidates(
        structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format="pdb")
    pdb = Path(result["candidates"][0]["file_path"])
    assert validate_pdb_ion_identities(pdb) is None
    with SolutePositions(pdb).path() as selected:
        records = [line for line in selected.read_text().splitlines() if line.startswith("HETATM")]
        assert len(records) == (8 if mixed else 12)


@pytest.mark.parametrize("route", ["direct", "short", "dup", "add_number"])
def test_atom_major_model_alias_keeps_all_hydrogens(tmp_path, route):
    # An OPC hydrogen-only row cannot prove the alias is solvent by itself.
    parts = [_alt_water(*args).splitlines(keepends=True) for args in [
        ("HOH", "A", 2.4, .2), ("OPC", "B", 2.6, .8),
        ("HOH", "A", -2.4, .7), ("OPC", "B", -2.6, .3),
    ]]
    rows = [r for group in zip(*parts) for r in group]
    body = "".join(r[:6] + f"{i:5d}" + r[11:] for i, r in enumerate(rows, 1))
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + body, ".pdb")
    if route != "direct":
        result = generate_biological_assembly_candidates(
            structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred",
            output_format="pdb", chain_naming=route)
        source = Path(result["candidates"][0]["file_path"])
    assert validate_pdb_ion_identities(source) is None
    with SolutePositions(source).path() as selected:
        atoms = [line for line in selected.read_text().splitlines() if line.startswith("HETATM")]
        assert [line[16:20] for line in atoms] == ([" OPC"] * 3 + [" HOH"] * 3) * (
            1 if route == "direct" else 2)
