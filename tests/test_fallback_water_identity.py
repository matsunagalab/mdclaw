"""The two solvation writers must agree with prep on which residues are water."""

from pathlib import Path

import pytest

from mdclaw.solvation import water
from mdclaw.solvation.pdb_identity import _write_packmol_safe_solute
from mdclaw.structure import crystal_waters as cw
from mdclaw.structure import pdb_utils
from tests.test_crystal_water_contracts import _atom
from tests.test_crystal_waters import _job
from tests.test_phosphorylation import _atom_line


def _prepared(tmp_path, alias):
    job, prep = _job(tmp_path, _atom(1, 1, 0, res="CA"), x=2.4, source="argument")
    path = Path(job, "nodes", prep, "artifacts", "merged.pdb")
    path.write_text(path.read_text().replace("WAT W", f"{alias:<4}W"))
    assert "refusal" not in cw.prepared_water_record(path, None, None, require_record=True)
    return path


def _fallback(tmp_path, monkeypatch, alias):
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    return water.solvate_structure(
        pdb_file=str(_prepared(tmp_path, alias)), output_dir=str(tmp_path),
        water_model="tip3p", dist=12, salt=True, saltcon=0,
    )


@pytest.mark.parametrize("alias", ["WAT", "SOL", "TIP3", "SPC", "OPC", "T5P"])
def test_alias_survives_fallback_and_reloads_with_bonds(tmp_path, monkeypatch, alias):
    from openmm.app import PDBFile

    result = _fallback(tmp_path, monkeypatch, alias)
    assert result["success"], result["errors"]
    output = Path(result["output_file"])
    assert result["crystal_waters"]["residue_indices"] == [1]
    assert cw.topology_water_count(output, None, None) == 1
    pdb = PDBFile(str(output))
    kept = list(pdb.topology.residues())[1]
    assert (kept.chain.id, kept.id) == ("W", "1")
    assert len(list(kept.internal_bonds())) == 2
    assert pdb.positions[1].value_in_unit(pdb.positions.unit).x == pytest.approx(0.24)


@pytest.mark.parametrize("failure", ["restore", "box", "audit"])
def test_failed_fallback_never_exposes_a_direct_topology_input(tmp_path, monkeypatch, failure):
    def fail_audit(*args):
        raise OSError("audit write failed")

    if failure == "restore":
        monkeypatch.setattr(pdb_utils, "restore_solute_identity_by_prefix", lambda *a, **kw: None)
    elif failure == "box":
        monkeypatch.setattr(water, "_write_box_dimensions_json", lambda *a: None)
    else:
        monkeypatch.setattr(water, "_write_solvation_metadata", fail_audit)

    result = _fallback(tmp_path, monkeypatch, "WAT")
    assert not result["success"]
    if failure == "restore":
        assert result["code"] == "solute_identity_not_preserved"
    assert not list(Path(result["output_dir"]).rglob("*.pdb"))
    assert not result.get("output_file")


def test_alias_must_be_registered_and_translate_with_solute(tmp_path):
    path = _prepared(tmp_path, "TIP3")
    text = path.read_text()
    restore = pdb_utils.restore_solute_identity_by_prefix
    assert restore(text, path) is None
    keys = {("W", "1", "")}
    assert restore(text, path, kept_waters=keys)
    assert restore(text.replace("   2.400", "   8.400"), path, kept_waters=keys) is None


def test_water_cannot_define_its_own_translation(tmp_path):
    path = _prepared(tmp_path, "TIP3")
    metal, *water_atoms, end = path.read_text().splitlines(keepends=True)
    path.write_text("".join([*water_atoms, metal, end]))
    moved = path.read_text().replace("   2.400", "   8.400")
    assert pdb_utils.restore_solute_identity_by_prefix(
        moved, path, kept_waters={("W", "1", "")}) is None


def test_packmol_water_alias_does_not_capture_a_same_named_ligand(tmp_path):
    path = _prepared(tmp_path, "SOL")
    ligand = (
        _atom_line(10, "O1", "SOL", "L", 1, 0, 0, 8, "O")
        + _atom_line(11, "C1", "SOL", "L", 1, 0, 0, 9, "C")
    ).replace("ATOM  ", "HETATM")
    path.write_text(ligand + "TER\n" + path.read_text())
    out = tmp_path / "packmol.pdb"
    _write_packmol_safe_solute(path, out)
    lines = out.read_text().splitlines()
    assert all(line.startswith("HETATM") and line[17:20] == "SOL" for line in lines[:2])
    water_atoms = [line for line in lines if line[21:22] == "W"]
    assert len(water_atoms) == 3
    assert all(line.startswith("ATOM  ") and line[17:20] == "WAT" for line in water_atoms)
