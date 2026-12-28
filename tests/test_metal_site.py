"""A cysteine on a metal is a thiolate, and nothing used to say so.

Protonation runs on the protein alone: the split hands pdb2pqr a file with no
ion in it, so propka decides every cysteine's state without knowing a metal is
there.  Measured on RCSB 6W9C / 6WRH / 4OW0 (2026-08-22) that leaves a
four-cysteine structural zinc with one thiolate and three neutral thiols, and
across 1 ns the three neutral sulfurs move to 5-12 A while the thiolate holds
at 2.03 +/- 0.06 A.

A metal-bound histidine has the same problem twice over: propka may protonate the
nitrogen that binds, and pdb2pqr may flip the ring off the metal (2CBA, 4ZNF).
What is deliberately *not* assigned matters as much as what is: a histidine whose
binding nitrogen the deposit leaves in doubt is reported and left alone.
"""

from __future__ import annotations

from pathlib import Path

import pytest

gemmi = pytest.importorskip("gemmi")

from mdclaw.structure.metal_site import (  # noqa: E402
    detect_metal_sites,
    displaced_metal_ligands,
    find_metal_waters,
    protonation_conflicts,
    protonation_states_for_metal_sites,
    restore_metal_side_chains,
    undecided_histidines,
    write_metal_water,
)

DATA = Path(__file__).parent / "data"
METAL_SITE = DATA / "metal_site_cys4.pdb"
BPTI = DATA / "disulfide_bpti.pdb"


def assigned(sites):
    return sorted((s["chain"], s["resnum"], s["state"])
                  for s in protonation_states_for_metal_sites(sites))


def test_every_cysteine_on_the_zinc_becomes_a_thiolate():
    sites = detect_metal_sites(METAL_SITE)
    assert assigned(sites) == [("C", "189", "CYM"), ("C", "192", "CYM"),
                               ("C", "224", "CYM")]


def test_a_distant_metal_claims_nothing():
    """The fixture carries a second zinc 41 A away; it must contribute no site."""
    sites = detect_metal_sites(METAL_SITE)
    assert len(sites) == 1, [s["label"] for s in sites]
    assert sites[0]["motif"] == "ZN-Cys3"


def test_a_protein_with_no_metal_yields_nothing():
    assert detect_metal_sites(BPTI) == []
    assert protonation_states_for_metal_sites(detect_metal_sites(BPTI)) == []


def test_chain_selection_is_honoured():
    """Only the selected copy's residues may be assigned."""
    assert detect_metal_sites(METAL_SITE, select_chains=["A"]) == []
    assert assigned(detect_metal_sites(METAL_SITE, select_chains=["C"])) == [
        ("C", "189", "CYM"), ("C", "192", "CYM"), ("C", "224", "CYM")]


