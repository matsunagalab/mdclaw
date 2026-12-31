"""Deposited quality and the resulting site selection survive source conversions."""

from pathlib import Path

import gemmi
import pytest

from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.crystal_waters import _read_deposit, _read_solute
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _job, _source


_HEADER = BIOMT_PDB.split("ATOM  ")[0].replace("10.00000", "45.00000")


def _assembly(tmp_path, path, fmt):
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly", assembly_mode="preferred", output_format=fmt)
    return Path(result["candidates"][0]["file_path"])


def _prepare(tmp_path, path, *, override=False, **options):
    job, node = _job(tmp_path, path)
    if override:
        copy = tmp_path / ("override" + path.suffix)
        copy.write_bytes(path.read_bytes())
        options["structure_file"] = str(copy)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["ion"], **options)
    assert result["success"], result.get("errors")
    return result


def _check_site(result, offsets):
    atoms = _read_solute([result["merged_pdb"]])
    assert sorted(atoms["ion"]) == [(dx + 1, 0, 0) for dx in offsets]
    kept = result["crystal_waters"]["kept"]
    assert sorted((w["altloc"], w["oxygen_xyz_angstrom"][0]) for w in kept) == [
        ("B", dx + 3.4) for dx in offsets]
    assert all(w["metal_distance_angstrom"] == 2.4 for w in kept)
    return kept


def _pair():
    # Both water positions coordinate B. Neither coordinates ion A.
    # Repeated atom serials cannot identify a source row.
    return "".join([
        _atom(1, 101, -1, res="ZN", alt="A", occ=.5),
        _atom(1, 101, 1, res="ZN", alt="B", occ=.5, b=24),
        _atom(1, 102, 3.6, alt="A", occ=.5),
        _atom(1, 102, 3.4, alt="B", occ=.5, b=24),
    ]).replace(" M 101", " A 101").replace(" W 102", " A 102")


@pytest.mark.parametrize("route", ["raw", "second-model", "assembly-pdb", "assembly-cif", "override"])
def test_blank_b_is_not_a_measured_zero(tmp_path, route):
    body = _pair().replace(" 15.00", "      ")
    if route == "second-model":
        first = _pair().replace(" 15.00", "  0.00")
        body = f"MODEL        1\n{first}ENDMDL\nMODEL        2\n{body}ENDMDL\n"
    path = _source(tmp_path, _HEADER + body, ".pdb")
    if route.startswith("assembly-"):
        path = _assembly(tmp_path, path, route.split("-")[1])
    options = {"source_candidate_id": "candidate_002"} if route == "second-model" else {}
    result = _prepare(tmp_path, path, override=route == "override", **options)
    _check_site(result, [0, 45] if route.startswith("assembly-") else [0])


@pytest.mark.parametrize("route", ["raw", "second-model", "assembly-pdb", "assembly-cif", "override"])
def test_blank_occupancy_remains_eligible_but_explicit_zero_is_excluded(tmp_path, route):
    body = (_atom(1, 101, 0, res="MG").replace(" M 101", " A 101")
            + _atom(2, 102, 2.4).replace(" W 102", " A 102").replace("  1.00 15.00", " " * 12)
            + _atom(3, 103, -2.4, occ=0).replace(" W 103", " A 103"))
    if route == "second-model":
        body = f"MODEL        1\n{_pair()}ENDMDL\nMODEL        2\n{body}ENDMDL\n"
    path = _source(tmp_path, _HEADER + body, ".pdb")
    if route.startswith("assembly-"):
        path = _assembly(tmp_path, path, route.split("-")[1])
    options = {"source_candidate_id": "candidate_002"} if route == "second-model" else {}
    result = _prepare(tmp_path, path, override=route == "override", **options)
    summary = result["crystal_waters"]
    n = 2 if route.startswith("assembly-") else 1
    assert [(w["resnum"], w["occupancy"], w["b_iso"]) for w in summary["kept"]] == [(102, None, None)] * n
    assert [(w["resnum"], w["reason"]) for w in summary["dropped"]] == [(103, "zero_occupancy")] * n


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("occ,b", [
    (("0.499", "0.501"), ("15", "24")),
    (("0.499999999", "0.500000001"), ("15", "24")),
    (("0.5", "0.5"), ("20.0000001", "20")),
    (("0.5", "0.5"), ("?", "24")),
    ((".", "0.0000001"), ("15", "24")),
])
def test_assembly_keeps_full_quality_for_both_sites_and_all_copies(tmp_path, fmt, occ, b):
    path = _source(tmp_path, _HEADER + _pair(), ".cif")
    doc = gemmi.cif.read(str(path))
    block = doc.sole_block()
    for i in range(4):
        block.find_values("_atom_site.id")[i] = "42"
        block.find_values("_atom_site.occupancy")[i] = occ[i % 2]
        block.find_values("_atom_site.B_iso_or_equiv")[i] = b[i % 2]
    doc.write_file(str(path))
    candidate = _assembly(tmp_path, path, fmt)
    result = _prepare(tmp_path, candidate)
    kept = _check_site(result, [0, 45])
    assert all((w["occupancy"], w["b_iso"]) == (float(occ[1]), float(b[1])) for w in kept)
    waters, solute = _read_deposit(candidate)
    assert solute == [(1, 0, 0), (46, 0, 0)]
    for water in waters:
        assert [(p["occupancy"], p["b_iso"]) for p in water["positions"]] == [
            (None if o == "." else float(o), None if val == "?" else float(val))
            for o, val in zip(occ, b, strict=True)]


