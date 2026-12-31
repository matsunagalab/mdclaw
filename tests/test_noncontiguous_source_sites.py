"""Source identifiers and alternate positions must survive prep and conversion."""

from pathlib import Path

import gemmi
import pytest

from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.source_io import read_source_cif
from tests.test_crystal_water_contracts import _atom
from tests.test_site_partition_roundtrip import _alt_water, _ions, _positions, _prepare
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _source


def _prep_sites(tmp_path, content, route, suffix=".pdb"):
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + content, suffix)
    return _prep_source(tmp_path, source, route)


def _prep_source(tmp_path, source, route):
    if route in ("pdb", "cif"):
        result = generate_biological_assembly_candidates(
            structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format=route)
        source = Path(result["candidates"][0]["file_path"])
    return _prepare(tmp_path, source, override=route == "override")


def _anchor(x):
    return _atom(3, 102, x, res="MG").replace(" M 102", " A 102")


def _interleaved_cif(tmp_path, other, models=1):
    a, b = _ions(other, 14).splitlines(keepends=True)
    if other == "WAT":
        b = _alt_water("WAT", "B", 2.1, .7)
    content = a + _anchor(18) + b
    if models > 1:
        content = "".join(f"MODEL     {i+1:4d}\n{content}ENDMDL\n" for i in range(models))
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + content, ".cif")
    doc = gemmi.cif.read(str(source))
    block = doc.sole_block()
    labels = block.find_values("_atom_site.label_asym_id")
    for i, number in enumerate(block.find_values("_atom_site.auth_seq_id")):
        labels[i] = "R" if number == "101" else "S"
    block.find_values("_pdbx_struct_assembly_gen.asym_id_list")[0] = "R,S"
    doc.write_file(str(source))
    return source


@pytest.mark.parametrize("route", ["direct", "override", "cif", "pdb"])
@pytest.mark.parametrize("other", ["MG2", "ZN", "WAT"])
def test_interleaved_cif_label(tmp_path, route, other):
    result = _prep_source(tmp_path, _interleaved_cif(tmp_path, other), route)
    if other == "MG2":
        assert _positions(result) == ([14, 18, 24, 28] if route in ("pdb", "cif") else [14, 18])
    else:
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")


def test_interleaved_cif_models_and_authors(tmp_path):
    doc = gemmi.cif.read(str(_interleaved_cif(tmp_path, "MG2", models=2)))
    block = doc.sole_block()
    # In model 2 the same label denotes an independent author chain.
    block.find_values("_atom_site.auth_asym_id")[5] = "B"
    structure = read_source_cif(block, index_rows=True)
    assert [[site.atom.serial for site in model.all()] for model in structure] == [[3, 2], [4, 5, 6]]


@pytest.mark.parametrize("other", ["MG2", "ZN"])
@pytest.mark.parametrize("route", ["direct", "override", "pdb", "cif"])
def test_interleaved_ion_alternatives(tmp_path, route, other):
    a, b = _ions(other, 14).splitlines(keepends=True)
    result = _prep_sites(tmp_path, a + _anchor(18) + b, route)
    if other == "ZN":
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    else:
        assert _positions(result) == ([14, 18, 24, 28] if route in ("pdb", "cif") else [14, 18])


@pytest.mark.parametrize("route", ["direct", "override", "pdb", "cif"])
def test_intervening_author_chain_does_not_terminate_ion_site(tmp_path, route):
    # A different author chain is not a TER boundary. The assembly uses A only.
    a, b = _ions("MG2", 14).splitlines(keepends=True)
    result = _prep_sites(tmp_path, a + _anchor(18).replace(" A 102", " B 102") + b, route)
    assert _positions(result) == ([14, 24] if route in ("pdb", "cif") else [14, 18])


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("route", ["direct", "override", "pdb", "cif"])
def test_interleaved_water_alternatives(tmp_path, route, mixed):
    a = _ions("MG2", 14).splitlines(keepends=True)[0] if mixed else _alt_water("HOH", "A", -2.1, .3)
    result = _prep_sites(tmp_path, a + _anchor(18 if mixed else 13.7) + _alt_water("WAT", "B", 2.1, .7), route)
    if mixed:
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    else:
        assert result["success"], result.get("errors")
        waters = result["crystal_waters"]
        assert waters["kept_count"] == (2 if route in ("pdb", "cif") else 1)
        assert all(w["altloc"] == "B" and w["resname"] == "WAT" for w in waters["kept"])


@pytest.mark.parametrize("route", ["override", "pdb", "cif"])
@pytest.mark.parametrize("boundary, suffix", [("TER\n", ".pdb"), ("", ".cif")])
def test_interleaved_independent_ion_sites(tmp_path, route, boundary, suffix):
    # Deposited CIF has distinct label_asym_ids even though the author and number agree.
    a, b = _ions("MG2", 20).splitlines(keepends=True)
    result = _prep_sites(tmp_path, a + _anchor(17) + boundary + b, route, suffix)
    assert _positions(result) == ([13.7, 17, 20] if route == "override" else [13.7, 17, 20, 23.7, 27, 30])


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_numeric_insertion_code_distinguishes_source_waters(tmp_path, suffix):
    water = _atom(2, 10, 2.4)
    content = _atom(1, 101, 0, res="MG") + water[:26] + "6" + water[27:] + _atom(3, 106, -2.4)
    result = _prepare(tmp_path, _source(tmp_path, content, suffix))
    assert result["success"], result.get("errors")
    assert result["crystal_waters"]["kept_count"] == 2
    waters = [e for e in result["component_disposition"]["entries"] if e["classification"] == "crystal_water"]
    assert {e["component_id"] for e in waters} == {"crystal_water:W:10^6", "crystal_water:W:106"}
    assert {(e["resnum"], e["icode"]) for e in waters} == {(10, "6"), (106, "")}


@pytest.mark.parametrize("route", ["direct", "override", "cif", "pdb"])
def test_interleaved_same_water_label(tmp_path, route):
    a = _alt_water("HOH", "A", -2.1, .3).splitlines(keepends=True)[0]
    b = _alt_water("HOH", "B", 2.1, .7).splitlines(keepends=True)[0]
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + a + _anchor(13.7) + b, ".cif")
    # The fixture writer groups A and B. Interleave the other label in the CIF itself.
    lines = source.read_text().splitlines(keepends=True)
    sites = [i for i, line in enumerate(lines) if line.startswith("HETATM")]
    lines[sites[1]], lines[sites[2]] = sorted((lines[i] for i in sites[1:]), key=lambda line: "HOH" in line)
    source.write_text("".join(lines))
    result = _prep_source(tmp_path, source, route)
    assert result["success"], result.get("errors")
    kept = result["crystal_waters"]["kept"]
    assert [w["altloc"] for w in kept] == (["B", "B"] if route in ("pdb", "cif") else ["B"])
