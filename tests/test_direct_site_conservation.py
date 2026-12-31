"""Coordinates and chemistry must survive alternate-site selection and loading."""

import json
from pathlib import Path

import gemmi
import mdtraj as md
import numpy as np
import openmm as mm
import pytest
from openmm import app, unit

from mdclaw import _topology_pablo
from mdclaw.amber.build_system import build_amber_system
from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.analyze.cv import CVError, compile_cvs
from mdclaw.simulation.restraints import (
    DistanceRestraintError, load_distance_restraints, select_restraint_atoms,
)
from mdclaw.solvation import water
from mdclaw.solvation.preflight import SolutePositions
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_deposit_quality_preservation import _HEADER
from tests.test_ion_topology_invariants import _read, _water
from tests.test_openmm_system_server import _hydrogenated_dipeptide
from tests.test_water_source_identity import _job, _source
from tests.test_water_xml_identity import _CELL, _openmm

_AMBER = ("amber14-all.xml", "amber14/tip3p.xml")
_CHARMM = ("charmm36_2024.xml", "charmm36_2024/water.xml")


@pytest.fixture(scope="module")
def peptide(tmp_path_factory):
    return _hydrogenated_dipeptide(tmp_path_factory.mktemp("pep")).read_text().split("END")[0]


def _metal(name, alt, element, charge):
    row = _atom(25 if alt == "A" else 26, 1, 13.7 if alt == "A" else 14,
                res=name, alt=alt, occ={"A": .3, "B": .7, " ": 1}[alt])
    return row[:12] + f"{element:<4}" + row[16:76] + f"{element:>2}{charge}+" + "\n"


def _box(folder, peptide, metals, *, n_cl=2, site=None):
    path = folder / "input.pdb"
    salt = "".join(_atom(i + 27, 102 + i, -5 - 4 * i, res="CL") for i in range(n_cl))
    path.write_text(_CELL + peptide + metals + salt + "TER\n"
                    + (site or _water(31, 14, 2.4)) + _water(32, -8, 3) + "END\n")
    return path


def _build(pdb, route):
    if route == "amber":
        return build_amber_system(
            pdb_file=str(pdb), output_dir=str(pdb.parent / "topo"), water_model="tip3p",
            forcefield="ff14SB", pablo_auto_download=False, minimize_max_iterations=1,
            box_dimensions=dict(box_a=32, box_b=32, box_c=32),
        )
    return _openmm(pdb, *_AMBER)


@pytest.mark.parametrize("route", ["openmm", "amber", "solvate"])
@pytest.mark.parametrize("first,second", [
    (("MG", "MG", 2), ("ZN", "ZN", 2)),
    (("FE2", "FE", 2), ("FE", "FE", 3)),
])
def test_mixed_ion_site_requires_choice_before_loading(tmp_path, peptide, monkeypatch, route, first, second):
    metals = _metal(first[0], "A", *first[1:]) + _metal(second[0], "B", *second[1:])
    if route == "solvate":
        pdb = _source(tmp_path, peptide + metals + "TER\n", ".pdb")
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available",
                            lambda: pytest.fail("Unresolved site reached solvent backend selection"))
        result = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip3p",
                                         dist=13, salt=True, saltcon=0)
    else:
        result = _build(_box(tmp_path, peptide, metals), route)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert "altloc" in result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("route", ["openmm", "amber", "solvate"])
def test_aliases_of_one_ion_share_a_position_and_charge(tmp_path, peptide, monkeypatch, route):
    metals = _metal("MG", "A", "MG", 2) + _metal("MG2", "B", "MG", 2)
    if route == "solvate":
        pdb = _source(tmp_path, peptide + metals + "TER\n", ".pdb")
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
        result = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip3p",
                                         dist=13, salt=True, saltcon=0)
        assert result["success"], result.get("errors")
        assert result["ion_counts"]["anion_count"] == 2
        return
    result = _build(_box(tmp_path, peptide, metals), route)
    assert result["success"], result.get("errors")
    assert result["system_net_charge_e"] == pytest.approx(0, abs=1e-6)
    top = app.PDBFile(result["topology_pdb"])
    ion, = [atom for atom in top.topology.atoms() if atom.element.symbol == "Mg"]
    oxygen = next(a for a in top.topology.atoms() if a.residue.name == "HOH" and a.name == "O")
    xyz = top.getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    assert np.linalg.norm(xyz[ion.index] - xyz[oxygen.index]) == pytest.approx(2.4, abs=.15)


@pytest.mark.parametrize("alias", ["XMG", "MG"])
def test_xml_site_identity_allows_an_atom_or_residue_alias(tmp_path, peptide, alias):
    # A different atom name alone must not turn two positions into two atoms.
    first = _metal(alias, "A", "MG", 2)
    first = first[:12] + "MG2 " + first[16:]
    pdb = _box(tmp_path, peptide, first + _metal("MG", "B", "MG", 2))
    result = _build(pdb, "openmm")
    assert result["success"], result.get("errors")
    assert result["system_net_charge_e"] == pytest.approx(0, abs=1e-6)
    assert _read(result, "system_xml").getNumParticles() == 32