@pytest.mark.parametrize("mode", ["metal-site", "all"])
@pytest.mark.parametrize("alias,element,charge", [
    ("LI", "LI", "1+"), ("LI1", "LI", "1+"), ("NA1", "NA", "1+"), ("SOD", "NA", "1+"),
    ("NA+", "NA", "1+"), ("POT", "K", "1+"), ("CLA", "CL", "1-"),
])
def test_monatomic_aliases_use_the_ion_clash_distance(tmp_path, mode, alias, element, charge):
    metal = _atom(1, 101, 0, res="MG") if mode == "metal-site" else ""
    ion = _atom(2, 102, 4.4, res=element)
    ion = ion[:17] + f"{alias:>3}" + ion[20:78] + charge + "\n"
    path = _source(tmp_path, metal + ion + _atom(3, 201, 2.4), ".pdb")
    result = _prepare(tmp_path, path, keep_waters=mode)
    kept, = result["crystal_waters"]["kept"]
    assert kept["oxygen_xyz_angstrom"] == [2.4, 0, 0]
    assert ("metal" in kept) == bool(metal)
    roles = _read_solute([result["merged_pdb"]])
    assert roles["ion"][-1] == (4.4, 0, 0)
    assert len(roles["metal"]) == int(bool(metal))
    assert not roles["heavy"]


def test_multiatom_ion_names_remain_heavy_atoms(tmp_path):
    path = _source(tmp_path, _atom(1, 1, 0, res="SOD") + _atom(2, 1, 1, res="SOD"), ".pdb")
    roles = _read_solute([path])
    assert roles["heavy"] == [(0, 0, 0), (1, 0, 0)]
    assert not roles["ion"] and not roles["metal"]


@pytest.mark.parametrize("first,second,select", [
    ("CA2+", "CA2+", True), ("CA2+", "CA1+", False), ("CA2+", "MG2+", False),
    ("CA2+", "  2+", False), ("CA2+", "CA  ", False), ("CA0+", "CA0+", False),
    (" C2+", " C2+", False),
])
def test_custom_ion_positions_require_consistent_explicit_chemistry(first, second, select):
    from mdclaw.structure.source_io import select_pdb_ion_positions

    lines = [_atom(i, 101, x, res="CAL", alt=alt, occ=occ)[:76] + fields + "\n"
             for i, x, alt, occ, fields in [(1, 0, "A", .3, first), (2, 6, "B", .7, second)]]
    original = list(lines)
    assert select_pdb_ion_positions(lines) is select
    if select:
        assert lines == ["", original[1][:16] + " " + original[1][17:]]
    else:
        assert lines == original


def test_unreadable_pdb_measurement_is_unknown_not_zero(tmp_path):
    # A shifted field in a fixed-width prediction can contain two numeric fragments.
    water = _atom(2, 201, 2.4).replace("  1.00 15.00", "0  0.0 15.00")
    path = _source(tmp_path, _atom(1, 101, 0, res="MG") + water, ".pdb")
    summary = _prepare(tmp_path, path)["crystal_waters"]
    assert [(w["occupancy"], w["b_iso"]) for w in summary["kept"]] == [(None, 15)]
