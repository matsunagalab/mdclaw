"""Solvent identity is independent of same-named, separately deposited ligands."""

from itertools import product

import pytest
from openmm import app, unit

from mdclaw.amber.content_detection import detect_water_type
from mdclaw.solvation.preflight import topology_positions
from tests.test_site_partition_roundtrip import _alt_water
from tests.test_water_xml_identity import _CELL


def _collision(tmp_path, name, label, reverse, boundary, broken=False):
    water = _alt_water(name, "A" if label else " ", 6., .2)
    if broken:
        water = water.replace("   6.757", "  16.757")
    copies = [water, _alt_water(name, "B" if label else " ", 9., .8)]
    ligand = (f"HETATM    1 C1   {name} A 101       8.000   2.000   5.000  1.00 15.00           C  \n"
              f"HETATM    2 O1   {name} A 101       8.000   2.000   6.300  1.00 15.00           O  \n")
    spacer = _alt_water("HOH", " ", 0., 1.).replace(" A 101", " A 102")
    body = ligand + boundary + spacer + "".join(reversed(copies) if reverse else copies)
    rows = [r[:6] + f"{i:5d}" + r[11:] if r.startswith("HETATM") else r
            for i, r in enumerate(body.splitlines(True), 1)]
    path = tmp_path / "box.pdb"
    path.write_text(_CELL + "".join(rows) + "END\n")
    return path


@pytest.mark.parametrize("name,label,reverse,boundary", list(product(
    ("OPC", "T5P"), (False, True), (False, True), ("", "TER\n"))))
def test_independent_alias_sites_survive_projection(tmp_path, name, label, reverse, boundary):
    path = _collision(tmp_path, name, label, reverse, boundary)
    original = path.read_bytes()
    expected = [0., 9.] if label else [0., *([9., 6.] if reverse else [6., 9.])]
    solute, refusal = topology_positions(path)
    assert not refusal
    with solute.path() as selected:
        pdb = app.PDBFile(str(selected))
    ys = [pdb.positions[a.index].value_in_unit(unit.angstrom).y
          for a in pdb.topology.atoms() if a.name == "O"]
    assert ys == pytest.approx(expected)
    assert pdb.topology.getNumAtoms() == 2 + 3 * len(expected)
    detection = detect_water_type(path)
    assert detection["water_count"] == len(expected)
    assert detection["detected_type"] == "tip3p"
    assert path.read_bytes() == original


@pytest.mark.parametrize("name,reverse", list(product(("OPC", "T5P"), (False, True))))
def test_ligand_cannot_hide_invalid_companion(tmp_path, name, reverse):
    path = _collision(tmp_path, name, True, reverse, "", broken=True)
    solute, refusal = topology_positions(path)
    assert solute is None and refusal["code"] == "invalid_parameter_value"


def test_mixed_sizes_cannot_select_a_model_by_averaging(tmp_path):
    water = _alt_water("HOH", " ", 6., 1.)
    extra = water.splitlines(True)[0].replace(" O    HOH", " M    HOH").replace(" O  \n", "    \n")
    path = tmp_path / "mixed.pdb"
    path.write_text(_CELL + water + extra + water.replace(" A 101", " A 102") + "END\n")
    result = detect_water_type(path)
    assert result["max_atoms_per_water"] == 4
    assert result["detected_type"] == "unknown"


@pytest.mark.parametrize("change", ["omit", "move", "chain", "number"])
def test_two_readers_cannot_agree_away_a_water(tmp_path, monkeypatch, change):
    from mdclaw import _topology_pablo
    from tests.test_water_xml_identity import _openmm

    source = tmp_path / "waters.pdb"
    original = _CELL + _alt_water("OPC", " ", 6., 1.) + _alt_water("OPC", " ", 9., 1.) + "END\n"
    source.write_text(original)
    load = _topology_pablo.load_topology

    def disturb(selected, **kwargs):
        assert selected != source
        data = selected.read_text()
        if change == "omit":
            data = data.split("TER")[0] + "END\n"
        else:
            old, new = {"move": ("   9.000", "  10.000"), "chain": (" A 101", " B 101"),
                        "number": (" A 101", " A 102")}[change]
            assert old in data
            data = data.replace(old, new)
        selected.write_text(data)
        return load(selected, **kwargs)

    monkeypatch.setattr(_topology_pablo, "load_topology", disturb)
    result = _openmm(source, "amber14/tip3p.xml")
    assert result.get("code") == "topology_validation_failed"
    report = result["topology_validation"]["input_conservation"]
    assert report["input_water_oxygens"] == 2 and not report["water_oxygen_sites_preserved"]
    assert source.read_text() == original