def atom(serial, name, resname, resnum, xyz, chain="A", element=None):
    x, y, z = xyz
    return (f"ATOM  {serial:5d} {name:^4s} {resname} {chain}{resnum:4d}    "
            f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {(element or name[0]):>2s}\n")


def his_ring(serial, resnum, zn_on, metal=(0.0, 0.0, 0.0), sign=1, resname="HIS"):
    """An idealised imidazole on the x axis with ``zn_on`` 2.1 A from the metal."""
    far = {"NE2": "ND1", "ND1": "NE2"}
    rows = {zn_on: (2.1, 0.0), "CE1": (2.9, 1.1), far.get(zn_on, "ND1"): (4.2, 0.7),
            "CG" if zn_on != "ND1" else "CD2": (4.2, -0.7),
            "CD2" if zn_on != "ND1" else "CG": (2.9, -1.1)}
    return [atom(serial + k, name, resname, resnum,
                 (metal[0] + sign * x, metal[1] + y, metal[2]))
            for k, (name, (x, y)) in enumerate(rows.items())]


@pytest.mark.parametrize("donor, state", [("NE2", "HID"), ("ND1", "HIE")])
def test_a_histidine_takes_its_proton_on_the_free_nitrogen(tmp_path, donor, state):
    path = write(tmp_path, "his.pdb", his_ring(1, 10, donor)
                 + [sg(20, "CYS", 20, -2.3, 0, 0), zinc(21, 0, 0, 0)])
    sites = detect_metal_sites(path)
    assert assigned(sites) == [("A", "10", state), ("A", "20", "CYM")]
    assert sites[0]["motif"] == "ZN-Cys1+1 other", "the motif counts ligands, not assignments"
    assert undecided_histidines(sites) == []


def test_a_ring_deposited_backwards_is_reported_and_not_assigned(tmp_path):
    """A carbon nearest the metal: the deposit itself may have the ring flipped."""
    rows = [atom(1, "CE1", "HIS", 10, (2.0, 0, 0)), atom(2, "NE2", "HIS", 10, (2.8, 1.1, 0)),
            atom(3, "ND1", "HIS", 10, (2.9, -1.1, 0)), atom(4, "CD2", "HIS", 10, (4.1, 0.7, 0)),
            atom(5, "CG", "HIS", 10, (4.1, -0.7, 0))]
    sites = detect_metal_sites(write(tmp_path, "back.pdb", rows + [
        sg(20, "CYS", 20, -2.3, 0, 0), zinc(21, 0, 0, 0)]))
    assert assigned(sites) == [("A", "20", "CYM")]
    assert "ring carbon" in sites[0]["deferred_ligands"][0]["undecided"]
    assert len(undecided_histidines(sites)) == 1


def test_a_histidine_between_two_metals_is_not_assigned(tmp_path):
    rows = his_ring(1, 10, "NE2") + [
        zinc(20, 0, 0, 0), zinc(21, 6.2, 1.2, 0, resnum=902),
        sg(22, "CYS", 20, -2.3, 0, 0), sg(23, "CYS", 30, 8.5, 1.2, 0)]
    sites = detect_metal_sites(write(tmp_path, "bridge.pdb", rows))
    assert assigned(sites) == [("A", "20", "CYM"), ("A", "30", "CYM")]
    assert all("bridges two metals" in line for line in undecided_histidines(sites))


@pytest.mark.parametrize("donor, requested, refused", [
    ("NE2", "HIP", True), ("NE2", "HIE", True), ("NE2", "HID", False),
    ("ND1", "HIP", True), ("ND1", "HID", True), ("ND1", "HIE", False)])
def test_a_requested_proton_on_the_bound_nitrogen_is_a_conflict(
        tmp_path, donor, requested, refused):
    sites = detect_metal_sites(write(tmp_path, "c.pdb", his_ring(1, 10, donor) + [
        sg(20, "CYS", 20, -2.3, 0, 0), zinc(21, 0, 0, 0)]))
    record = [{"chain": "A", "resnum": "10", "icode": "", "state": requested}]
    assert bool(protonation_conflicts(sites, record)) is refused


def test_a_flipped_side_chain_is_put_back_without_its_hydrogens(tmp_path):
    """The ring goes back on the metal; hydrogens placed for the flip are dropped."""
    reference = write(tmp_path, "ref.pdb", his_ring(1, 10, "NE2") + his_ring(11, 11, "NE2"))
    flipped = tmp_path / "flipped.pdb"
    flipped.write_text("".join(
        [atom(1, "CA", "HID", 10, (6, 0, 0)), atom(2, "HA", "HID", 10, (6, 1, 0))]
        # The other nitrogen where NE2 should be: a ring turned over.
        + his_ring(3, 10, "ND1", resname="HID")
        + [atom(9, "HD1", "HID", 10, (5, 1, 0))]
        + his_ring(11, 11, "NE2", resname="HID") + [atom(17, "HD1", "HID", 11, (5, 1, 0))]
    ) + "END\n")
    moved = restore_metal_side_chains(flipped, reference, [
        {"chain": "A", "resnum": "10", "icode": ""}, {"chain": "A", "resnum": "11", "icode": ""}])
    assert [item["resnum"] for item in moved] == ["10"], "only the residue that moved"
    rows = {(line[22:26].strip(), line[12:16].strip()): line for line in
            flipped.read_text().splitlines() if line.startswith("ATOM")}
    assert float(rows["10", "NE2"][30:38]) == 2.1
    assert ("10", "HD1") not in rows and ("10", "HA") in rows
    assert ("11", "HD1") in rows


def test_restoring_leaves_an_unmoved_file_untouched(tmp_path):
    path = write(tmp_path, "same.pdb", his_ring(1, 10, "NE2"))
    before = path.read_bytes()
    assert restore_metal_side_chains(path, path, [{"chain": "A", "resnum": "10"}]) == []
    assert restore_metal_side_chains(path, path, []) == []
    assert path.read_bytes() == before


def test_a_ligand_that_left_the_metal_is_reported(tmp_path):
    rows = his_ring(1, 10, "NE2") + [sg(20, "CYS", 20, -2.3, 0, 0)]
    sites = detect_metal_sites(write(tmp_path, "in.pdb", rows + [zinc(21, 0, 0, 0)]))
    good = write(tmp_path, "good.pdb", rows)
    assert displaced_metal_ligands(sites, [good]) == []
    bad = write(tmp_path, "bad.pdb", his_ring(1, 10, "NE2") + [sg(20, "CYS", 20, -2.6, 0, 0)])
    (item,) = displaced_metal_ligands(sites, [bad])
    assert (item["resnum"], item["input_angstrom"], item["prepared_angstrom"]) == (20, 2.3, 2.6)


def water(serial, resnum, xyz):
    return atom(serial, "O", "HOH", resnum, xyz).replace("ATOM  ", "HETATM", 1)


def water_site(tmp_path):
    path = write(tmp_path, "w.pdb", his_ring(1, 10, "NE2") + [
        sg(20, "CYS", 20, -2.3, 0, 0), zinc(21, 0, 0, 0),
        water(22, 263, (0, 0, 2.05)), water(23, 338, (0, 0, -3.2))])
    return find_metal_waters(path, detect_metal_sites(path))


def test_only_a_water_at_coordination_distance_is_metal_bound(tmp_path):
    assert [(item["resnum"], item["distance_angstrom"]) for item in water_site(tmp_path)] == [
        (263, 2.05)]


@pytest.mark.parametrize("state, resname, hydrogens", [("water", "HOH", 2), ("hydroxide", "OH", 1)])
def test_a_kept_water_gets_hydrogens_that_face_away_from_the_metal(
        tmp_path, state, resname, hydrogens):
    import math

    (record,) = water_site(tmp_path)
    out = tmp_path / "kept.pdb"
    write_metal_water(record, out, state)
    rows = [line for line in out.read_text().splitlines() if line.startswith("HETATM")]
    xyz = [[float(line[k:k + 8]) for k in (30, 38, 46)] for line in rows]
    assert {line[17:20].strip() for line in rows} == {resname}
    assert len(rows) == 1 + hydrogens
    for hydrogen in xyz[1:]:
        assert math.dist(hydrogen, xyz[0]) == pytest.approx(0.9572, abs=2e-3)
        assert math.dist(hydrogen, (0, 0, 0)) > 2.5


def test_solvation_keeps_a_metal_water_but_never_claims_a_bulk_one(tmp_path):
    from mdclaw.structure.pdb_utils import restore_solute_identity_by_prefix

    solute = [atom(k, "CA", "GLY", k, (3.8 * k, k % 2, 0)) for k in range(1, 7)]
    kept = water(7, 263, (5, 3, 0))
    source = write(tmp_path, "solute.pdb", solute + [kept])
    moved = [atom(k, "CA", "GLY", k + 50, (3.8 * k + 10, k % 2 + 10, 10)) for k in range(1, 7)]
    same = "".join(moved + [water(7, 57, (15, 13, 10)), water(8, 58, (40, 40, 40))])
    restored = restore_solute_identity_by_prefix(same, source).splitlines()
    assert restored[6][22:26].strip() == "263" and restored[7][22:26].strip() == "58"
    bulk = "".join(moved + [water(8, 58, (40, 40, 40))])
    assert restore_solute_identity_by_prefix(bulk, source) is None


def test_a_metal_bound_hydroxide_counts_as_minus_one(tmp_path):
    from mdclaw.solvation.pdb_identity import _auto_metal_ion_packmol_charge_pdb_delta

    path = write(tmp_path, "oh.pdb", [zinc(1, 0, 0, 0),
                                      atom(2, "O", " OH", 263, (0, 0, 2), chain="B"),
                                      atom(3, "HO", " OH", 263, (0, 0, 3), chain="B", element="H")])
    assert _auto_metal_ion_packmol_charge_pdb_delta(path)["charge_pdb_delta"] == 1


# --- what the guard must NOT do ---------------------------------------------
# The assignment used to fire for any metal with any single cysteine inside
# 3.5 A, and CYX -- a cysteine already holding a disulfide -- was eligible.

def write(tmp_path, name, rows):
    path = tmp_path / name
    path.write_text("".join(rows) + "END\n")
    return path


def sg(serial, resname, resnum, x, y, z, chain="A"):
    return (f"ATOM  {serial:5d}  SG  {resname} {chain}{resnum:4d}    "
            f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           S\n")


def zinc(serial, x, y, z, chain="A", resnum=901):
    return (f"HETATM{serial:5d} ZN    ZN {chain}{resnum:4d}    "
            f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          ZN\n")


def test_one_loose_cysteine_is_not_a_metal_site(tmp_path):
    """A single sulfur at 3.4 A is a contact, not a site, and is left alone."""
    path = write(tmp_path, "loose.pdb", [sg(1, "CYS", 10, 0, 0, 0), zinc(2, 3.4, 0, 0)])
    sites = detect_metal_sites(path)
    assert sites and sites[0]["established"] is False
    assert protonation_states_for_metal_sites(sites) == []


def test_two_ligands_with_one_at_coordination_distance_is_a_site(tmp_path):
    """The shape a real site has: one contact at 2.3 A, the distorted one at 3.2."""
    path = write(tmp_path, "site.pdb", [sg(1, "CYS", 10, 0, 0, 0),
                                        sg(2, "CYS", 20, 5.5, 0, 0),
                                        zinc(3, 2.3, 0, 0)])
    sites = detect_metal_sites(path)
    assert sites[0]["established"] is True
    assert assigned(sites) == [("A", "10", "CYM"), ("A", "20", "CYM")]


def test_a_disulfide_cysteine_near_a_metal_is_left_alone(tmp_path):
    """CYX already holds a bond; making it a thiolate would break it silently."""
    path = write(tmp_path, "cyx.pdb", [sg(1, "CYX", 10, 0, 0, 0),
                                       sg(2, "CYS", 20, 4.6, 0, 0),
                                       zinc(3, 2.3, 0, 0)])
    sites = detect_metal_sites(path)
    assert sites[0]["established"] is True
    assert assigned(sites) == [("A", "20", "CYM")], "only the free cysteine"


# --- a variant name must survive a round trip through HPacker ----------------
# Preparation now emits CYM at a metal site, and mutation runs on preparation's
# output.  HPacker's pipeline loses a residue whose name is a variant: measured
# on a prepared 6WRH chain, mutating S111C failed with "Protein residue missing
# after HPacker hydrogen rebuild: A:189 CYS", and renaming that file's CYM to
# CYS -- nothing else changed -- made the same mutation succeed.

def test_variants_are_canonicalised_for_hpacker_and_restored(tmp_path):
    from mdclaw.structure.mutation import (
        _canonicalise_variants_for_hpacker,
        _restore_variants,
    )

    rows = [
        "ATOM      1  N   CYM A 189      10.000  10.000  10.000  1.00  0.00           N\n",
        "ATOM      2  SG  CYM A 189      11.000  10.000  10.000  1.00  0.00           S\n",
        "ATOM      3  N   HIP A 269      20.000  10.000  10.000  1.00  0.00           N\n",
        "ATOM      4  N   ALA A 270      24.000  10.000  10.000  1.00  0.00           N\n",
        "HETATM    5 ZN    ZN A 901      12.000  11.000  10.000  1.00  0.00          ZN\n",
        "END\n",
    ]
    source = tmp_path / "in.pdb"
    source.write_text("".join(rows))
    packed = tmp_path / "packed.pdb"

    original = _canonicalise_variants_for_hpacker(source, packed)
    names = [line[17:20].strip() for line in packed.read_text().splitlines()
             if line.startswith(("ATOM", "HETATM"))]
    assert names == ["CYS", "CYS", "HIP", "ALA", "ZN"], \
        "the cysteine goes to HPacker as CYS; the histidine keeps its tautomer"
    assert list(original.values()) == ["CYM"], \
        "one entry, for the one residue whose name was changed"

    _restore_variants(packed, original)
    names = [line[17:20].strip() for line in packed.read_text().splitlines()
             if line.startswith(("ATOM", "HETATM"))]
    assert names == ["CYM", "CYM", "HIP", "ALA", "ZN"], "and come back as themselves"


def test_a_rebuilt_hydrogen_does_not_come_back_with_the_variant(tmp_path):
    """A CYM carrying HG is not a thiolate.

    HPacker's pipeline rebuilds hydrogens on the residue it was handed, so a
    CYM sent in as CYS returns with the HG that completes a thiol.  Restoring
    the name alone produced an 11-atom CYM, which the topology builder refused
    with "expected 4, restored 4, validated 0".
    """
    from mdclaw.structure.mutation import _restore_variants

    path = tmp_path / "rebuilt.pdb"
    path.write_text(
        "ATOM      1  SG  CYS A 189      11.000  10.000  10.000  1.00  0.00           S\n"
        "ATOM      2  HG  CYS A 189      11.800  10.400  10.000  1.00  0.00           H\n"
        "END\n")
    removed = _restore_variants(path, {("A", " 189", " "): "CYM"})
    kept = [line[12:16].strip() for line in path.read_text().splitlines()
            if line.startswith("ATOM")]
    assert kept == ["SG"], "the hydrogen a thiolate cannot hold is taken back"
    assert removed == {"CYM": 1}, "and the removal is reported"


def test_histidine_tautomers_are_not_canonicalised(tmp_path):
    """Canonicalising them loses which nitrogen carries the proton.

    Measured on a real chain: sending HID and HIE through under the name HIS
    brought some of them back with the other tautomer's hydrogen, and stripping
    by name then left them at 16 atoms where they went in at 17.  They pass
    through HPacker intact, so they are left alone.
    """
    from mdclaw.structure.mutation import _canonicalise_variants_for_hpacker

    source = tmp_path / "his.pdb"
    source.write_text(
        "ATOM      1  ND1 HID A  70      10.000  10.000  10.000  1.00  0.00           N\n"
        "ATOM      2  NE2 HIE A  86      20.000  10.000  10.000  1.00  0.00           N\n"
        "END\n")
    target = tmp_path / "out.pdb"
    assert _canonicalise_variants_for_hpacker(source, target) == {}
    assert source.read_text() == target.read_text()


def test_restoring_nothing_leaves_the_file_alone(tmp_path):
    path = tmp_path / "plain.pdb"
    text = "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00  0.00           N\nEND\n"
    path.write_text(text)
    from mdclaw.structure.mutation import _restore_variants
    _restore_variants(path, {})
    assert path.read_text() == text


def test_a_conect_to_a_removed_hydrogen_goes_with_it(tmp_path):
    """The packer carries CONECT across, so a record must not outlive its atom."""
    from mdclaw.structure.mutation import _restore_variants

    path = tmp_path / "conect.pdb"
    path.write_text(
        "ATOM      1  SG  CYS A 189      11.000  10.000  10.000  1.00  0.00           S\n"
        "ATOM      2  HG  CYS A 189      11.800  10.400  10.000  1.00  0.00           H\n"
        "ATOM      3  SG  CYS A 224      14.000  10.000  10.000  1.00  0.00           S\n"
        "CONECT    1    2\n"
        "CONECT    1    3\n"
        "END\n")
    _restore_variants(path, {("A", " 189", " "): "CYM"})
    text = path.read_text()
    assert "CONECT    1    2" not in text, "the record naming the removed HG is gone"
    assert "CONECT    1    3" in text, "and the one that still has both atoms stays"


def test_only_subset_variants_may_be_canonicalised():
    """ASH and GLH add a hydrogen; no amount of removing atoms puts one back."""
    from mdclaw.structure.mutation import _HPACKER_UNSAFE_VARIANTS

    assert set(_HPACKER_UNSAFE_VARIANTS) == {"CYM", "CYX"}
    for name in ("ASH", "GLH", "HIP", "HID", "HIE"):
        assert name not in _HPACKER_UNSAFE_VARIANTS, \
            f"{name} cannot be restored by removing atoms"
