"""Physical sites must survive conversion, packing, and box loading."""

from math import dist
from pathlib import Path

import pytest
from openmm import app, unit

from mdclaw.amber.build_system import build_amber_system
from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.solvation.pdb_identity import (
    _iter_pdb_residues,
    _restore_packmol_solute_identity,
    _write_packmol_safe_solute,
)
from mdclaw.solvation.preflight import SolutePositions, checked_solute_record, estimate_solute_charge
from tests.test_ion_topology_invariants import _read
from tests.test_noncontiguous_source_sites import _anchor, _prep_sites
from tests.test_openmm_system_server import _hydrogenated_dipeptide
from tests.test_pdb_position_partitions import _site
from tests.test_site_partition_roundtrip import _alt_water
from tests.test_water_source_identity import _source
from tests.test_water_xml_identity import _CELL, _openmm


@pytest.mark.parametrize("chain", ["A", "AA"])
@pytest.mark.parametrize("ion, charge", [("MG", 2), ("ND", 3), ("ZN", 2), ("CA", 2)])
def test_charge_estimate_uses_the_validated_ion(tmp_path, chain, ion, charge):
    source = _source(tmp_path, _site(1, 6, " ", 1, chain=chain, name=ion), ".pdb")
    assert "refusal" not in checked_solute_record(source, None, None)
    with SolutePositions(source).path() as chosen:
        result = estimate_solute_charge(chosen)
    assert result["success"] and result["charge"] == charge, result
    residue, = _iter_pdb_residues(source)
    assert (residue["chain_id"], residue["resname"]) == (chain, ion)


def test_packmol_copy_separates_chains_and_restores_author_ids(tmp_path):
    raw = (_site(1, 6, " ", 1, chain="A") + _site(2, 12, " ", 1, chain="BA")
           + _site(3, 18, "A", .2, chain="AA", name="ND")
           + _site(4, 19, "B", .8, chain="AA", name="ND"))
    source = _source(tmp_path, raw, ".pdb")
    assert validate_pdb_ion_identities(source) is None
    with SolutePositions(source).path() as chosen:
        assert estimate_solute_charge(chosen)["charge"] == 7
        safe = tmp_path / "packmol.pdb"
        assert _write_packmol_safe_solute(chosen, safe) == 3
        rows = [line for line in safe.read_text().splitlines() if line.startswith("HETATM")]
        assert [line[17:21].strip() for line in rows] == ["MG", "MG", "ND"]
        assert len({line[21] for line in rows}) == 3 and rows[0][21] == "A"
        assert _restore_packmol_solute_identity(chosen, safe)["solute_identity_preserved"]
        assert [r["chain_id"] for r in _iter_pdb_residues(safe)] == ["A", "BA", "AA"]
    assert source.read_text() == raw + "END\n"


def _numbered(rows):
    return "".join(line[:6] + f"{i:5d}" + line[11:] for i, line in enumerate(rows, 40))


@pytest.mark.parametrize("route", ["direct", "override", "pdb", "cif"])
@pytest.mark.parametrize("alias, first_a", [("HOH", .2), ("WAT", .2), ("WAT", .8)])
def test_repeated_water_winners_survive_each_copy(tmp_path, route, alias, first_a):
    waters = (_alt_water("HOH", "A", 2.4, first_a) + _alt_water(alias, "B", 2.6, 1 - first_a)
              + _alt_water("HOH", "A", -2.4, .7) + _alt_water(alias, "B", -2.6, .3))
    result = _prep_sites(tmp_path, _anchor(13.7) + _numbered(waters.splitlines(keepends=True)), route)
    assert result["success"], result.get("errors")
    first = (2.4, "A", "HOH", .8) if first_a > .5 else (2.6, "B", alias, .8)
    copies = [13.7, 23.7] if route in ("pdb", "cif") else [13.7]
    expected = sorted((x, *site) for x in copies for site in [first, (-2.4, "A", "HOH", .7)])
    kept = result["crystal_waters"]["kept"]
    assert sorted((*w["oxygen_xyz_angstrom"][:2], w["altloc"], w["resname"], w["occupancy"])
                  for w in kept) == expected
    merged = Path(result["merged_pdb"]).read_text().splitlines()
    assert sorted((float(line[30:38]), float(line[38:46])) for line in merged
                  if line.startswith(("HETATM", "ATOM  ")) and line[12:16].strip() == "O") == [
                      entry[:2] for entry in expected]


@pytest.fixture(scope="module")
def peptide(tmp_path_factory):
    return _hydrogenated_dipeptide(tmp_path_factory.mktemp("peptide")).read_text().split("END")[0]


def _build_box(tmp_path, peptide, rows, builder):
    pdb = _source(tmp_path, _CELL + peptide + "TER\n" + _numbered(rows), ".pdb")
    if builder == "openmm":
        return _openmm(pdb, "amber14-all.xml", "amber14/tip3p.xml")
    return build_amber_system(
        pdb_file=str(pdb), output_dir=str(tmp_path / "topo"), water_model="tip3p",
        forcefield="ff14SB", pablo_auto_download=False, minimize_max_iterations=1,
        box_dimensions=dict(box_a=32, box_b=32, box_c=32),
    )


@pytest.mark.parametrize("builder", ["openmm", "amber"])
@pytest.mark.parametrize("ordering", ["ordered", "reversed", "shared"])
def test_saved_water_bonds_follow_the_oxygen(tmp_path, peptide, builder, ordering):
    a, b, c, d = [_alt_water("HOH", alt, y, occ).splitlines(keepends=True)
                  for alt, y, occ in [("A", 2.4, .8), ("B", 2.6, .2), ("A", -2.4, .7), ("B", -2.6, .3)]]
    rows = a + b + c + d
    if ordering == "reversed":
        rows = [a[0], b[0], c[0], d[0], *c[1:], *d[1:], *a[1:], *b[1:]]
    if ordering == "shared":
        rows = [a[0], b[0], c[0], d[0]] + [r[:16] + " " + r[17:] for r in c[1:] + a[1:]]
    result = _build_box(tmp_path, peptide, rows, builder)
    assert result["success"], result.get("errors")
    top = app.PDBFile(result["topology_pdb"]).topology
    xyz = _read(result, "state_xml").getPositions(asNumpy=True).value_in_unit(unit.angstrom)
    waters = [{atom.name: xyz[atom.index] for atom in res.atoms()}
              for res in top.residues() if res.name in ("HOH", "WAT")]
    assert len(waters) == 2
    lengths = [dist(water["O"], water[name]) for water in waters for name in ("H1", "H2")]
    assert lengths == pytest.approx([.9572] * 4, abs=.001)


@pytest.mark.parametrize("builder", ["openmm", "amber"])
@pytest.mark.parametrize("problem", ["ambiguous", "unmatched_label", "distant"])
def test_invalid_water_ownership_stops_before_build(tmp_path, peptide, builder, problem):
    a = _alt_water("HOH", "A", 2.4, .8).splitlines(keepends=True)
    b = _alt_water("HOH", "B", 2.6, .2).splitlines(keepends=True)
    c = _alt_water("HOH", "A", -2.4, .7).splitlines(keepends=True)
    rows = {"ambiguous": a + a, "unmatched_label": [a[0], *b[1:]], "distant": [a[0], *c[1:]]}[problem]
    result = _build_box(tmp_path, peptide, rows, builder)
    assert result.get("code") == "invalid_parameter_value", result.get("errors")
    assert "water" in result["next_action"].lower()
    assert not result.get("system_xml")
