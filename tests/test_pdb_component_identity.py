"""Every PDB consumer needs the same chain and residue boundaries."""

import json
from pathlib import Path

import pytest


@pytest.mark.parametrize("other,ter", [("BA", True), ("BB", True), ("A", True), ("AA", True), ("AA", False), (None, True)])
def test_merged_ligand_extraction_requires_one_component(tmp_path, other, ter):
    from openmm import app

    from mdclaw.fep.abfe import extract_ligand, ligand_atoms_in_topology

    def component(chain, i):
        return "".join(
            f"HETATM{i+j:5d} {name:<4} GOL{chain:>2}{492:4d}    "
            f"{i+j:8.3f}{0.:8.3f}{0.:8.3f}{1.:6.2f}{18.:6.2f}          {name[0]:>2}\n"
            for j, name in enumerate(("C1", "O1"))
        ) + ("TER\n" if ter else "")

    source = tmp_path / "source.pdb"
    source.write_text(component("AA", 1) + (component(other, 3) if other else "") + "END\n")
    records = [dict(residue_name="GOL", chain_id=chain, resnum=492, net_charge=0)
               for chain in dict.fromkeys(("AA", other)) if chain]
    result = extract_ligand(ligand="AA:GOL:492", pdb_file=str(source),
                            ligand_chemistry=records, output_dir=str(tmp_path))
    if other:
        # Prep may have rewritten author chains, so guessing is unsafe.
        assert result.get("code") == "abfe_ligand_ambiguous"
    else:
        assert result["success"] and result["n_atoms"] == 2
        top = app.PDBFile(result["merged_pdb"]).topology
        assert ligand_atoms_in_topology(top, result["ligand"]) == [0, 1]
        identity = json.loads((Path(result["output_dir"]) / "chain_identity_map.json").read_text())
        component, = identity["components"]
        assert component["source_chain_id"] == "AA"
        assert component["pdb_chain_id"] == next(top.chains()).id


@pytest.mark.parametrize("chain", ["A", "AA", "BA"])
@pytest.mark.parametrize("after", [2.4, 6.0])
def test_metal_audit_recognises_full_chain(tmp_path, chain, after):
    from mdclaw.structure.metal_coordination import compare_metal_sites, has_multivalent_metal
    from tests.test_pdb_position_partitions import _site

    before, current = tmp_path / "prep.pdb", tmp_path / "current.pdb"
    metal = _site(1, 0, " ", 1, chain=chain)
    for path, distance in [(before, 2.4), (current, after)]:
        path.write_text(metal + _site(2, distance, " ", 1, chain="WW", name="HOH"))
    assert has_multivalent_metal(before)
    (site,) = compare_metal_sites(before, current)["sites"]
    assert site["metal"] == f"MG {chain}:101"
    assert site["waters"] == {"prepared": 1, "current": int(after == 2.4)}
    assert site["changed"] == (after != 2.4)


@pytest.mark.parametrize("tool", ["openmm", "amber"])
def test_extended_ion_chains_survive_topology(tmp_path, tool):
    from openmm import app, unit

    from mdclaw.amber.build_system import build_amber_system
    from tests.test_ion_topology_invariants import _read, _water
    from tests.test_pdb_position_partitions import _site
    from tests.test_water_xml_identity import _CELL, _openmm

    chains = ["A", "BA", "AA"]
    ions = "".join(_site(i + 1, x, " ", 1, chain=c, name=name) + "TER\n"
                   for i, (x, c, name) in enumerate(zip([-6.5, -.5, 6.5], chains, ["MG", "MG", "ND"])))
    source = tmp_path / "box.pdb"
    original = _CELL + ions + _water(5, 0, 5) + "END\n"
    source.write_text(original)
    if tool == "openmm":
        result = _openmm(source, "amber14-all.xml", "amber14/tip3p.xml")
    else:
        result = build_amber_system(
            pdb_file=str(source), output_dir=str(tmp_path / "topo"), forcefield="ff14SB",
            water_model="tip3p", box_dimensions=dict(box_a=32, box_b=32, box_c=32),
            pablo_auto_download=False, minimize_max_iterations=1)
    assert result["success"], result.get("errors")
    assert source.read_text() == original
    topology = app.PDBFile(result["topology_pdb"]).topology
    system = _read(result, "system_xml")
    force = next(f for f in system.getForces() if f.__class__.__name__ == "NonbondedForce")
    assert [force.getParticleParameters(i)[0].value_in_unit(unit.elementary_charge)
            for i in range(3)] == pytest.approx([2, 2, 3])
    mapping = result["parameters"]["pdb_chain_map"]
    assert [a.residue.chain.id for a in list(topology.atoms())[:3]] == [mapping.get(c, c) for c in chains]
    assert len({"A", "W", *mapping.values()}) == 4