@pytest.mark.parametrize("case", ["ter", "icode", "chain", "model", "blank"])
def test_independent_sites_keep_both_ions(tmp_path, case):
    first = _metal("MG", "A", "MG", 2)
    second = _metal("ZN", "B", "ZN", 2)
    if case == "ter":
        first += "TER\n"
    elif case == "model":
        first = "MODEL        1\n" + first + "ENDMDL\nMODEL        2\n"
        second += "ENDMDL\n"
    elif case == "icode":
        second = second[:26] + "A" + second[27:]
    elif case == "chain":
        first = first[:20] + "A" + first[21:]
        second = second[:20] + "B" + second[21:]
    else:
        first = _metal("MG", " ", "MG", 2)
        second = _metal("ZN", " ", "ZN", 2)
    path = _source(tmp_path, first + second, ".pdb")
    assert validate_pdb_ion_identities(path) is None
    with SolutePositions(path).path() as selected:
        assert len([r for r in selected.read_text().splitlines() if r.startswith("HETATM")]) == 2


def test_two_character_assembly_chains_keep_zinc_precision_and_coordinating_waters(tmp_path):
    source = Path(__file__).parent / "data" / "6kuy_trp99_piece1.pdb"
    peptide = "".join(row for row in source.read_text().splitlines(keepends=True)
                      if row.startswith("ATOM") and 103 <= int(row[22:26]) <= 107)
    ions = ("HETATM 7373 ZN  A ZN A 402      36.900  -0.600  59.650  0.50 15.00          ZN  \n"
            "HETATM 7374 ZN  B ZN A 402      39.900  -0.600  59.650  0.50 24.00          ZN  \n"
            "HETATM 7375  O   HOH A 403      42.300  -0.600  59.650  1.00 23.87           O  \n")
    path = _source(tmp_path, _HEADER + peptide + "TER\n" + ions, ".cif")
    doc = gemmi.cif.read(str(path))
    block = doc.sole_block()
    for i, alt in enumerate(block.find_values("_atom_site.label_alt_id")):
        if alt in ("A", "B"):
            block.find_values("_atom_site.occupancy")[i] = "0.499" if alt == "A" else "0.501"
    doc.write_file(str(path))
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly", assembly_mode="preferred",
        output_format="pdb", chain_naming="add_number")
    job, node = _job(tmp_path, Path(result["candidates"][0]["file_path"]))
    result = prepare_complex(job_dir=job, node_id=node, include_types=["protein", "ion"], cap_termini=False)
    assert result["success"], result.get("errors")
    rows = Path(result["merged_pdb"]).read_text().splitlines()
    assert sorted(float(row[30:38]) for row in rows if row[12:16].strip() == "ZN") == [39.9, 84.9]
    assert [row[17:20] for row in rows if row[12:16].strip() == "SG"] == ["CYS", "CYS"]
    assert result["crystal_waters"]["kept_count"] == 2


def _water_alt(alt, y, occ):
    return "".join(r[:16] + alt + r[17:54] + f"{occ:6.2f}" + r[60:]
                   for r in _water(31, 14, y).splitlines(keepends=True))


@pytest.mark.parametrize("route", ["openmm", "amber"])
@pytest.mark.parametrize("order", ["B", "AB", "BA"])
def test_direct_build_selects_an_intact_water_before_loading(tmp_path, peptide, route, order):
    site = "".join(_water_alt(a, 2.4, .7) if a == "B" else _water_alt(a, 6, .3) for a in order)
    pdb = _box(tmp_path, peptide, _metal("MG", " ", "MG", 2), site=site)
    original = pdb.read_bytes()
    (tmp_path / "solvation_metadata.json").write_text(json.dumps({
        "output_file": pdb.name, "water_model": "tip3p",
        "crystal_waters": {"count": 1, "residue_indices": [5]},
        "statistics": {"bulk_waters": 1, "crystal_waters": 1},
        "box_dimensions": dict(box_a=32, box_b=32, box_c=32),
    }))
    result = _build(pdb, route)
    assert result["success"], result.get("errors")
    assert pdb.read_bytes() == original
    assert _read(result, "system_xml").getNumParticles() == 32
    top = app.PDBFile(result["topology_pdb"]).topology
    ion, = [a for a in top.atoms() if a.element.symbol == "Mg"]
    oxygen, = [a for a in top.atoms() if a.residue.index == 5 and a.element.symbol == "O"]
    xyz = _read(result, "state_xml").getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    assert np.linalg.norm(xyz[ion.index] - xyz[oxygen.index]) == pytest.approx(2.4, abs=.15)


