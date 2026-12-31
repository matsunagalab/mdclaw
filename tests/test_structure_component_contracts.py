"""Column 21 and short names require whole-component evidence before conversion."""

import json
from pathlib import Path

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.fep.abfe import extract_ligand
from mdclaw.solvation.pdb_identity import _iter_pdb_residues, _write_packmol_safe_solute
from mdclaw.solvation.preflight import SolutePositions, estimate_solute_charge
from mdclaw.structure.metal_coordination import compare_metal_sites, has_multivalent_metal
from tests.test_ion_topology_invariants import _read, _water
from tests.test_openmm_system_server import _hydrogenated_dipeptide
from tests.test_water_xml_identity import _CELL, _ion, _openmm


@pytest.fixture(scope="module")
def diala(tmp_path_factory):
    return _hydrogenated_dipeptide(tmp_path_factory.mktemp("diala")).read_text().split("TER")[0]


@pytest.mark.parametrize("blank", ["none", "CA", "all"])
def test_terminal_alanine_is_one_residue_even_without_elements(tmp_path, diala, blank):
    rows = []
    for line in diala.splitlines():
        if line.startswith("ATOM") and line[22:26].strip() == "2":
            line = line[:17] + "CALA" + line[21:]
            if blank in ("all", line[12:16].strip()):
                line = line[:66]
        rows.append(line)
    source, packed = tmp_path / "input.pdb", tmp_path / "packed.pdb"
    body = "\n".join(rows) + "\nTER\n"
    source.write_text(body + "END\n")
    assert not has_multivalent_metal(source)
    assert not compare_metal_sites(source, source)["sites"]
    assert SolutePositions(source, topology=True).chain_map == {}
    assert _write_packmol_safe_solute(source, packed) == 2
    for file in source, packed:
        first, last = _iter_pdb_residues(file)
        assert (first["atom_count"], last["resname"], last["chain_id"], last["atom_count"]) == (12, "CALA", "A", 11)
    assert estimate_solute_charge(source)["charge"] == 0
    ion = "HETATM   25 MG    MG M 102       8.225   1.668   0.000  1.00 15.00          MG2+\nEND\n"
    source.write_text(body + ion)
    swapped = tmp_path / "swapped.pdb"
    swapped.write_text(body.replace(" O   CALA", " OX  CALA").replace(
        " OXT CALA", " O   CALA").replace(" OX  CALA", " OXT CALA") + ion)
    assert source.read_text() != swapped.read_text()
    site, = compare_metal_sites(source, swapped)["sites"]
    assert not site["changed"] and site["protein_oxygens"] == {"prepared": 1, "current": 1}


def test_calcium_on_chain_aa_keeps_its_charge(tmp_path):
    from openmm import unit
    from tests.test_crystal_water_contracts import _atom

    source = tmp_path / "box.pdb"
    ion = _ion("CAL", "2+", "CA")
    ion = ion[:20] + "AA" + ion[22:]
    source.write_text(ion + "END\n")
    site, = compare_metal_sites(source, source)["sites"]
    assert site["metal"] == "CAL AA:101"
    assert estimate_solute_charge(source)["charge"] == 2
    source.write_text(_CELL + ion + _atom(2, 102, 6, res="CL") + _atom(3, 103, 12, res="CL")
                      + _water(4, -5, 0) + "END\n")
    result = _openmm(source, "charmm36/water.xml")
    assert result["success"], result.get("errors")
    system = _read(result, "system_xml")
    force = next(f for f in system.getForces() if type(f).__name__ == "NonbondedForce")
    assert force.getParticleParameters(0)[0].value_in_unit(unit.elementary_charge) == pytest.approx(2)
    assert "AA" in result["parameters"]["pdb_chain_map"]


