"""Exclusive sites and independent copies must survive file conversions."""

from pathlib import Path

import pytest

from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.solvation.preflight import SolutePositions
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_ion_topology_invariants import _water
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _job, _source


def _ions(other, x):
    def record(i, name, px):
        symbol = name[:2]
        return (f"HETATM{i+1:5d} {symbol:<4}{'AB'[i]}{name:>3} A 101    "
                f"{px:8.3f}{0:8.3f}{0:8.3f}{(.3, .7)[i]:6.2f}{15:6.2f}          {symbol:>2}2+\n")

    return record(0, "MG", 13.7) + record(1, other, x)


def _prepare(tmp_path, source, *, override=False):
    job, node = _job(tmp_path, source)
    return prepare_complex(job_dir=job, node_id=node, include_types=["ion"],
                           **({"structure_file": str(source)} if override else {}))


def _positions(result):
    assert result["success"], result.get("errors")
    return sorted(float(row[30:38]) for row in Path(result["merged_pdb"]).read_text().splitlines()
                  if row.startswith("HETATM"))


@pytest.mark.parametrize("other", ["MG2", "ZN"])
@pytest.mark.parametrize("route", ["override", "cif", "pdb"])
def test_one_pdb_site_stays_exclusive_per_copy(tmp_path, route, other):
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + _ions(other, 14), ".pdb")
    if route != "override":
        result = generate_biological_assembly_candidates(
            structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format=route)
        source = Path(result["candidates"][0]["file_path"])
    result = _prepare(tmp_path, source, override=route == "override")
    if other == "ZN":
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    else:
        assert _positions(result) == ([14] if route == "override" else [14, 24])


@pytest.mark.parametrize("other", ["MG2", "ZN"])
@pytest.mark.parametrize("output", ["pdb", "cif"])
def test_independent_cif_sites_survive_assembly(tmp_path, other, output):
    # Separate label_asym_ids, even though author chain and residue numbers coincide.
    source = _source(tmp_path, BIOMT_PDB.split("ATOM  ")[0] + _ions(other, 19), ".cif")
    result = generate_biological_assembly_candidates(
        structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format=output)
    assert _positions(_prepare(tmp_path, Path(result["candidates"][0]["file_path"]))) == [13.7, 19, 23.7, 29]


def _alt_water(name, alt, y, occ):
    return "".join(line[:16] + alt + line[17:21] + "A" + line[22:54] + f"{occ:6.2f}" + line[60:]
                   for line in _water(101, 13.7, y, res=name).splitlines(keepends=True))


@pytest.mark.parametrize("boundary", ["", "TER\n"])
def test_ion_water_conflict_requires_choice(tmp_path, boundary):
    ion = _ions("MG2", 14).splitlines(keepends=True)[0]
    source = _source(tmp_path, ion + boundary + _alt_water("HOH", "B", .3, .7), ".pdb")
    refusal = validate_pdb_ion_identities(source)
    if boundary:
        assert refusal is None
    else:
        assert refusal and refusal["code"] == "unsupported_ion_for_water_model"
        assert "altloc" in refusal["next_action"]


@pytest.mark.parametrize("boundary", ["", "TER\n"])
def test_water_aliases_share_one_conformer_per_partition(tmp_path, boundary):
    source = _source(tmp_path, _alt_water("HOH", "A", 0, .3) + boundary + _alt_water("WAT", "B", .3, .7), ".pdb")
    assert validate_pdb_ion_identities(source) is None
    with SolutePositions(source).path() as selected:
        rows = [row for row in selected.read_text().splitlines() if row.startswith("HETATM")]
        assert [row[16:20] for row in rows] == ([" HOH"] * 3 if boundary else []) + [" WAT"] * 3


def test_hydrogen_alternates_do_not_merge_independent_water_oxygens(tmp_path):
    def shared_oxygen(name, y):
        a = _alt_water(name, "A", y, .3).splitlines(keepends=True)
        b = _alt_water(name, "B", y, .7).splitlines(keepends=True)
        return a[0][:16] + " " + a[0][17:] + "".join(a[1:] + b[1:])

    source = _source(tmp_path, shared_oxygen("HOH", 0) + shared_oxygen("WAT", 5), ".pdb")
    with SolutePositions(source).path() as selected:
        records = [row for row in selected.read_text().splitlines() if row.startswith("HETATM")]
        assert [row[16:20] for row in records] == [" HOH"] * 3 + [" WAT"] * 3


@pytest.mark.parametrize("route", ["direct", "override", "pdb", "cif"])
@pytest.mark.parametrize("insert", [False, True])
def test_unrelated_chain_cannot_join_positions_across_blank_oxygen(tmp_path, route, insert):
    from tests.test_pdb_position_partitions import _site

    header = BIOMT_PDB.split("ATOM  ")[0]
    ion = _site(1, 11.9, " ", 1, number=102)
    waters = [_alt_water("HOH", "A", 2.4, .8), _alt_water("WAT", " ", 0, 1), _alt_water("HOH", "B", -2.4, .2)]
    if insert:
        waters.insert(1, _alt_water("HOH", " ", 6, 1).replace("A 101", "B 101"))
    rows = [water.splitlines(keepends=True)[0] for water in waters]
    body = "".join(row[:6] + f"{i:5d}" + row[11:] for i, row in enumerate(rows, 2))
    source = _source(tmp_path, header + ion + body, ".pdb")
    copies = route in ("pdb", "cif")
    if copies:
        generated = generate_biological_assembly_candidates(
            structure_path=source, output_dir=tmp_path / "copies", assembly_mode="preferred", output_format=route)
        source = Path(generated["candidates"][0]["file_path"])
    result = _prepare(tmp_path, source, override=route == "override")
    assert result["success"], result.get("errors")
    actual = sorted(r["oxygen_xyz_angstrom"][:2] for r in result["crystal_waters"]["kept"])
    assert actual == [[x, y] for x in ([13.7, 23.7] if copies else [13.7]) for y in (-2.4, 0, 2.4)]
