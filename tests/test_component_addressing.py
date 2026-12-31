"""A selection must preserve the source component and residue of each site."""

from pathlib import Path

import pytest

from mdclaw._node import create_node, read_node
from mdclaw.structure.phosphorylation import phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_polymer_partitions import _HEADER, _assembly
from tests.test_polymer_site_identity import _copies, _prep, _residues_at_106


def _zinc_copies(tmp_path, second_label="A", second_author="A"):
    path = Path(_copies(tmp_path, "cif", "add_number"))
    # Only B (author AA) coordinates zinc. Both proteins use A in a split PDB.
    path.write_text(path.read_text().replace("Axp1", "B").replace("Axp2", second_label)
                    .replace("A1", "AA").replace("A2", second_author))
    return path


@pytest.mark.parametrize("label,author", [("A", "A"), ("A", "Z"), ("X", "A")])
def test_excluded_full_name_cannot_override_zinc_donor(tmp_path, label, author):
    path = _zinc_copies(tmp_path, label, author)
    options = {"select_chains": ["B", "Mx13"], "cap_termini": False}
    job, node, result = _prep(tmp_path, path, select_chains=options["select_chains"],
                              protonation_states={"A:106": "CYS"})
    assert result.get("code") == "invalid_protonation_state", result.get("errors")
    assert "A:106" in result["errors"][0] and result["next_action"]
    assert read_node(job, node)["status"] == "pending"
    retry = prepare_complex(job_dir=job, node_id=node, **options)
    assert retry["success"], retry["errors"]
    assert _residues_at_106(retry["merged_pdb"]) == [("A", "CYM")]
    state, = read_node(job, node)["metadata"]["protonation_states"]
    assert (state["source_label_asym_id"], state["override_origin"]) == ("B", "metal_site")


@pytest.mark.parametrize("target", ["B", "AA"])
def test_selected_full_name_still_overrides_zinc_donor(tmp_path, target):
    path = _zinc_copies(tmp_path)
    _, _, result = _prep(tmp_path, path, select_chains=["B", "Mx13"],
                          protonation_states={f"{target}:106": "CYS"})
    assert result["success"], result["errors"]
    assert _residues_at_106(result["merged_pdb"]) == [("A", "CYS")]


def test_chain_selection_cannot_make_an_ambiguous_short_name_unique(tmp_path):
    path = _copies(tmp_path, "cif", "add_number")
    job, node, result = _prep(tmp_path, path, select_chains=["Axp1", "Mx13"],
                              protonation_states={"A:106": "CYS"})
    assert result.get("code") == "invalid_protonation_state"
    assert "ambiguous" in result["errors"][0]
    assert read_node(job, node)["status"] == "pending"


def test_protonation_cannot_target_a_cropped_insertion(tmp_path):
    path = Path(_copies(tmp_path, "pdb", "short"))
    path.write_text(path.read_text().replace("CYS A 106 ", "CYS A 105A"))
    job, node, result = _prep(tmp_path, path, select_chains=["A"], residue_ranges=["A:103-105"],
                              protonation_states={"A:105:A": "CYS"})
    assert result.get("code") == "invalid_protonation_state", result.get("errors")
    assert read_node(job, node)["status"] == "pending"


def _bpti_copies(tmp_path):
    lines = (Path(__file__).parent / "data" / "disulfide_bpti.pdb").read_text().splitlines(True)
    atoms = "".join(line for line in lines if line.startswith("ATOM"))
    return _assembly(tmp_path, _HEADER + atoms, "cif", "dup")


@pytest.mark.parametrize("cropped", ["Axp", "Axp_2"])
def test_disulfide_ranges_only_crop_the_addressed_copy(tmp_path, cropped):
    job, node, result = _prep(tmp_path, _bpti_copies(tmp_path), select_chains=["Axp", "Axp_2"],
                              residue_ranges=[f"{cropped}:14-51"])
    assert result["success"], result["errors"]
    assert read_node(job, node)["status"] == "completed"
    full = "B" if cropped == "Axp" else "A"
    expected = {(full, 5, 55), ("A", 14, 38), ("A", 30, 51), ("B", 14, 38), ("B", 30, 51)}
    actual = []
    for bond in result["disulfide_bonds"]:
        left, right = bond["cys1"], bond["cys2"]
        assert left["chain"] == right["chain"]
        actual.append((left["chain"], left["resnum"], right["resnum"]))
    assert sorted(actual) == sorted(expected)
    warning, = [w for w in result["warnings"] if "Dropped the disulfide" in w]
    assert f"(source {cropped})" in warning and "A:5-A:55" in warning
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    assert [(line[21], int(line[22:26]), line[17:20]) for line in lines
            if line[12:16].strip() == "SG" and int(line[22:26]) in (5, 55)] == [
                (full, 5, "CYX"), (full, 55, "CYX")]


def test_explicit_list_must_cover_disulfides_of_the_uncropped_copy(tmp_path):
    job, node, result = _prep(tmp_path, _bpti_copies(tmp_path), select_chains=["Axp", "Axp_2"],
                              residue_ranges=["Axp_2:14-51"], disulfide_pairs=[])
    assert result.get("code") == "detected_disulfides_suppressed"
    assert read_node(job, node)["status"] == "pending"
    omitted = result["context"]["suppressed_disulfides"]
    assert len(omitted) == 5 and omitted.count("A:5-A:55") == 1


@pytest.mark.parametrize("restore", [True, False])
def test_child_ptm_metadata_keeps_the_applied_insertion_code(tmp_path, restore):
    _copies(tmp_path, "pdb", "dup", phosphorylated=True)
    path = tmp_path / "input.pdb"
    path.write_text(path.read_text().replace("SEP A 106 ", "SEP A 105A"))
    job, node, prep = _prep(tmp_path, path)
    assert prep["success"], prep["errors"]
    parent, = read_node(job, node)["metadata"]["detected_ptm_residues"]
    assert (parent["resnum"], parent["icode"]) == (105, "A")
    child = create_node(job, "prep", parent_node_ids=[node])["node_id"]
    site = {"chain": "A", "resnum": 105, "icode": "A"}
    result = phosphorylate_residues(job_dir=job, node_id=child, restore_from_detection=restore,
                                    sites=None if restore else [{**site, "target": "SEP"}])
    assert result["success"], result["errors"]
    assert result["applied_sites"] == [{**site, "target": "SEP", "source": "SER"}]
    lines = Path(result["output_path"]).read_text().splitlines()
    assert [line[17:27] for line in lines if line[12:16].strip() == "CA"
            and int(line[22:26]) == 105] == ["ALA A 105 ", "SEP A 105A"]
    assert read_node(job, child)["metadata"]["ptm_residues"] == [
        {**site, "name": "SEP", "source": "detected" if restore else "introduced"}]
