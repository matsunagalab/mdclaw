"""Check charge declarations before packing and restore matched solute elements."""

import pytest

from mdclaw._node import create_node, read_node
from mdclaw.solvation import membrane
from mdclaw.solvation.pdb_identity import _restore_packmol_solute_identity
from tests.test_crystal_waters import _job, _water
from tests.test_solute_element_restore import _atom, _memgen_style
from tests.test_water_xml_identity import _ion


@pytest.mark.parametrize("node_mode", [False, True])
@pytest.mark.parametrize("charge,element", [("1+", "CU"), ("2+", "ZN"), ("??", "CU")])
def test_membrane_checks_declared_ions_before_packing(tmp_path, monkeypatch, node_mode, charge, element):
    # Even a missing packer must not mask a solvent-independent input error.
    monkeypatch.setattr(membrane.packmol_memgen_wrapper, "is_available", lambda: False)
    ion = _ion("CU", charge, element)
    if node_mode:
        job, prep = _job(tmp_path, ion, x=2.4)
        solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
        args = dict(job_dir=job, node_id=solv, drop_crystal_waters=True)
    else:
        pdb = tmp_path / "ion.pdb"
        pdb.write_text(ion + "END\n")
        args = dict(pdb_file=str(pdb), output_dir=str(tmp_path))
    result = membrane.embed_in_membrane(**args, preoriented=True, membrane_backend="packmol-memgen",
                                        water_model="tip3p", salt=True)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert result["next_action"] and not result.get("output_file")
    if node_mode:
        assert read_node(job, solv)["status"] == "pending"


@pytest.mark.parametrize("name", ["Dy", "HG", "Hf", "MG"])
def test_packmol_ion_restore_uses_matched_source_element(tmp_path, name):
    # Memgen writes the first letter of the atom name, even when that
    # character makes a heavy atom look like hydrogen or deuterium.
    source = tmp_path / "source.pdb"
    output = tmp_path / "packed.pdb"
    source.write_text(_atom(1, name, name, "M", 101, name.upper()) + "\n" + _water(1, 2.4) + "END\n")
    packed = _memgen_style(1, name, name, "A", 1, x=5) + "\n" + _water(1, 7.4)
    appended = _water(2, 18) + "END\n"
    output.write_text(packed + appended)
    report = _restore_packmol_solute_identity(source, output, kept_waters={("W", "1", "")})
    assert report["solute_identity_preserved"], report
    restored = output.read_text()
    assert restored[76:78].strip() == name.upper()
    assert restored[17:27] == source.read_text()[17:27]
    assert restored.endswith(appended)


@pytest.mark.parametrize("atom,water_x", [("Hf", 7.4), ("HG", 12.4)])
def test_ion_repair_cannot_mask_a_different_atom_or_displaced_water(tmp_path, atom, water_x):
    source = tmp_path / "source.pdb"
    output = tmp_path / "packed.pdb"
    source.write_text(_atom(1, "HG", "HG", "M", 101, "HG") + "\n" + _water(1, 2.4) + "END\n")
    packed = _memgen_style(1, atom, "HG", "A", 1, x=5) + "\n" + _water(1, water_x) + "END\n"
    output.write_text(packed)
    report = _restore_packmol_solute_identity(source, output, kept_waters={("W", "1", "")})
    assert not report["solute_identity_preserved"]
    assert output.read_text() == packed
