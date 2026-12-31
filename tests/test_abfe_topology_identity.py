"""ABFE must decouple the prepared ligand, even when its PDB chain was projected."""

import importlib
import json
from pathlib import Path

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.fep.abfe import AbfeError, build_decoupled_system, ligand_atoms_in_topology
from tests.test_structure_component_contracts import _gol

_RECORD = dict(residue_name="GOL", chain_id="A", author_chain="A", resnum=492, net_charge=0)
_MAP = {"components": [dict(source_label_asym_id="A", source_auth_asym_id="A", pdb_chain_id="B",
                            atom_index_start=0, atom_index_end_exclusive=2, prepared_fragment_role="ligand")]}


@pytest.fixture
def builds(monkeypatch):
    calls = []

    def intercept(**kwargs):
        calls.append(kwargs)
        return {"success": False, "code": "stop_after_preflight"}

    monkeypatch.setattr(importlib.import_module("mdclaw.amber.build_system"), "build_amber_system", intercept)
    return calls


@pytest.mark.parametrize("chain,number,mapped,valid", [
    ("A", 492, False, True), ("B", 492, True, True), ("B", 999, False, False),
    ("B", 492, False, False), ("A", 999, False, False), ("A", 492, True, False),
])
def test_direct_build_checks_input_before_amber(tmp_path, builds, chain, number, mapped, valid):
    source = tmp_path / "input.pdb"
    source.write_text(_gol(chain).replace(" 492 ", f" {number} ") + "END\n")
    if mapped:
        (tmp_path / "chain_identity_map.json").write_text(json.dumps(_MAP))
    result = build_decoupled_system(pdb_file=str(source), ligand_chemistry=[_RECORD], ligand="A:GOL:492",
                                    platform="Reference", output_dir=str(tmp_path))
    if valid:
        assert len(builds) == 1 and result.get("code") == "fep_endstate_build_failed", result
    else:
        assert not builds and result.get("code") == "abfe_ligand_not_found", result
        assert result["next_action"] and not list(tmp_path.glob("decoupled_topology*"))


@pytest.mark.parametrize("chain,number", [("B", 999), ("B", 492), ("A", 999)])
def test_built_topology_cannot_substitute_another_residue(tmp_path, chain, number):
    from openmm.app import PDBFile

    source = tmp_path / "built.pdb"
    source.write_text(_gol(chain).replace(" 492 ", f" {number} ") + "END\n")
    top = PDBFile(str(source)).topology
    with pytest.raises(AbfeError) as err:
        ligand_atoms_in_topology(top, _RECORD)
    assert err.value.code == "abfe_ligand_not_found"


@pytest.mark.parametrize("variant", ["mapped", "wrong_chain", "override", "wrong_range"])
def test_build_checks_nearest_prep_against_solvated_input(tmp_path, builds, variant):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    base = Path(job) / "nodes" / prep / "artifacts"
    base.mkdir(parents=True, exist_ok=True)
    (base / "merged.pdb").write_text(_gol("B") + "END\n")
    (base / "chain_identity_map.json").write_text(json.dumps(_MAP))
    complete_node(job, prep, artifacts={"merged_pdb": "artifacts/merged.pdb", "ligand_chemistry": [_RECORD],
                                         "chain_identity_map": "artifacts/chain_identity_map.json"})
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    box = tmp_path / "solvated.pdb"
    prefix = "ATOM     99  CA  ALA C   1       8.100   0.000   0.000  1.00  0.00           C\nTER\n"
    box.write_text((prefix if variant == "wrong_range" else "") +
                   _gol("A" if variant == "wrong_chain" else "B") + "END\n")
    complete_node(job, solv, artifacts={"solvated_pdb": str(box),
                                         "box_dimensions": dict(box_a=32, box_b=32, box_c=32)},
                  metadata={"water_model": "tip3p"})
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    override = [{**_RECORD, "smiles": "CO"}] if variant == "override" else None
    result = build_decoupled_system(job_dir=job, node_id=topo, platform="Reference", ligand_chemistry=override)
    if variant == "mapped":
        assert len(builds) == 1 and result.get("code") == "fep_endstate_build_failed", result
    else:
        assert not builds and result.get("code") in ("abfe_ligand_not_found", "input_resolution_blocked"), result
        assert result["next_action"] and read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("variant", ["translated", "substitution", "tampered"])
