"""A topology builder may translate a molecule only by a whole lattice vector."""

import json
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from mdclaw._common import sha256_file
from tests.test_crystal_waters import _water
from tests.test_water_xml_identity import _openmm


@pytest.mark.parametrize("gamma", [110, 70, 90])
def test_topology_imaging_preserves_periodic_positions(tmp_path, gamma):
    cell = f"CRYST1   32.000   32.000   32.000  90.00  90.00{gamma:7.2f} P 1           1\n"
    pdb = tmp_path / "box.pdb"
    pdb.write_text(cell + _water(1, 0) + _water(2, 0, 28.07) + "END\n")
    (tmp_path / "solvation_metadata.json").write_text(json.dumps({
        "output_file": pdb.name, "output_pdb_sha256": sha256_file(pdb), "water_model": "tip3p",
        "crystal_waters": {"count": 1, "residue_indices": [0]},
        "box_dimensions": dict(box_a=32, box_b=32, box_c=32),
    }))
    result = _openmm(pdb, "amber14/tip3p.xml")
    assert result["success"], result.get("errors")

    def pdb_positions(path):
        return np.array([[float(line[i:i+8]) for i in (30, 38, 46)]
                         for line in path.read_text().splitlines() if line.startswith(("ATOM  ", "HETATM"))])

    state = ElementTree.parse(result["state_xml"])

    def vectors(path):
        return 10 * np.array([[float(v.get(k)) for k in "xyz"] for v in state.findall(path)])

    box = vectors("./PeriodicBoxVectors/*")
    xyz = vectors("./Positions/Position")
    np.testing.assert_allclose(xyz, pdb_positions(Path(result["topology_pdb"])), atol=.00051)
    # Remove the common translation. Each residual translation must be a
    # lattice vector shared by all three sites of the same molecule.
    moved = xyz - pdb_positions(pdb)
    shifts = (moved - moved[0]) @ np.linalg.inv(box)
    np.testing.assert_allclose(shifts, np.rint(shifts), atol=1e-7)
    np.testing.assert_allclose(shifts, np.repeat(shifts[::3], 3, axis=0), atol=1e-7)
    if gamma == 90:
        assert shifts[3, 1] == pytest.approx(-1)


@pytest.mark.parametrize("model,builder", [
    ("opc", "openmm"), ("tip4pew", "openmm"), ("tip5p", "openmm"), ("opc", "amber")
])
def test_water_sites_remain_at_their_parents_in_saved_state_and_pdb(tmp_path, model, builder):
    import openmm as mm
    from openmm import app, unit

    from mdclaw.amber.build_system import build_amber_system
    from tests.test_crystal_water_builds import _CELL

    # Near a half-box separation the centroid and the extra sites of one
    # molecule would choose different images if they could move independently.
    pdb = tmp_path / "solvated.pdb"
    pdb.write_text(_CELL + _water(1, 0) + _water(2, 16.1, 3) + _water(3, 16, 12) + "END\n")
    box = dict(box_a=32, box_b=32, box_c=32)
    (tmp_path / "box_dimensions.json").write_text(json.dumps(box))
    (tmp_path / "solvation_metadata.json").write_text(json.dumps({
        "output_file": pdb.name, "output_pdb_sha256": sha256_file(pdb), "water_model": model,
        "crystal_waters": {"count": 1, "residue_indices": [0]}, "box_dimensions": box,
    }))
    if builder == "openmm":
        xml = "tip5p.xml" if model == "tip5p" else f"amber14/{model}.xml"
        result = _openmm(pdb, xml)
    else:
        result = build_amber_system(pdb_file=str(pdb), output_dir=str(tmp_path / "topo"),
                                    water_model=model, pablo_auto_download=False, minimize_max_iterations=1)
    assert result["success"], result.get("errors")
    system = mm.XmlSerializer.deserialize(Path(result["system_xml"]).read_text())
    state = mm.XmlSerializer.deserialize(Path(result["state_xml"]).read_text())
    sites = [i for i in range(system.getNumParticles()) if system.isVirtualSite(i)]
    assert len(sites) == (6 if model == "tip5p" else 3)
    context = mm.Context(system, mm.VerletIntegrator(0.001), mm.Platform.getPlatformByName("Reference"))
    context.setPeriodicBoxVectors(*state.getPeriodicBoxVectors())
    context.setPositions(state.getPositions())
    saved = state.getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    context.computeVirtualSites()
    expected = context.getState(getPositions=True).getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    np.testing.assert_allclose(saved, expected, atol=1e-5)
    exported = app.PDBFile(result["topology_pdb"]).getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    np.testing.assert_allclose(exported, expected, atol=.00051)


@pytest.mark.parametrize("output", ["pdb", "coordinates"])
def test_pdb_only_imaging_keeps_extra_points_in_the_water_molecule(output):
    from io import StringIO

    from openmm import app, unit

    from mdclaw.structure.pdb_utils import render_simulation_pdb_preserving_resnames

    topology = app.Topology()
    chain = topology.addChain()
    points = []
    for x in (0, 16.1):
        residue = topology.addResidue("HOH", chain)
        o = topology.addAtom("O", app.element.oxygen, residue)
        for h in ("H1", "H2"):
            topology.addBond(o, topology.addAtom(h, app.element.hydrogen, residue))
        topology.addAtom("M", None, residue)
        points.extend([[x, 0, 0], [x + .586, .757, 0], [x + .586, -.757, 0], [x + .17, 0, 0]])
    topology.setUnitCellDimensions(np.full(3, 32) * unit.angstrom)
    if output == "pdb":
        pdb = render_simulation_pdb_preserving_resnames(
            topology, np.array(points) * unit.angstrom, None, image=True)
        xyz = app.PDBFile(StringIO(pdb)).getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    else:
        from mdclaw.structure.imaging import center_solute_and_wrap_solvent

        xyz = 10 * center_solute_and_wrap_solvent(topology, np.array(points) / 10, [3.2] * 3)
    np.testing.assert_allclose(xyz[3::4, 0] - xyz[::4, 0], .17, atol=.001)
