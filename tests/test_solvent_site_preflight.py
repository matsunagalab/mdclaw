"""Regression coverage for alternate ion names, CHARMM holmium and solvent numbering."""

import io
from pathlib import Path

import pytest

try:
    import mdtraj as md
    import openmm as mm
    from openmm import app, unit
except ImportError as exc:
    pytest.skip(str(exc), allow_module_level=True)

from mdclaw import _topology_pablo
from mdclaw.amber.topology_validation import validate_loader_conservation
from mdclaw.analyze.cv import CVError, compile_cvs
from mdclaw.simulation.restraints import (
    DistanceRestraintError, resolve_centroid_groups, select_restraint_atoms,
)
from mdclaw.solvation import water
from mdclaw.structure.metal_coordination import compare_metal_sites, has_multivalent_metal
from tests.test_crystal_water_contracts import _atom
from tests.test_direct_site_conservation import _box, _build, _CHARMM, _metal
from tests.test_ion_topology_invariants import _water
from tests.test_openmm_system_server import _hydrogenated_dipeptide
from tests.test_water_xml_identity import _CELL, _openmm


pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def peptide(tmp_path_factory):
    return _hydrogenated_dipeptide(tmp_path_factory.mktemp("pep")).read_text().split("END")[0]


def test_solvent_fast_path_preserves_openmm_residue_numbers():
    # The first overflow after decimal residue 9999 is encoded as A000.
    rows = _water(9999, -8, 3) + _water(31, 14, 2.4).replace("W  31", "WA000")
    ref = app.PDBFile(io.StringIO(rows + "END\n"))
    loaded, xyz, _ = _topology_pablo._append_solvent_block(
        app.Topology(), unit.Quantity([], unit.nanometer), rows.splitlines(keepends=True))
    assert [r.id for r in ref.topology.residues()] == ["9999", "10000"]

    def status():
        return validate_loader_conservation(
            ref.topology, loaded, reference_positions=ref.positions, loaded_positions=xyz)["status"]

    assert status() == "passed"
    list(loaded.residues())[1].id = "10001"
    assert status() == "failed"


@pytest.mark.parametrize("route", ["amber", "fallback"])
@pytest.mark.parametrize("alias,selected,element,q", [("GD", "GD3", "GD", 3), ("I", "IOD", "I", -1)])
def test_only_selected_alias_needs_a_water_template(tmp_path, peptide, monkeypatch, route,
                                                    alias, selected, element, q):
    metals = _metal(alias, "A", element, abs(q)) + _metal(selected, "B", element, abs(q))
    if q < 0:
        metals = metals.replace("1+", "1-")
    pdb = tmp_path / "input.pdb"
    if route == "fallback":
        pdb.write_text(peptide + metals + "TER\nEND\n")
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
        result = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip3p",
                                         dist=13, salt=True, saltcon=0)
        assert result["success"], result.get("errors")
        assert result["ion_counts"]["anion_count" if q > 0 else "cation_count"] == abs(q)
    else:
        counter = "CL" if q > 0 else "NA"
        salt = "".join(_atom(i + 27, 102 + i, -5 - 4 * i, res=counter) for i in range(abs(q)))
        pdb.write_text(_CELL + peptide + metals + salt + "TER\n" + _water(31, 14, 2.4)
                       + _water(32, -8, 3) + "END\n")
        result = _build(pdb, "amber")
        assert result["success"], result.get("errors")
        assert result["system_net_charge_e"] == pytest.approx(0, abs=1e-6)
        assert selected in result["parameters"]["retained_ion_residue_names"]


@pytest.fixture(scope="module")
def holmium(tmp_path_factory, peptide):
    metal = _metal("HO3", " ", "HO", 3)[:78] + "  \n"
    pdb = _box(tmp_path_factory.mktemp("ho"), peptide, metal, n_cl=3)
    result = _openmm(pdb, *_CHARMM)
    assert result["success"], result.get("errors")
    exported = result["topology_pdb"]
    topology = app.PDBFile(exported).topology
    atom, = [a for a in topology.atoms() if a.element.symbol == "Ho"]
    system = mm.XmlSerializer.deserialize(Path(result["system_xml"]).read_text())
    force, = [f for f in system.getForces() if isinstance(f, mm.NonbondedForce)]
    assert force.getParticleParameters(atom.index)[0].value_in_unit(unit.elementary_charge) == 3
    return pdb, exported, topology, atom.index


@pytest.mark.parametrize("consumer", ["solute_heavy", "cv", "restraint", "coordination"])
def test_charmm_holmium_without_input_formal_charge(holmium, consumer):
    pdb, exported, topology, ion_index = holmium
    spec = dict(name="d", selection_group1="resSeq 1 and not water", selection_group2="resid 1")
    if consumer == "solute_heavy":
        assert ion_index not in select_restraint_atoms(topology, consumer)["atom_indices"]
    elif consumer == "cv":
        analysis = md.load(exported).topology
        assert ion_index in analysis.select(spec["selection_group1"])
        with pytest.raises(CVError, match="1 bare-ion"):
            compile_cvs([dict(spec, type="distance")], analysis)
    elif consumer == "restraint":
        with pytest.raises(DistanceRestraintError, match="1 bare-ion"):
            resolve_centroid_groups(topology, [spec])
    else:
        assert has_multivalent_metal(pdb)
        report = compare_metal_sites(pdb, exported)
        assert report["status"] == "compared"
        site, = report["sites"]
        assert site["waters"] == {"prepared": 1, "current": 1}
