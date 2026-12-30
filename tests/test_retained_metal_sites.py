"""Only the selected metal site and donor positions may determine protonation."""

import json
from pathlib import Path

import gemmi
import pytest

from mdclaw.research.inspection import inspect_molecules
from mdclaw.structure.metal_site import detect_metal_sites
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_ion_source_integrity import _assembly
from tests.test_metal_site import METAL_SITE, sg, zinc
from tests.test_water_source_identity import _job, _source


def _distinct_sites(tmp_path, fmt, protein, first, second, waters):
    """Give the two ions the same author identity in different partitions."""
    if fmt == "pdb":
        return _source(tmp_path, protein + first + "TER\n" + second + waters, ".pdb")
    other = second[:21] + "X" + second[22:]
    path = _source(tmp_path, protein + first + other + waters, ".cif")
    doc = gemmi.cif.read(str(path))
    authors = doc[0].find_values("_atom_site.auth_asym_id")
    authors[list(authors).index("X")] = first[21]
    doc.write_file(str(path))
    return path


def _ion_ids(path):
    chains = inspect_molecules(structure_file=str(path))["chains"]
    return [c["unique_id"] for c in chains if c["chain_type"] == "ion"]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("case", ["occupancy", "b_factor", "exclude_near", "exclude_far", "far_only"])
def test_protonation_follows_only_the_selected_zinc(tmp_path, fmt, case):
    # Keep the sulfur pair outside the disulfide cutoff in every comparison.
    protein = METAL_SITE.read_text().split("HETATM")[0].replace("-73.746", "-74.046")
    near = zinc(7373, -72.359, 34.497, 40.498, "C", 402)
    far = zinc(7374, -68.359, 34.497, 40.498, "C", 402)
    water = "HETATM 7375  O   HOH C 403     -66.059  34.497  40.498  1.00 23.87           O  \n"
    exclude = None
    if case.startswith("exclude"):
        path = _distinct_sites(tmp_path, fmt, protein, near, far, water)
        first, second = _ion_ids(path)
        exclude = [first if case == "exclude_near" else second]
    else:
        if case != "far_only":
            # B is the retained position in both cases.
            a_quality = "  0.30  5.00" if case == "occupancy" else "  0.70 30.00"
            near = near[:16] + "A" + near[17:54] + a_quality + near[66:]
            far = far[:16] + "B" + far[17:54] + "  0.70 15.00" + far[66:]
        else:
            near = ""
        path = _source(tmp_path, protein + near + far + water, "." + fmt)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"),
                             include_types=["protein", "ion"], cap_termini=False, exclude_ligand_ids=exclude)
    assert result["success"], result["errors"]
    atoms = Path(result["merged_pdb"]).read_text().splitlines()
    bound = case == "exclude_far"
    assert [float(line[30:38]) for line in atoms if line[17:20].strip() == "ZN"] == [
        -72.359 if bound else -68.359]
    assert result["crystal_waters"]["kept_count"] == (0 if bound else 1)
    assert {line[22:26].strip(): line[17:20] for line in atoms if line[12:16].strip() == "SG"} == dict.fromkeys(
        ["189", "192", "224"], "CYM" if bound else "CYS")
    assert len(result.get("metal_protonation_applied", [])) == (3 if bound else 0)
    assert len(result["metal_sites"]) == (1 if bound else 0)
    if case == "exclude_near":
        assert any("was dropped by the selection" in w for w in result["warnings"])


def test_discarded_sidechain_position_cannot_establish_a_site(tmp_path):
    # The split takes the A position, even if B happens to be the first row.
    other = sg(1, "CYS", 10, 0, 0, 0).replace("SG  CYS", "SG BCYS")
    chosen = sg(2, "CYS", 10, -5, 0, 0).replace("SG  CYS", "SG ACYS")
    path = _source(tmp_path, other + chosen + sg(3, "CYS", 20, 4.6, 0, 0) + zinc(4, 2.3, 0, 0), ".pdb")
    site, = detect_metal_sites(path)
    assert [ligand["resnum"] for ligand in site["ligands"]] == [20]
    assert not site["protonation_states"]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("assembly", [True, False])
