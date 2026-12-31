"""Direct topology inputs must preserve the selected ions and physical water sites."""

from functools import wraps
from pathlib import Path

import mdtraj as md
import numpy as np
import openmm as mm
import pytest
from openmm import app, unit

from mdclaw import _topology_pablo
from mdclaw.amber.build_system import build_amber_system
from mdclaw.analyze.cv import CVError, compile_cvs
from mdclaw.openmm_system.build import build_openmm_system
from mdclaw.simulation.restraints import (
    DistanceRestraintError, load_distance_restraints, select_restraint_atoms,
)
from mdclaw.solvation import water
from tests.test_crystal_water_contracts import _atom
from tests.test_openmm_system_server import _hydrogenated_dipeptide
from tests.test_water_xml_identity import _CELL, _openmm


@pytest.fixture(scope="module")
def peptide(tmp_path_factory):
    pdb = _hydrogenated_dipeptide(tmp_path_factory.mktemp("peptide"))
    return pdb.read_text().split("END")[0]


def _water(i, x, y, *, res="HOH"):
    sites = [("O", 0, 0), ("H1", .586, .757), ("H2", .586, -.757)]
    return "".join(
        f"HETATM{10*i+j:5d} {name:<4} {res} W{i:4d}    {x+dx:8.3f}{y+dy:8.3f}"
        f"{0:8.3f}{1:6.2f}{15:6.2f}          {name[0]:>2}  \n"
        for j, (name, dx, dy) in enumerate(sites))


def _box(tmp_path, peptide, metal, order):
    symbol = "CA" if metal in {"CAL", "XCA"} else metal
    rows = []
    for alt in order:
        row = _atom(25 + len(rows), 1, 8 if alt == "A" else 14, res=metal,
                    alt=alt, occ={"A": .3, "B": .7, " ": 1}[alt])
        rows.append(row[:12] + f"{symbol:<4}" + row[16:76] + symbol + "2+\n")
    pdb = tmp_path / "input.pdb"
    pdb.write_text(_CELL + peptide + "".join(rows)
                   + _atom(27, 102, -6, res="CL") + _atom(28, 103, -12, res="CL")
                   + "TER\n" + _water(31, 14, 2.4) + _water(32, -8, 3) + "END\n")
    return pdb


def _read(result, key):
    return mm.XmlSerializer.deserialize(Path(result[key]).read_text())


@pytest.mark.parametrize("metal", ["MG", "CU", "CAL"])
@pytest.mark.parametrize("order", [" ", "B", "AB", "BA"], ids=["single", "B", "AB", "BA"])
def test_direct_xml_keeps_the_selected_ion(tmp_path, peptide, metal, order):
    pdb = _box(tmp_path, peptide, metal, order)
    original = pdb.read_bytes()
    xml = (["charmm36.xml", "charmm36/water.xml"] if metal == "CAL"
           else ["amber14-all.xml", "amber14/tip3p.xml"])
    result = _openmm(pdb, *xml)
    assert result["success"], result.get("errors")
    assert pdb.read_bytes() == original
    system = _read(result, "system_xml")
    state = _read(result, "state_xml")
    top = app.PDBFile(result["topology_pdb"]).topology
    assert system.getNumParticles() == top.getNumAtoms() == 32
    ion, = [a for a in top.atoms() if a.residue.name == metal]
    assert ion.element.symbol == ("Ca" if metal == "CAL" else metal.capitalize())
    nb, = [f for f in system.getForces() if isinstance(f, mm.NonbondedForce)]
    assert nb.getParticleParameters(ion.index)[0].value_in_unit(unit.elementary_charge) == 2
    assert result["system_net_charge_e"] == pytest.approx(0, abs=1e-6)
    oxygen = next(a for a in top.atoms() if a.residue.name == "HOH" and a.name == "O")
    xyz = state.getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    assert np.linalg.norm(xyz[ion.index] - xyz[oxygen.index]) == pytest.approx(2.4, abs=1e-4)
    assert not any("names were not restored" in w for w in result["warnings"])


