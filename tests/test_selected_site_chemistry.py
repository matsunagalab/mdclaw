"""Ion identity and alternate positions must agree across selection and chemistry."""
from pathlib import Path

import pytest

from mdclaw.research.inspection import inspect_molecules
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_metal_site import METAL_SITE, zinc
from tests.test_retained_metal_sites import _distinct_sites, _ion_ids
from tests.test_water_source_identity import _source


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("choice", ["altloc", "exclude", "far_only", "near_only"])
def test_only_retained_zinc_can_suppress_a_disulfide(tmp_path, choice, fmt):
    # SG192 and SG224 are 2.15 A apart. Only the near Zn bridges the pair.
    protein = METAL_SITE.read_text().split("HETATM")[0].replace("-73.746", "-72.646")
    near = zinc(7373, -72.359, 34.497, 40.498, "C", 402)
    far = zinc(7374, -68.359, 34.497, 40.498, "C", 402)
    water = "HETATM 7375  O   HOH C 403     -66.059  34.497  40.498  1.00 23.87           O  \n"
    exclude = None
    if choice == "exclude":
        path = _distinct_sites(tmp_path, fmt, protein, near, far, water)
        exclude = _ion_ids(path)[:1]
    else:
        if choice == "altloc":
            near = near[:16] + "A" + near[17:54] + "  0.30" + near[60:]
            far = far[:16] + "B" + far[17:54] + "  0.70" + far[60:]
        elif choice == "far_only":
            near = ""
        else:
            far = ""
        path = _source(tmp_path, protein + near + far + water, "." + fmt)
    args = dict(structure_file=str(path), include_types=["protein", "ion"],
                cap_termini=False, exclude_ligand_ids=exclude)
    result = prepare_complex(output_dir=str(tmp_path / "out"), **args)
    assert result["success"], result.get("errors")
    bonded = choice != "near_only"
    assert len(result["disulfide_bonds"]) == result["crystal_waters"]["kept_count"] == int(bonded)
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    assert [line[17:20] for line in lines if line[12:16].strip() == "SG"] == (
        ["CYS", "CYX", "CYX"] if bonded else ["CYM"] * 3)
    if bonded:
        declared = prepare_complex(output_dir=str(tmp_path / "declared"), disulfide_pairs=[], **args)
        assert declared.get("code") == "detected_disulfides_suppressed"


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("name", ["MG2", "ZN2", "FE3", "CU2", "ND3", "MG"])
def test_monatomic_aliases_are_selected_with_ions(tmp_path, name, fmt):
    element = name[:2]
    charge = "3+" if element in {"FE", "ND"} else "2+"
    metal = _atom(1, 101, 0, res=element).replace(f"{element:>3} M", f"{name:>3} M")[:78] + charge + "\n"
    content = metal + _atom(2, 201, 2.4) + _atom(3, 102, 20, res="NA")
    path = _source(tmp_path, content, "." + fmt)
    chains = inspect_molecules(structure_file=str(path))["chains"]
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"),
                             include_types=["protein", "ion"])
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == 2
    assert {c["unique_id"] for c in chains if c["chain_type"] == "ion"} == {f"M:{name}:101", "M:NA:102"}
    assert result["crystal_waters"]["kept_count"] == 1


def test_molecular_alias_does_not_turn_into_a_metal(tmp_path):
    molecule = ("HETATM    1  C   CO2 M 101       0.000   0.000   0.000  1.00 15.00           C  \n"
                "HETATM    2  O1  CO2 M 101      -1.140   0.000   0.000  1.00 15.00           O  \n"
                "HETATM    3  O2  CO2 M 101       1.140   0.000   0.000  1.00 15.00           O  \n")
    path = _source(tmp_path, molecule, ".pdb")
    chain, = inspect_molecules(structure_file=str(path))["chains"]
    assert chain["chain_type"] == "ligand"