def test_water_records_point_to_the_correct_metal_component(tmp_path, fmt, assembly):
    first = _atom(1, 101, 0, res="MG")
    if assembly:
        path = _assembly(tmp_path, first, fmt)
    else:
        second = _atom(2, 101, 10, res="MG")
        # Reverse the order of the water sites relative to the ion files.
        waters = _atom(3, 201, 12.4) + _atom(4, 202, 2.4)
        path = _distinct_sites(tmp_path, fmt, "", first, second, waters)
    job, node = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"])
    assert result["success"], result["errors"]
    components = result["chain_identity_map"]["components"]
    ids = [item["source_unique_id"] for item in components if item["source_chain_type"] == "ion"]
    assert len(set(ids)) == 2
    record = json.loads(Path(result["crystal_waters_file"]).read_text())
    assert record["kept"] == result["crystal_waters"]["kept"]
    assert {site["oxygen_xyz_angstrom"][0]: site["metal"].get("source_unique_id")
            for site in record["kept"]} == {2.4: ids[0], 12.4: ids[1]}
    assert all("file" not in site["metal"] for site in record["kept"])


def test_duplicated_author_chain_only_assigns_the_coordinating_copy(tmp_path):
    protein = METAL_SITE.read_text().split("HETATM")[0].replace("-73.746", "-74.046")
    shifted = "".join(line[:21] + "X" + line[22:30] + f"{float(line[30:38]) + 35:8.3f}" + line[38:]
                      for line in protein.splitlines(keepends=True) if line.startswith("ATOM"))
    path = _source(tmp_path, protein + shifted + zinc(7373, -72.359, 34.497, 40.498, "C", 402), ".cif")
    doc = gemmi.cif.read(str(path))
    authors = doc[0].find_values("_atom_site.auth_asym_id")
    for index, value in enumerate(authors):
        if value == "X":
            authors[index] = "C"
    doc.write_file(str(path))
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"),
                             include_types=["protein", "ion"], cap_termini=False)
    assert result["success"], result["errors"]
    atoms = Path(result["merged_pdb"]).read_text().splitlines()
    assert [line[17:20] for line in atoms if line[12:16].strip() == "SG"] == ["CYM"] * 3 + ["CYS"] * 3


def test_donor_insertion_codes_are_separate_sites(tmp_path):
    first = sg(1, "CYS", 10, 0, 0, 0)
    second = sg(2, "CYS", 10, 4.6, 0, 0).replace("A  10 ", "A  10A")
    path = _source(tmp_path, first + second + zinc(3, 2.3, 0, 0), ".pdb")
    site, = detect_metal_sites(path)
    assert sorted(state.get("icode", "") for state in site["protonation_states"]) == ["", "A"]


@pytest.mark.parametrize("label, icode", [("A", "B"), ("X", "")])
def test_cropping_one_copy_or_insertion_uses_its_split_identity(label, icode):
    from mdclaw.structure.prepare_complex import _drop_detections_outside_ranges

    components = [{"chain_id": "A", "residue_identity": {"residues": [{"number": 11, "icode": ""}]}},
                  {"chain_id": "X"}]
    split = {"chain_file_info": components,
             "residue_ranges": {"resolved": {"A": {"author_chain": "C", "start": 10, "end": 11}}}}
    # The split removed 11B on A and left the entire second copy X alone.
    donor = {"chain": "C", "resnum": 11 if label == "A" else 12, "resname": "CYS",
             "source_label_asym_id": label, "icode": icode}
    site = {"label": "ZN C402", "motif": "ZN-Cys2", "ligands": [donor]}
    _, retained = _drop_detections_outside_ranges({}, split, [], [site])
    assert retained == ([] if label == "A" else [site])
