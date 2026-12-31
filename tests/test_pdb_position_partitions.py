"""PDB site identity is independent of row adjacency and chain width."""

import pytest

from mdclaw._node import read_node
from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.solvation.preflight import SolutePositions
from mdclaw.structure import crystal_waters as cw
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_ion_topology_invariants import _water
from tests.test_water_source_identity import _job, _source


def _site(i, x, alt, occ, *, chain="A", name="MG", number=101):
    row = _atom(i, number, x, res=name, alt=alt, occ=occ)
    return row[:20] + f"{chain:>2}" + row[22:]


@pytest.mark.parametrize("chain", ["A", "AA"])
@pytest.mark.parametrize("other", ["HOH", "MG"])
def test_interleaved_water_site_uses_whole_chain(tmp_path, chain, other):
    a = _site(1, 2.4, "A", .3, chain=chain, name="HOH")
    anchor = _site(2, 0, " ", 1, chain="B", number=102)
    b = _site(3, -2.4, "B", .7, chain=chain, name=other)
    source = _source(tmp_path, a + anchor + b, ".pdb")
    job, node = _job(tmp_path, source)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"])
    if other == "MG":
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
        assert read_node(job, node)["status"] == "pending"
        assert validate_pdb_ion_identities(source)["code"] == result["code"]
    else:
        assert result["success"], result.get("errors")
        waters = result["crystal_waters"]["kept"]
        assert [(w["author_chain"], w["altloc"], w["oxygen_xyz_angstrom"][0]) for w in waters] == [
            (chain, "B", -2.4)]


def test_water_keys_and_metal_contacts_use_both_chain_characters(tmp_path):
    content = (_site(1, 0, " ", 1, chain="AA", number=102)
               + _site(2, 2.4, " ", 1, chain="AA", name="HOH")
               + _site(3, -2.4, " ", 1, chain="BA", name="HOH"))
    source = _source(tmp_path, content, ".pdb")
    assert cw.water_residue_indices(source, {("BA", "101", "")}) == [2]
    result = cw.select_crystal_waters(source, [source], mode="metal-site")
    assert {w["author_chain"] for w in result["kept"]} == {"AA", "BA"}


@pytest.mark.parametrize("labels", ["  ", " B", "A ", "AA"])
@pytest.mark.parametrize("interleaved", [False, True])
def test_duplicate_ion_refused_independently_of_row_order(tmp_path, labels, interleaved):
    a = _site(1, 13.7, labels[0], .3)
    anchor = _site(2, 23, " ", 1, chain="B", number=102)
    b = _site(3, 14, labels[1], .7)
    source = _source(tmp_path, a + (anchor + b if interleaved else b + anchor), ".pdb")
    job, node = _job(tmp_path, source)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"])
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert read_node(job, node)["status"] == "pending"
    assert validate_pdb_ion_identities(source)["code"] == result["code"]


@pytest.mark.parametrize("distinction", ["chain", "ter", "icode", "name"])
def test_independent_blank_ion_sites_stay_distinct(tmp_path, distinction):
    a = _site(1, 13.7, " ", 1)
    anchor = _site(2, 23, " ", 1, chain="B", number=102)
    b = _site(3, 18, " ", 1, chain="BA" if distinction == "chain" else "A",
              name="ZN" if distinction == "name" else "MG")
    if distinction == "ter":
        anchor += "TER\n"
    if distinction == "icode":
        b = b[:26] + "C" + b[27:]
    source = _source(tmp_path, a + anchor + b, ".pdb")
    assert validate_pdb_ion_identities(source) is None
    job, node = _job(tmp_path, source)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"])
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == 3


@pytest.mark.parametrize("alias", ["HOH", "WAT"])
@pytest.mark.parametrize("hydrogens", ["none", "labelled", "shared"])
def test_repeated_oxygen_labels_select_complete_waters_per_site(tmp_path, alias, hydrogens):
    def conformer(name, label, x, occ):
        rows = _water(1, x, 0, res=name).splitlines(keepends=True)
        if hydrogens == "none" or (hydrogens == "shared" and occ < .5):
            rows = rows[:1]
        return "".join(row[:16] + (" " if j and hydrogens == "shared" else label)
                       + row[17:54] + f"{occ:6.2f}" + row[60:] for j, row in enumerate(rows))

    content = (_atom(1, 101, 0, res="MG")
               + conformer("HOH", "A", 2.4, .6) + conformer("HOH", "B", 2.6, .4)
               + conformer(alias, "A", -2.4, .3) + conformer(alias, "B", -2.6, .7))
    source = _source(tmp_path, content, ".pdb")
    chosen = cw.select_crystal_waters(source, [source], mode="metal-site")["kept"]
    assert sorted(w["xyz"][0] for w in chosen) == [-2.6, 2.4]
    with SolutePositions(source).path() as selected:
        rows = [line for line in selected.read_text().splitlines() if line.startswith("HETATM")][1:]
        assert [float(row[30:38]) for row in rows] == (
            [2.4, -2.6] if hydrogens == "none" else [2.4, 2.986, 2.986, -2.6, -2.014, -2.014])
        assert all(row[16] == " " for row in rows)
