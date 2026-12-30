"""Track changes within a residue without assigning labels to equivalent oxygens."""

import pytest

from mdclaw._node import create_node
from mdclaw.structure.metal_coordination import record_metal_coordination
from tests.test_crystal_waters import _job, _water
from tests.test_phosphorylation import _atom_line


def _compare(tmp_path, residue, names, before, after, *, current_name=None):
    def site(near, label=residue):
        return (_atom_line(1, "CA", "CA", "M", 1, 0, 0, 0, "CA")
                + "".join(_atom_line(i + 2, name, label, "A", 2, 2.4 if i in near else 5,
                                     i - 1, 0, name[0]) for i, name in enumerate(names)))
    job, prep = _job(tmp_path, site(before), x=-2.5)
    node = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    current = tmp_path / "after.pdb"
    current.write_text(site(after, current_name or residue) + _water(1, -2.5) + "END\n")
    result = {"success": True}
    record_metal_coordination(result, current, job_dir=job, node_id=node)
    assert result["success"]
    return result, result["metal_coordination"]["sites"][0]


@pytest.mark.parametrize("residue,names", [
    ("ASP", ("OD1", "OD2", "O")), ("GLU", ("OE1", "OE2", "O")),
    ("ALA", ("O", "OXT", "CA")),
])
@pytest.mark.parametrize("before,after", [({0, 1}, {0}), ({0}, {0, 1})])
def test_carboxylate_denticity_change_warns(tmp_path, residue, names, before, after):
    result, site = _compare(tmp_path, residue, names, before, after)
    assert site["changed"] and not site["donor_residues_lost"] and not site["donor_residues_gained"]
    assert site["donor_atom_changes"] == [{"residue": f"{residue} A:2",
                                           "prepared": sorted(names[i] for i in before),
                                           "current": sorted(names[i] for i in after)}]
    assert result["warning_records"][0]["code"] == "metal_site_coordination_changed"
    assert f"{residue} A:2" in result["warnings"][0]


@pytest.mark.parametrize("residue,names", [
    ("ASP", ("OD1", "OD2", "O")), ("GLU", ("OE1", "OE2", "O")),
    ("LIG", ("O1", "O2", "O3")),
])
def test_same_count_donor_replacement_warns(tmp_path, residue, names):
    result, site = _compare(tmp_path, residue, names, {0, 1}, {0, 2})
    assert site["changed"] and site["protein_oxygens"]["prepared"] == site["protein_oxygens"]["current"]
    assert names[1] in result["warnings"][0] and names[2] in result["warnings"][0]


@pytest.mark.parametrize("residue,names", [
    ("ASP", ("OD1", "OD2", "O")), ("GLU", ("OE1", "OE2", "O")),
    ("ALA", ("O", "OXT", "CA")),
])
def test_equivalent_carboxylate_labels_can_swap(tmp_path, residue, names):
    result, site = _compare(tmp_path, residue, names, {0}, {1})
    assert not site["changed"] and not result.get("warnings")


@pytest.mark.parametrize("residue,normalized,side", [("ASH", "ASP", "D"), ("GLH", "GLU", "E")])
@pytest.mark.parametrize("label,hydrogen", [("acid", False), ("normalized", True), ("mixed", False)])
def test_protonated_carboxyl_donors_are_distinct(tmp_path, residue, normalized, side, label, hydrogen):
    # Writers can retain the proton but normalize the residue name, or
    # omit hydrogens while only one structure still has the variant label.
    first = normalized if label == "normalized" else residue
    last = residue if label == "acid" else normalized
    names = [f"O{side}1", f"O{side}2", f"H{side}2" if hydrogen else "CA"]
    result, site = _compare(tmp_path, first, names, {0}, {1}, current_name=last)
    assert site["changed"] and site["donor_atom_changes"]
    assert result["warning_records"][0]["code"] == "metal_site_coordination_changed"


@pytest.mark.parametrize("residue,normalized,side", [("ASH", "ASP", "D"), ("GLH", "GLU", "E")])
def test_normalized_acid_label_keeps_same_donor(tmp_path, residue, normalized, side):
    names = [f"O{side}1", f"O{side}2", "CA"]
    result, site = _compare(tmp_path, residue, names, {0}, {0}, current_name=normalized)
    assert not site["changed"] and not result.get("warnings")