@pytest.mark.parametrize("builder", ["xml", "amber"])
@pytest.mark.parametrize("alias,model", [("HOH", "opc"), ("OPC", "opc"), ("T5P", "tip3p")])
def test_alias_water_is_bonded_before_loading(tmp_path, diala, builder, alias, model):
    from openmm import app, unit
    from mdclaw.amber.build_system import build_amber_system

    source = tmp_path / "box.pdb"
    original = _CELL + diala + "TER\n" + _water(101, 13.7, 2.4, res=alias) + "END\n"
    source.write_text(original)
    if builder == "xml":
        result = _openmm(source, "amber14-all.xml", f"amber14/{model}.xml")
    else:
        result = build_amber_system(
            pdb_file=str(source), output_dir=str(tmp_path / "topo"), forcefield="ff14SB",
            water_model=model, box_dimensions=dict(box_a=32, box_b=32, box_c=32),
            pablo_auto_download=False, minimize_max_iterations=1)
    assert source.read_text() == original
    assert result["success"], result.get("errors")
    conservation = result["topology_validation"]["input_conservation"]
    assert conservation["water_oxygen_sites_preserved"] and conservation["input_water_oxygens"] == 1
    system, state = _read(result, "system_xml"), _read(result, "state_xml")
    top = app.PDBFile(result["topology_pdb"]).topology
    expected = 26 + int(model == "opc")
    assert system.getNumParticles() == top.getNumAtoms() == len(state.getPositions()) == expected
    assert system.getNumConstraints() == 15
    assert sum(system.isVirtualSite(i) for i in range(expected)) == int(model == "opc")
    water = list(top.residues())[-1]
    assert water.name == "HOH" and len(list(water.internal_bonds())) == 2
    assert system.getParticleMass(24).value_in_unit(unit.dalton) == pytest.approx(1.008, abs=.001)


def test_only_water_composition_uses_water_names(tmp_path):
    from mdclaw.amber.topology_validation import validate_loader_conservation
    from mdclaw._topology_pablo import load_topology
    from openmm import app

    source = tmp_path / "box.pdb"
    ligand = "HETATM    1  C1  OPC A 101       1.000   0.000   0.000  1.00  0.00           C\n"
    ligand += "HETATM    2  O1  OPC A 101       2.000   0.000   0.000  1.00  0.00           O\n"
    source.write_text(ligand + "TER\n" + _water(101, 13.7, 2.4, res="OPC") + "END\n")
    reference = app.PDBFile(str(source))
    with SolutePositions(source, topology=True).path() as selected:
        assert selected.read_text().startswith(ligand)
        loaded = load_topology(selected, auto_download=False)
    assert [r.name for r in loaded.topology.residues()] == ["OPC", "HOH"]

    def check():
        return validate_loader_conservation(reference.topology, loaded.topology,
                                            reference_positions=reference.positions,
                                            loaded_positions=loaded.positions)

    report = check()
    assert report["status"] == "passed" and report["input_water_oxygens"] == 1
    loaded.positions[2] = loaded.positions[0]
    assert check()["status"] == "failed" and not check()["water_oxygen_sites_preserved"]


def _gol(chain):
    return "".join(
        f"HETATM{i:5d} {name:<4} GOL{chain:>2} 492    {i:8.3f}{0.:8.3f}{0.:8.3f}"
        f"{1.:6.2f}{18.:6.2f}          {name[0]:>2}\n"
        for i, name in enumerate(("C1", "O1"), 1))


@pytest.mark.parametrize("chains", [("AA",), ("AA", "BA")])
@pytest.mark.parametrize("observed", ["AA", "BA"])
def test_direct_ligand_extraction_checks_the_requested_chain(tmp_path, observed, chains):
    source = tmp_path / "input.pdb"
    source.write_text(_gol(observed) + "END\n")
    records = [dict(residue_name="GOL", chain_id=c, resnum=492, net_charge=0) for c in chains]
    result = extract_ligand(ligand="AA:GOL:492", pdb_file=str(source), ligand_chemistry=records,
                            output_dir=str(tmp_path))
    if observed == "AA":
        assert result["success"] and result["n_atoms"] == 2
    else:
        assert result.get("code") == "abfe_ligand_not_found" and result["next_action"]
        assert not list(tmp_path.glob("ligand_leg*"))


@pytest.mark.parametrize("change", [{}, {"source_label_asym_id": "BA"}, {"source_auth_asym_id": "Y"},
                                    {"pdb_chain_id": "B"}, {"atom_index_start": 0},
                                    {"atom_index_end_exclusive": 2}, {"ligand_instance_id": "BA:GOL:492"}])