@pytest.mark.parametrize("damage", ["drop", "swap"])
def test_openmm_checks_water_sites_against_effective_input(tmp_path, peptide, monkeypatch, damage):
    pdb = _box(tmp_path, peptide, _metal("MG", " ", "MG", 2))
    load = _topology_pablo.load_topology

    def damaged(path, **kwargs):
        result = load(path, **kwargs)
        model = app.Modeller(result.topology, result.positions)
        first, second = [a for a in model.topology.residues() if a.name == "HOH"]
        if damage == "drop":
            model.delete([first])
        else:
            xyz = np.array(model.positions.value_in_unit(unit.nanometer))
            for a, b in zip(first.atoms(), second.atoms(), strict=True):
                xyz[[a.index, b.index]] = xyz[[b.index, a.index]]
            model.positions = xyz * unit.nanometer
        result.topology, result.positions = model.topology, model.positions
        return result

    monkeypatch.setattr(_topology_pablo, "load_topology", damaged)
    result = _build(pdb, "openmm")
    assert result.get("code") == "topology_validation_failed"
    assert result["next_action"] and not result.get("system_xml")


def _external_ion(folder, peptide, name, alt, q):
    if name == "GA":
        element, xml = "GA", _CHARMM if peptide else _CHARMM[1:]
    else:
        extra = folder / "ion.xml"
        extra.write_text("""<ForceField>
 <AtomTypes><Type name="gold" class="gold" element="Au" mass="196.97"/></AtomTypes>
 <Residues><Residue name="XAU"><Atom name="AU" type="gold" charge="1"/></Residue></Residues>
 <NonbondedForce coulomb14scale="0.8333333333333334" lj14scale="0.5">
  <UseAttributeFromResidue name="charge"/><Atom type="gold" sigma="0.25" epsilon="0.3"/>
 </NonbondedForce>
</ForceField>""")
        element, xml = "AU", (*_AMBER, str(extra))
    pdb = _box(folder, peptide, _metal(name, alt, element, q), n_cl=q)
    return _openmm(pdb, *xml)


@pytest.mark.parametrize("name,q", [("GA", 3), ("XAU", 1)])
def test_external_ion_b_only_survives_xml_binding(tmp_path, name, q):
    result = _external_ion(tmp_path, "", name, "B", q)
    assert result["success"], result.get("errors")
    assert result["system_net_charge_e"] == pytest.approx(0, abs=1e-6)
    top = app.PDBFile(result["topology_pdb"]).topology
    ion, = [a for a in top.atoms() if a.residue.name == name]
    assert ion.formalCharge == q
    system = _read(result, "system_xml")
    nb, = [f for f in system.getForces() if isinstance(f, mm.NonbondedForce)]
    assert nb.getParticleParameters(ion.index)[0].value_in_unit(unit.elementary_charge) == q


@pytest.mark.parametrize("name,q", [("GA", 2), ("XAU", 3)])
def test_external_ion_explicit_charge_must_match_xml(tmp_path, name, q):
    result = _external_ion(tmp_path, "", name, " ", q)
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("system_xml")


def test_alternate_custom_ion_missing_both_declarations_is_refused(tmp_path, peptide):
    pdb = _box(tmp_path, peptide, _metal("CAL", "B", "CA", 2)[:66] + "\n")
    result = _openmm(pdb, "charmm36.xml", "charmm36/water.xml")
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("system_xml")


@pytest.fixture(scope="module", params=[("GA", 3), ("XAU", 1)])
def external_topology(tmp_path_factory, peptide, request):
    name, q = request.param
    result = _external_ion(tmp_path_factory.mktemp(name), peptide, name, " ", q)
    assert result["success"], result.get("errors")
    return result


@pytest.mark.parametrize("consumer", ["restraint", "cv", "solute_heavy"])
def test_external_ion_is_excluded_from_solute_selection(external_topology, consumer):
    result = external_topology
    top = app.PDBFile(result["topology_pdb"]).topology
    ion, = [a for a in top.atoms() if a.element.symbol in ("Ga", "Au")]
    spec = dict(selection_group1="resSeq 1 and not water", selection_group2="resid 1", name="d")
    if consumer == "cv":
        analysis = md.load(result["topology_pdb"]).topology
        assert ion.index in analysis.select(spec["selection_group1"])
        with pytest.raises(CVError, match="1 bare-ion"):
            compile_cvs([dict(spec, type="distance")], analysis)
    elif consumer == "restraint":
        restraints = [dict(spec, force_constant_kj_mol_nm2=1000, target_distance_nm=.4)]
        with pytest.raises(DistanceRestraintError, match="1 bare-ion"):
            load_distance_restraints(system=_read(result, "system_xml"), topology=top,
                                     distance_restraints=restraints, is_periodic=True)
    else:
        assert ion.index not in select_restraint_atoms(top, consumer)["atom_indices"]
