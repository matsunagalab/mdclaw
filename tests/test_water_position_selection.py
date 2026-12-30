"""Site identity, preference cycles and strict distance cutoffs in water selection."""

import gemmi
import numpy as np
import pytest

from mdclaw.structure import crystal_waters as cw
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom, _site


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("second_x,labels", [(9.9, "  "), (-2.4, "  "), (-2.4, "AB")],
                         ids=["one-in-shell", "both-in-shell", "different-altlocs"])
def test_separate_water_sites_can_share_an_author_number(tmp_path, fmt, second_x, labels):
    # Different physical sites even if the oxygens happen to use different altlocs.
    pdb, cif = _site(tmp_path, _atom(2, 1, 2.4, alt=labels[0]) + _atom(4, 2, second_x, alt=labels[1]))
    if fmt == "pdb":
        src = pdb
        src.write_text(_atom(1, 101, 0, res="ZN") + _atom(2, 1, 2.4, alt=labels[0])
                       + "TER       3      HOH W   1\n" + _atom(4, 1, second_x, alt=labels[1]) + "END\n")
    else:
        src = cif
        doc = gemmi.cif.read(str(cif))
        block = doc.sole_block()
        block.find_loop("_struct_asym.id").get_loop().add_row(["Wyw", "water"])
        block.find_values("_atom_site.label_asym_id")[2] = "Wyw"
        block.find_values("_atom_site.auth_seq_id")[2] = "1"
        doc.write_file(str(cif))
    result = prepare_complex(structure_file=str(src), output_dir=str(tmp_path / "out"),
                             include_types=["ion"], process_proteins=False, process_ligands=False)
    assert result["success"], result["errors"]
    summary = result["crystal_waters"]
    assert summary["found_in_input"] == 2
    record = cw.prepared_water_record(result["merged_pdb"], None, None, require_record=True)
    kept = record["kept"]
    assert [w["oxygen_xyz_angstrom"][0] for w in kept] == ([2.4, -2.4] if second_x < 0 else [2.4])
    assert all((w["author_chain"], w["resnum"]) == ("W", 1) for w in kept)
    assert [w["source_water_index"] for w in kept] == list(range(len(kept)))
    assert len({cw.source_water_id(w) for w in kept}) == len(kept)
    assert len(cw.recorded_water_keys(record)) == len(kept)
    assert len(record["not_selected_ids"]) == 2 - len(kept)


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
def test_repeated_oxygen_label_starts_another_set_of_alternatives(tmp_path, fmt):
    pdb, cif = _site(tmp_path, _atom(2, 1, 2.4, alt="A", occ=.6) + _atom(3, 1, 2.6, alt="B", occ=.4)
                     + _atom(4, 1, -2.4, alt="A", occ=.3) + _atom(5, 1, -2.6, alt="B", occ=.7))
    result = cw.select_crystal_waters(pdb if fmt == "pdb" else cif, [pdb], mode="metal-site")
    assert result["found"] == 2
    assert [(w["altloc"], w["xyz"][0]) for w in result["kept"]] == [("B", -2.6), ("A", 2.4)]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
def test_preference_cycle_does_not_force_a_lower_occupancy_altloc_elsewhere(tmp_path, fmt):
    # 1A outranks 1B by occupancy, 1B outranks 2 by occupancy, 2 outranks
    # 1A by metal contact. Water 3A clashes only with 2. Once 1B wins the
    # cycle, 3A is free to win over 3B despite 3B having a metal contact.
    pdb, cif = _site(tmp_path, _atom(2, 1, 3.5, 1.4, alt="A", occ=.60)
                     + _atom(3, 1, 2.4, alt="B", occ=.40) + _atom(4, 2, 3, occ=.20)
                     + _atom(5, 3, 3.7, -1.9, alt="A", occ=.51)
                     + _atom(6, 3, 2.25, -2.26, alt="B", occ=.49))
    result = cw.select_crystal_waters(pdb if fmt == "pdb" else cif, [pdb], mode="all")
    assert [(w["resnum"], w["altloc"]) for w in result["kept"]] == [(1, "B"), (3, "A")]
    assert [w["resnum"] for w in result["dropped"]] == [2]


def test_translation_preserves_water_overlap_at_the_cutoff(tmp_path):
    src = tmp_path / "site.pdb"
    for origin in (0, 10, 20, 100):
        for distance, expected in ((2.199, 1), (2.200, 2), (2.201, 2)):
            src.write_text(_atom(1, 101, origin, res="ZN") + _atom(2, 1, origin + 1.1, 2.4)
                           + _atom(3, 2, origin + 1.1 - distance, 2.4) + "END\n")
            selected = cw.select_crystal_waters(src, [src], mode="metal-site")
            assert len(selected["kept"]) == expected, (origin, distance)


@pytest.mark.parametrize("role,origin,cutoff", [("heavy", .003, 2.2), ("hydrogen", .551, 1.2),
                                               ("ion", .502, 1.5)])
def test_strict_solute_clash_boundary_on_the_pdb_grid(role, origin, cutoff):
    points = {key: np.empty((0, 3)) for key in ("heavy", "hydrogen", "ion")}
    points[role] = np.array([[origin, 0, 0]])
    xyz = np.array([round(origin + cutoff, 3), 0, 0])
    assert cw._clash(xyz, **points) is None
    assert cw._clash(xyz - [.001, 0, 0], **points) is not None