def test_parent_map_binds_ligand_to_exact_atom_range(tmp_path, change):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    base = Path(job) / "nodes" / prep / "artifacts"
    base.mkdir(exist_ok=True, parents=True)
    record = dict(residue_name="GOL", chain_id="AA", author_chain="X", resnum=492, net_charge=0,
                  ligand_instance_id="AA:GOL:492")
    other = "ATOM     99  CA  ALA C   1       8.100   0.000   0.000  1.00  0.00           C\n"
    (base / "merged.pdb").write_text(other + "TER\n" + _gol("D") + "END\n")
    component = dict(source_label_asym_id="AA", source_auth_asym_id="X", source_chain_id="A",
                     ligand_instance_id="AA:GOL:492", prepared_fragment_role="ligand", pdb_chain_id="D",
                     atom_index_start=1, atom_index_end_exclusive=3, atom_count=2)
    components = [dict(atom_index_start=0, atom_index_end_exclusive=1, pdb_chain_id="C"), {**component, **change}]
    (base / "chain_identity_map.json").write_text(json.dumps({"components": components}))
    complete_node(job, prep, artifacts={"merged_pdb": "artifacts/merged.pdb", "ligand_chemistry": [record],
                                         "chain_identity_map": "artifacts/chain_identity_map.json"})
    child = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = extract_ligand(ligand="X:GOL:492", job_dir=job, node_id=child)
    if change:
        assert result.get("code") == "abfe_ligand_not_found" and result["next_action"]
        assert read_node(job, child)["status"] == "pending"
    else:
        assert result["success"] and result["n_atoms"] == 2
        assert _gol("D") in Path(result["merged_pdb"]).read_text()


@pytest.mark.parametrize("label", [None, "AA", "BA"])
def test_shared_author_requires_distinguishing_evidence(tmp_path, label):
    source = tmp_path / "input.pdb"
    source.write_text(_gol("A") + "END\n")
    records = [dict(residue_name="GOL", chain_id=c, author_chain="A", resnum=492, net_charge=0)
               for c in ("AA", "BA")]
    if label:
        owner = dict(pdb_chain_id="A", source_label_asym_id=label, source_auth_asym_id="A",
                     atom_index_start=0, atom_index_end_exclusive=2)
        (tmp_path / "chain_identity_map.json").write_text(json.dumps({"components": [owner]}))
    outcome = extract_ligand(ligand="AA:GOL:492", pdb_file=str(source), ligand_chemistry=records,
                             output_dir=str(tmp_path))
    assert outcome["success"] == (label == "AA")
    if not outcome["success"]:
        assert outcome["next_action"] and not list(tmp_path.glob("ligand_leg*"))


def test_ligand_name_cannot_override_a_terminal_residue(tmp_path, diala):
    lines = [line[:17] + "CALA" + line[21:] for line in diala.splitlines()
             if line.startswith("ATOM") and line[22:26].strip() == "2"]
    source = tmp_path / "input.pdb"
    source.write_text("\n".join(lines) + "\nEND\n")
    records = [dict(residue_name="CAL", chain_id="AA", resnum=2, net_charge=0)]
    outcome = extract_ligand(ligand="AA:CAL:2", pdb_file=str(source), ligand_chemistry=records,
                             output_dir=str(tmp_path))
    assert not outcome["success"]


@pytest.mark.parametrize("field, number", [(" 492", 492), ("0492", 492), ("+492", 492),
                                          ("-001", -1), ("A001", 10001)])
def test_pdb_component_number_matches_the_loaded_topology(tmp_path, field, number):
    from openmm import app
    from mdclaw.fep.abfe import AbfeError, _LigandSite, ligand_atoms_in_topology, select_ligand_block

    source = tmp_path / "ligand.pdb"
    rows = [line[:22] + field + line[26:] for line in _gol("A").splitlines()]
    source.write_text("\n".join(rows) + "\nEND\n")
    topology = app.PDBFile(str(source)).topology
    assert next(topology.residues()).id == str(number)
    record = dict(residue_name="GOL", chain_id="A", resnum=number)
    block = select_ligand_block(source, record)
    site = _LigandSite.from_block(block, rows)
    assert ligand_atoms_in_topology(topology, record, block=site) == [0, 1]
    for mismatch in (dict(chain_id="B"), dict(resnum=number + 1)):
        with pytest.raises(AbfeError):
            select_ligand_block(source, {**record, **mismatch})