def test_direct_amber_selects_ion_before_input_conservation(tmp_path, peptide):
    pdb = _box(tmp_path, peptide, "MG", "AB")
    result = build_amber_system(
        pdb_file=str(pdb), output_dir=str(tmp_path / "topo"), water_model="tip3p",
        forcefield="ff14SB", pablo_auto_download=False, minimize_max_iterations=1,
        box_dimensions=dict(box_a=32, box_b=32, box_c=32),
    )
    assert result["success"], result.get("errors")
    top = app.PDBFile(result["topology_pdb"])
    ion, = [a for a in top.topology.atoms() if a.residue.name == "MG"]
    oxygen = next(a for a in top.topology.atoms() if a.residue.name == "HOH" and a.name == "O")
    xyz = top.getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    assert np.linalg.norm(xyz[ion.index] - xyz[oxygen.index]) < 3.2


@pytest.mark.parametrize("damage", ["missing", "extra", "element", "charge"])
def test_direct_xml_verifies_ion_multiplicity_element_and_final_charge(tmp_path, peptide, monkeypatch, damage):
    pdb = _box(tmp_path, peptide, "MG", " ")
    load = _topology_pablo.load_topology
    create = app.ForceField.createSystem

    def damaged_load(path, **kwargs):
        if damage == "extra":
            extra = tmp_path / "unexpected.pdb"
            extra.write_text(path.read_text().replace("END\n", _atom(400, 104, -9, res="NA") + "END\n"))
            return load(extra, **kwargs)
        result = load(path, **kwargs)
        modeller = app.Modeller(result.topology, result.positions)
        first, second = [a for a in modeller.topology.atoms() if a.residue.name == "CL"]
        if damage == "missing":
            modeller.delete([first])
        else:
            second.element = app.element.bromine
        result.topology, result.positions = modeller.topology, modeller.positions
        return result

    @wraps(create)
    def damaged_system(self, topology, **kwargs):
        system = create(self, topology, **kwargs)
        nb, = [f for f in system.getForces() if isinstance(f, mm.NonbondedForce)]
        # Keep the net charge unchanged. Both ion charges must be checked.
        for atom, delta in zip((a for a in topology.atoms() if a.residue.name == "CL"), (-1, 1)):
            q, sigma, eps = nb.getParticleParameters(atom.index)
            nb.setParticleParameters(atom.index, q + delta * unit.elementary_charge, sigma, eps)
        return system

    if damage == "charge":
        monkeypatch.setattr(app.ForceField, "createSystem", damaged_system)
    else:
        monkeypatch.setattr(_topology_pablo, "load_topology", damaged_load)
    result = _openmm(pdb, "amber14-all.xml", "amber14/tip3p.xml")
    assert result.get("code") == "topology_validation_failed", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


def test_custom_ion_altloc_without_oxidation_state_cannot_disappear(tmp_path, peptide):
    pdb = _box(tmp_path, peptide, "CAL", "B")
    pdb.write_text(pdb.read_text().replace("CA2+\n", "CA  \n"))
    result = _openmm(pdb, "charmm36.xml", "charmm36/water.xml")
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("alias, symbol", [("MG2", "MG"), ("NA1", "NA"), ("SOD", "NA")])
def test_duplicate_alias_without_element_rejected_before_backend_selection(tmp_path, monkeypatch, alias, symbol):
    pdb = tmp_path / "duplicate.pdb"
    pdb.write_text("".join(_atom(i, 101, x, res=alias)[:12] + f"{symbol:<4}"
                           + _atom(i, 101, x, res=alias)[16:66] + "\n"
                           for i, x in [(1, 0), (2, 6)]) + "TER\nEND\n")
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available",
                        lambda: pytest.fail("Ambiguous ion reached solvent backend selection"))
    result = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path),
                                     water_model="tip3p", salt=True, saltcon=0, dist=13)
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("output_file")


