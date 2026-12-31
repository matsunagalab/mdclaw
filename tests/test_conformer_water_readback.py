"""Selected water sites stay separate when a box reader ignores altlocs."""

import pytest
from openmm import app

from mdclaw.amber.content_detection import detect_water_type
from mdclaw.solvation.preflight import SolutePositions
from mdclaw.structure.crystal_waters import select_crystal_waters
from tests.test_pdb_position_partitions import _site
from tests.test_site_partition_roundtrip import _alt_water
from tests.test_water_source_identity import _source


@pytest.mark.parametrize("alias", ["HOH", "WAT"])
def test_repeated_water_sites_survive_loading(tmp_path, alias):
    content = (_alt_water("HOH", "A", 2.4, .6) + _alt_water("HOH", "B", 2.6, .4)
               + _alt_water(alias, "A", -2.4, .3) + _alt_water(alias, "B", -2.6, .7))
    source = _source(tmp_path, content, ".pdb")
    with SolutePositions(source).path() as chosen:
        top = app.PDBFile(str(chosen)).topology
        assert [len(list(res.atoms())) for res in top.residues()] == [3, 3]
    assert detect_water_type(source)["water_count"] == 2
    assert detect_water_type(source)["detected_type"] == "tip3p"


@pytest.mark.parametrize("case", ["repeated", "ter", "distinct"])
def test_blank_oxygen_starts_a_separate_water(tmp_path, case):
    first = _alt_water("HOH", " ", 2.4, 1)
    second = _alt_water("HOH", " ", -2.4, 1)
    if case == "ter":
        first += "TER\n"
    if case == "distinct":
        second = second.replace(" A 101", " A 102")
    source = _source(tmp_path, first + second, ".pdb")
    assert detect_water_type(source)["water_count"] == 2
    with SolutePositions(source).path() as chosen:
        if case != "repeated":
            assert chosen == source
        top = app.PDBFile(str(chosen)).topology
        assert [len(list(res.atoms())) for res in top.residues()] == [3, 3]


@pytest.mark.parametrize("alias", ["HOH", "WAT"])
@pytest.mark.parametrize("by_atom", [False, True])
def test_site_order_survives_residue_and_atom_grouping(tmp_path, alias, by_atom):
    from openmm.unit import angstrom

    records = [_alt_water(*args).splitlines(keepends=True) for args in [
        ("HOH", "A", 2.4, .2), (alias, "B", 2.6, .8),
        ("HOH", "A", -2.4, .7), (alias, "B", -2.6, .3),
    ]]
    lines = [row for group in (zip(*records) if by_atom else records) for row in group]
    metal = _site(1, 13.7, " ", 1, number=102)
    content = metal + "".join(row[:6] + f"{i:5}" + row[11:] for i, row in enumerate(lines, 2))
    source = _source(tmp_path, content, ".pdb")
    result = select_crystal_waters(source, [source], mode="metal-site")
    assert result["found"] == 2
    assert sorted(w["xyz"][1] for w in result["kept"]) == [-2.4, 2.6]
    with SolutePositions(source).path() as chosen:
        pdb = app.PDBFile(str(chosen))
        waters = [r for r in pdb.topology.residues() if r.name == "HOH"]
        assert len(waters) == 2
        for water, y in zip(waters, [2.6, -2.4]):
            atoms = {a.name: pdb.positions[a.index].value_in_unit(angstrom)[1] for a in water.atoms()}
            assert atoms == pytest.approx({"O": y, "H1": y + .757, "H2": y - .757})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_nonadjacent_blank_waters_follow_their_oxygen(tmp_path, reverse, alias):
    from math import dist

    from openmm.unit import angstrom

    from tests.test_ion_topology_invariants import _read
    from tests.test_openmm_system_server import _hydrogenated_dipeptide
    from tests.test_water_xml_identity import _CELL, _openmm

    peptide = _hydrogenated_dipeptide(tmp_path).read_text().split("END")[0]
    a, b, c = [_alt_water("HOH", " ", y, 1).splitlines(keepends=True) for y in (2.4, 8.4, -2.4)]
    b = [r.replace("A 101", "A 102") for r in b]
    if alias:
        c = [row.replace(" H1 ", " 1H ").replace(" H2 ", " 2H ") for row in c]
    rows = [a[0], *(c if reverse else a)[1:], *b, c[0], *(a if reverse else c)[1:]]
    body = "".join(row[:6] + f"{i:5d}" + row[11:] for i, row in enumerate(rows, 40))
    source = _source(tmp_path, _CELL + peptide + "TER\n" + body, ".pdb")
    result = _openmm(source, "amber14-all.xml", "amber14/tip3p.xml")
    assert result["success"], result.get("errors")
    xyz = _read(result, "state_xml").getPositions(asNumpy=True).value_in_unit(angstrom)
    top = app.PDBFile(result["topology_pdb"]).topology
    waters = [{a.name: xyz[a.index] for a in res.atoms()} for res in top.residues() if res.name == "HOH"]
    assert [w["O"][1] - waters[0]["O"][1] for w in waters] == pytest.approx([0, 6, -4.8])
    assert all(set(w) in ({"O", "H1", "H2"}, {"O", "1H", "2H"}) for w in waters)
    lengths = [dist(w["O"], atom) for w in waters for name, atom in w.items() if name != "O"]
    assert lengths == pytest.approx([.9573] * 6, abs=.001)


@pytest.mark.parametrize("separator", ["", "TER\n", "ENDMDL\nMODEL        2\n"])
def test_nonadjacent_blank_water_validation_respects_partitions(tmp_path, separator):
    from mdclaw.amber.content_detection import validate_pdb_ion_identities
    from mdclaw.structure.source_io import water_selection_needed

    first = _alt_water("HOH", " ", 2.4, 1)
    other = _alt_water("HOH", " ", 8.4, 1).replace("A 101", "A 102")
    source = _source(tmp_path, first + other + separator + first, ".pdb")
    refusal = validate_pdb_ion_identities(source)
    if separator:
        assert refusal is None
        assert not water_selection_needed(source.read_text().splitlines())
    else:
        assert refusal and refusal["code"] == "invalid_parameter_value"