def test_direct_solvated_build_follows_extracted_prep(tmp_path, builds, variant):
    from mdclaw._common import sha256_file
    from mdclaw.fep.abfe import extract_ligand

    source = tmp_path / "input.pdb"
    source.write_text(_gol("AA") + "END\n")
    record = {**_RECORD, "chain_id": "AA", "author_chain": "AA"}
    extracted = extract_ligand(pdb_file=str(source), ligand_chemistry=[record], output_dir=str(tmp_path))
    assert extracted["success"], extracted
    prep = Path(extracted["merged_pdb"])
    chemistry = prep.parent / "ligand_chemistry.json"
    records = json.loads(chemistry.read_text()) if chemistry.exists() else [record]
    box = tmp_path / "solvated.pdb"
    chain = next(s[21] for s in prep.read_text().splitlines() if s.startswith("HETATM"))
    box.write_text(_gol("Z" if variant == "substitution" else chain).replace("0.000", "5.000") + "END\n")
    if variant == "tampered":
        prep.write_text("REMARK changed\n" + prep.read_text())
    (tmp_path / "solvation_metadata.json").write_text(json.dumps(dict(
        output_file=box.name, input_file=str(prep), output_pdb_sha256=sha256_file(box), crystal_waters={"count": 0},
        box_dimensions=dict(box_a=32, box_b=32, box_c=32))))
    result = build_decoupled_system(pdb_file=str(box), ligand_chemistry=records, platform="Reference",
                                    output_dir=str(tmp_path))
    if variant == "translated":
        assert len(builds) == 1 and result.get("code") == "fep_endstate_build_failed", result
    else:
        assert not builds and result.get("code") == "abfe_ligand_not_found", result


@pytest.mark.parametrize("prefix", ["single", "altloc", "extra-point"])
@pytest.mark.parametrize("replace", [False, True])
def test_selected_topology_follows_the_ligand_not_a_raw_offset(tmp_path, prefix, replace):
    from types import SimpleNamespace
    from openmm.app import PDBFile
    from mdclaw.fep.abfe import _build_ligand_block
    from tests.test_site_partition_roundtrip import _alt_water

    water = _alt_water("HOH", " ", 6., 1.)
    raw = water
    if prefix == "altloc":
        raw = _alt_water("HOH", "A", 6., .8) + _alt_water("HOH", "B", 9., .2)
    if prefix == "extra-point":
        raw += "HETATM    4 EP   HOH A 101      13.800   6.000   0.000  1.00  0.00          X \n"
    path = tmp_path / "raw.pdb"
    path.write_text(raw + "TER\n" + _gol("A") + "END\n")
    inputs = SimpleNamespace(pdb_file=path, ligand_chemistry=[_RECORD], solvated=False, warnings=[])
    block = _build_ligand_block(inputs, _RECORD, None, None)
    selected = tmp_path / "selected.pdb"
    ligand = _gol("A")
    selected.write_text(water + "TER\n" + (ligand.replace("C1", "C9") if replace else ligand) + "END\n")
    topology = PDBFile(str(selected)).topology
    if replace:
        with pytest.raises(AbfeError, match="ligand"):
            ligand_atoms_in_topology(topology, _RECORD, block=block)
    else:
        assert ligand_atoms_in_topology(topology, _RECORD, block=block) == [3, 4]


def test_solvated_prefix_uses_the_selected_prep(tmp_path):
    from types import SimpleNamespace
    from mdclaw.fep.abfe import _build_ligand_block
    from tests.test_site_partition_roundtrip import _alt_water

    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    merged = tmp_path / "merged.pdb"
    first = _alt_water("HOH", "A", 6., .8)
    merged.write_text(first + _alt_water("HOH", "B", 9., .2) + "TER\n" + _gol("A") + "END\n")
    complete_node(job, prep, artifacts={"merged_pdb": str(merged), "ligand_chemistry": [_RECORD]})
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    box = tmp_path / "box.pdb"
    box.write_text(_alt_water("HOH", " ", 6., 1.) + "TER\n" + _gol("A") + "END\n")
    complete_node(job, solv, artifacts={"solvated_pdb": str(box)})
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    inputs = SimpleNamespace(pdb_file=box, ligand_chemistry=[_RECORD], solvated=True, warnings=[])
    assert _build_ligand_block(inputs, _RECORD, job, topo).names == ("C1", "O1")
