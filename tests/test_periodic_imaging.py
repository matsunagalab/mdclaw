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