@pytest.mark.parametrize("reverse", [False, True])
def test_alternative_cannot_join_the_ligand_at_its_new_position(tmp_path, reverse):
    source = _collision(tmp_path, "OPC", True, False, "")
    rows = source.read_text().splitlines(True)
    ligand = "".join(rows[1:3])
    minority = _alt_water("HOH", "A", 6., .2)
    majority = _alt_water("OPC", "B", 9., .8)
    parts = [ligand, minority, majority]
    source.write_text(_CELL + "".join(reversed(parts) if reverse else parts) + "END\n")
    solute, refusal = topology_positions(source)
    assert not refusal
    with solute.path() as selected:
        pdb = app.PDBFile(str(selected))
    assert sorted(r.name for r in pdb.topology.residues()) == ["HOH", "OPC"]
    assert detect_water_type(source)["water_count"] == 1
    assert [pdb.positions[a.index].value_in_unit(unit.angstrom).y
            for a in pdb.topology.atoms() if a.name == "O"] == pytest.approx([9.])


def test_first_model_supplies_the_loaded_water_inventory(tmp_path):
    from tests.test_water_xml_identity import _openmm

    source = tmp_path / "models.pdb"
    source.write_text(_CELL + "".join(
        f"MODEL     {i:4d}\n" + _alt_water("HOH", " ", y, 1.) + "ENDMDL\n"
        for i, y in enumerate((1., 6.), 1)) + "END\n")
    result = _openmm(source, "amber14/tip3p.xml")
    assert result["success"], result.get("errors")
    assert result["topology_validation"]["input_conservation"]["input_water_oxygens"] == 1


@pytest.mark.parametrize("hydrogens_first", [True, False])
def test_water_companions_separated_by_an_independent_site(tmp_path, hydrogens_first):
    rows = _alt_water("OPC", " ", 6., 1.).splitlines(True)
    source = tmp_path / "separated.pdb"
    parts = [rows[0], _alt_water("HOH", " ", 9., 1.).replace(" A 101", " A 102"), "".join(rows[1:])]
    source.write_text(_CELL + "".join(reversed(parts) if hydrogens_first else parts) + "END\n")
    solute, refusal = topology_positions(source)
    assert not refusal
    with solute.path() as selected:
        oxygens = [float(r[38:46]) for r in selected.read_text().splitlines()
                   if r.startswith("HETATM") and r[12:16].strip() == "O"]
    assert oxygens == ([9., 6.] if hydrogens_first else [6., 9.])
    assert detect_water_type(source)["detected_type"] == "tip3p"


def test_unseparated_ligand_and_labelled_water_are_ambiguous(tmp_path):
    source = _collision(tmp_path, "OPC", True, False, "", broken=True)
    lines = source.read_text().splitlines(True)
    source.write_text("".join(lines[:3] + lines[6:9] + lines[3:6] + lines[9:]))
    _, refusal = topology_positions(source)
    assert refusal and refusal["code"] == "invalid_parameter_value"


def test_ligand_solo_oxygen_alternatives_are_not_water(tmp_path):
    source = tmp_path / "ligand.pdb"
    source.write_text(
        _CELL + "HETATM    1 C1   OPC A 101       8.000   2.000   5.000  1.00 15.00           C  \n"
        "HETATM    2 O1  AOPC A 101       8.000   2.000   6.300  0.80 15.00           O  \n"
        "HETATM    3 O1  BOPC A 101       8.000   2.000   6.400  0.20 15.00           O  \n"
        "CONECT    1    2\nCONECT    2    1\nEND\n")
    solute, refusal = topology_positions(source)
    assert solute is not None and not refusal
    assert not detect_water_type(source)["has_waters"]


@pytest.mark.parametrize("field", ["-001", "  -1", "+001", "0001", "A000", "A001"])
def test_pdb_number_encoding_keeps_water_identity(tmp_path, field):
    from tests.test_water_xml_identity import _openmm

    source = tmp_path / "number.pdb"
    source.write_text(_CELL + _alt_water("HOH", " ", 6., 1.).replace(" A 101", f" A{field}") + "END\n")
    result = _openmm(source, "amber14/tip3p.xml")
    assert result["success"], result.get("errors")
    assert result["topology_validation"]["input_conservation"]["water_oxygen_sites_preserved"]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("isotope", ["H", "D"])
def test_join_requires_compatible_companions(tmp_path, reverse, isotope):
    rows = _alt_water("HOH", " ", 6., 1.).splitlines(True)
    rows[1] = rows[1].replace("   6.757", "  16.757")
    parts = [rows[0], _alt_water("HOH", " ", 9., 1.).replace(" A 101", " A 102"),
             "".join(row[:76] + isotope.rjust(2) + row[78:] for row in rows[1:])]
    source = tmp_path / "separate.pdb"
    source.write_text(_CELL + "".join(reversed(parts) if reverse else parts) + "END\n")
    _, refusal = topology_positions(source)
    assert refusal and "incompatible" in str(refusal)