@pytest.fixture(scope="module", params=["CAL", "XCA"])
def calcium(tmp_path_factory, peptide, request):
    # XCA is a custom name, bound to the same XML template by element and charge.
    pdb = _box(tmp_path_factory.mktemp("calcium"), peptide, request.param, " ")
    result = _openmm(pdb, "charmm36.xml", "charmm36/water.xml")
    assert result["success"], result.get("errors")
    return result


@pytest.mark.parametrize("consumer", ["restraint", "cv", "solute_heavy"])
def test_xml_calcium_does_not_enter_solute_selection(calcium, consumer):
    top = app.PDBFile(calcium["topology_pdb"]).topology
    ion, = [a for a in top.atoms() if a.element == app.element.calcium]
    spec = dict(selection_group1="resSeq 1 and not water", selection_group2="resid 1", name="d")
    if consumer == "cv":
        analysis = md.load(calcium["topology_pdb"]).topology
        assert ion.index in analysis.select(spec["selection_group1"])
        with pytest.raises(CVError, match="1 bare-ion"):
            compile_cvs([dict(spec, type="distance")], analysis)
    elif consumer == "restraint":
        restraints = [dict(spec, force_constant_kj_mol_nm2=1000, target_distance_nm=.4)]
        with pytest.raises(DistanceRestraintError, match="1 bare-ion"):
            load_distance_restraints(system=_read(calcium, "system_xml"), topology=top,
                                     distance_restraints=restraints, is_periodic=True)
    else:
        assert ion.index not in select_restraint_atoms(top, consumer)["atom_indices"]


@pytest.mark.parametrize("method,gamma,shift", [
    ("PME", 110, 32), ("Ewald", 90, 0), ("CutoffPeriodic", 90, 0), ("PME", 90, 32),
])
def test_virtual_sites_recomputed_without_minimization(tmp_path, method, gamma, shift):
    pdb = tmp_path / "water.pdb"

    def sites(i, x, y, offset):
        # A rounded pre-existing extra point, optionally in a different image.
        return _water(i, x, y, res="WAT") + (
            f"HETATM{500+i:5d} M    WAT W{i:4d}    {x+.173+offset:8.3f}{y:8.3f}"
            f"{0:8.3f}{1:6.2f}{15:6.2f}          EP  \n")

    pdb.write_text(_CELL[:47] + f"{gamma:7.2f}" + _CELL[54:]
                   + sites(1, 0, 0, 0) + sites(2, -.2, 3, shift) + sites(3, 16, 12, 0) + "END\n")
    result = build_openmm_system(
        pdb_file=str(pdb), output_dir=str(tmp_path / "topo"), forcefield_xml=["amber14/opc.xml"],
        pablo_auto_download=False, minimize=False, nonbonded_method=method,
    )
    assert result["success"], result.get("errors")
    system, state = _read(result, "system_xml"), _read(result, "state_xml")
    assert sum(system.isVirtualSite(i) for i in range(system.getNumParticles())) == 3
    context = mm.Context(system, mm.VerletIntegrator(.001), mm.Platform.getPlatformByName("Reference"))
    context.setPeriodicBoxVectors(*state.getPeriodicBoxVectors())
    context.setPositions(state.getPositions())
    context.computeVirtualSites()
    saved = state.getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    expected = context.getState(getPositions=True).getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    np.testing.assert_allclose(saved, expected, atol=1e-5)
    exported = app.PDBFile(result["topology_pdb"]).getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    np.testing.assert_allclose(exported, expected, atol=.00051)
    report = result["minimization"]
    # PME can change slightly under rigid translation on single-precision platforms.
    assert report["energy_initial_kj_mol"] == pytest.approx(report["energy_final_kj_mol"], abs=.01)
