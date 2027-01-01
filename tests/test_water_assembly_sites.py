"""A new PDB partition must start before all alternatives of a water site."""

from pathlib import Path

import pytest

from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _source


@pytest.mark.parametrize("alias", ["SOL", "OPC", "WAT"])
@pytest.mark.parametrize("output", ["pdb", "cif"])
def test_assembly_water_alternatives_after_an_unlabelled_alias(tmp_path, alias, output):
    # The blank oxygen is independent. A and B share a site, although B
    # reuses the earlier name. All three are 2.4 A from Mg and do not clash.
    header = BIOMT_PDB.split("ATOM  ")[0]
    metal = _atom(1, 101, 0, res="MG").replace(" M 101", " A 101")
    waters = (_atom(2, 201, 0, 2.4).replace("HOH", alias)
              + _atom(3, 201, -2.4, alt="A", occ=.25)
              + _atom(4, 201, 2.4, alt="B", occ=.75).replace("HOH", alias))
    source = _source(tmp_path, header + metal + waters.replace(" W 201", " A 201"), ".pdb")
    copies = generate_biological_assembly_candidates(
        structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format=output)
    candidate = Path(copies["candidates"][0]["file_path"])
    result = prepare_complex(structure_file=str(candidate), output_dir=str(tmp_path / "prep"), include_types=["ion"])
    assert result["success"], result.get("errors")
    record = result["crystal_waters"]
    assert record["found_in_input"] == record["kept_count"] == 4
    assert sorted((w["altloc"], w["oxygen_xyz_angstrom"]) for w in record["kept"]) == [
        ("", [0, 2.4, 0]), ("", [10, 2.4, 0]), ("B", [2.4, 0, 0]), ("B", [12.4, 0, 0]),
    ]