@pytest.mark.parametrize("tool", ["openmm", "amber"])
def test_topology_refuses_lossy_chain_projection(tmp_path, tool):
    from mdclaw.amber.build_system import build_amber_system
    from mdclaw.structure.pdb_utils import PDB_CHAIN_ID_POOL
    from tests.test_pdb_position_partitions import _site
    from tests.test_water_xml_identity import _CELL, _openmm

    source = tmp_path / "full.pdb"
    names = [*PDB_CHAIN_ID_POOL, "A9"]
    source.write_text(_CELL + "".join(_site(i, i, " ", 1, chain=name)
                                     for i, name in enumerate(names, 1)) + "END\n")
    if tool == "openmm":
        result = _openmm(source, "amber14/tip3p.xml")
    else:
        result = build_amber_system(pdb_file=str(source), output_dir=str(tmp_path / "topo"),
                                    pablo_auto_download=False, forcefield="ff14SB", water_model="tip3p",
                                    box_dimensions=dict(box_a=32, box_b=32, box_c=32))
    assert result["code"] == "invalid_parameter_value"
    assert "chain" in result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("charge", ["2+", ""])
def test_charmm_metal_keeps_three_letter_name_and_full_chain(tmp_path, charge):
    from openmm import app

    from tests.test_crystal_water_contracts import _atom
    from tests.test_crystal_waters import _water
    from tests.test_water_xml_identity import _CELL, _ion, _openmm

    ion = _ion("CAL", charge, "CA")
    source = tmp_path / "box.pdb"
    body = ion[:20] + "BA" + ion[22:] + _atom(2, 102, 6, res="CL") + _atom(3, 103, 12, res="CL")
    source.write_text(_CELL + body + _water(1, -5) + "END\n")
    result = _openmm(source, "charmm36/water.xml")
    assert result["success"], result.get("errors")
    calcium = next(app.PDBFile(result["topology_pdb"]).topology.residues())
    assert (calcium.name, calcium.chain.id) == ("CAL", result["parameters"]["pdb_chain_map"]["BA"])


@pytest.mark.parametrize("number_first", [True, False])
def test_water_only_pdb_fallback_preserves_hydrogen_bonds(tmp_path, number_first):
    from openmm import app

    from tests.test_site_partition_roundtrip import _alt_water
    from tests.test_water_xml_identity import _CELL, _openmm

    first = _alt_water("HOH", " ", 2.4, 1)
    last = _alt_water("HOH", " ", -2.4, 1)
    if number_first:
        last = last.replace(" H1 ", " 1H ").replace(" H2 ", " 2H ")
    source = tmp_path / "box.pdb"
    body = "".join(r[:6] + f"{i:5d}" + r[11:] for i, r in enumerate((first + last).splitlines(True), 1))
    source.write_text(_CELL + body + "END\n")
    result = _openmm(source, "amber14/tip3p.xml")
    assert result["success"], result.get("errors")
    top = app.PDBFile(result["topology_pdb"]).topology
    assert top.getNumAtoms() == 6 and top.getNumBonds() == 4
    assert source.read_text() == _CELL + body + "END\n"
