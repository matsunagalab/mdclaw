"""Canonical names must not merge adjacent waters that reuse a site number."""

import pytest
from openmm import app, unit

from mdclaw.solvation.preflight import SolutePositions
from tests.test_ion_topology_invariants import _read, _water
from tests.test_water_xml_identity import _CELL, _openmm


@pytest.mark.parametrize("first,last", [("HOH", "OPC"), ("OPC", "HOH"), ("OPC", "T5P"), ("WAT", "OPC")])
def test_same_id_water_aliases_keep_both_oxygen_sites(tmp_path, first, last):
    body = _water(101, 6, 2.4, res=first) + _water(101, 6, -2.4, res=last)
    numbered = "".join(row[:6] + f"{i:5d}" + row[11:] for i, row in enumerate(body.splitlines(True), 1))
    source = tmp_path / "box.pdb"
    original = _CELL + numbered + "END\n"
    source.write_text(original)
    with SolutePositions(source, topology=True).path() as selected:
        pdb = app.PDBFile(str(selected))
    assert pdb.topology.getNumAtoms() == 6
    assert pdb.topology.getNumBonds() == 4
    ys = [pdb.positions[a.index].value_in_unit(unit.angstrom).y for a in pdb.topology.atoms() if a.name == "O"]
    assert ys == pytest.approx([2.4, -2.4])
    result = _openmm(source, "amber14/tip3p.xml")
    assert result["success"], result.get("errors")
    assert _read(result, "system_xml").getNumParticles() == 6
    assert result["topology_validation"]["input_conservation"]["input_water_oxygens"] == 2
    assert source.read_text() == original
