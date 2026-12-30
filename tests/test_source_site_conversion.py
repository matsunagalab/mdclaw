"""Source identity must survive file format changes and direct tool calls."""

from pathlib import Path

import gemmi
import pytest

from mdclaw.amber.content_detection import validate_pdb_ion_identities
from mdclaw.research.inspection import inspect_molecules
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.crystal_waters import _read_deposit
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _source


@pytest.mark.parametrize("source_format", ["pdb", "cif"])
@pytest.mark.parametrize("output_format", ["pdb", "cif"])
def test_assembly_preserves_site_partitions_across_formats(tmp_path, source_format, output_format):
    # A and B are labels at two different sites with the same author number.
    # Only the TER boundary or label_asym_id distinguishes them.
    header = BIOMT_PDB.split("ATOM  ")[0]
    metal = _atom(1, 101, 0, res="MG").replace(" M 101", " A 101")
    first = _atom(2, 102, 2.4, alt="A").replace(" W 102", " A 102")
    second = _atom(3, 103, -2.4, alt="B").replace(" W 103", " A 103")
    if source_format == "pdb":
        path = _source(tmp_path, header + metal + first + "TER\n" + second.replace(" A 103", " A 102"), ".pdb")
    else:
        path = _source(tmp_path, header + metal + first + second, ".cif")
        doc = gemmi.cif.read(str(path))
        block = doc.sole_block()
        block.find_loop("_struct_asym.id").get_loop().add_row(["Ayw", "water"])
        block.find_values("_atom_site.label_asym_id")[2] = "Ayw"
        block.find_values("_atom_site.auth_seq_id")[2] = "102"
        labels = block.find_values("_pdbx_struct_assembly_gen.asym_id_list")
        for i in range(len(labels)):
            labels[i] += ",Ayw"
        doc.write_file(str(path))

    assert len(_read_deposit(path)[0]) == 2
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly", assembly_mode="preferred",
        output_format=output_format)
    candidate = Path(result["candidates"][0]["file_path"])
    prepared = prepare_complex(structure_file=str(candidate), output_dir=str(tmp_path / "prep"))
    assert prepared["success"], prepared.get("errors")
    sites = prepared["crystal_waters"]["kept"]
    assert sorted((site["altloc"], site["oxygen_xyz_angstrom"][0]) for site in sites) == [
        ("A", 2.4), ("A", 12.4), ("B", -2.4), ("B", 7.6)]


@pytest.mark.parametrize("field", [" 0", "0 ", " 1", "1 ", "0+", "+1"])
def test_direct_ion_validation_agrees_with_prep_for_explicit_charge(tmp_path, field):
    path = _source(tmp_path, _atom(1, 101, 0, res="CU")[:78] + field + "\n", ".pdb")
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"))
    assert result.get("code") == "unsupported_ion_for_water_model"
    refusal = validate_pdb_ion_identities(path)
    assert refusal and refusal["code"] == result["code"]


@pytest.mark.parametrize("field", ["  ", " 2", "2 ", "2+", "+2"])
def test_direct_ion_validation_accepts_matching_or_blank_charge(tmp_path, field):
    path = _source(tmp_path, _atom(1, 101, 0, res="CU")[:78] + field + "\n", ".pdb")
    assert validate_pdb_ion_identities(path) is None


def test_mmcif_direct_prep_recognizes_the_inspected_format(tmp_path):
    path = _source(tmp_path, _atom(1, 101, 0, res="MG") + _atom(2, 102, 2.4), ".mmcif")
    assert inspect_molecules(structure_file=str(path))["file_format"] == "cif"
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"))
    assert result["success"], result.get("errors")
    assert result["crystal_waters"]["kept_count"] == 1


def test_extended_water_inspection_agrees_with_prep(tmp_path):
    water = _atom(2, 102, 2.4).replace("HOH W", "TIP3A")
    path = _source(tmp_path, _atom(1, 101, 0, res="MG") + water, ".pdb")
    chains = inspect_molecules(structure_file=str(path))["chains"]
    inspected, = [chain for chain in chains if chain["is_water"]]
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"))
    kept, = result["crystal_waters"]["kept"]
    assert inspected["author_chain"] == kept["author_chain"] == "A"
    assert inspected["residue_names"] == [kept["resname"]] == ["TIP3"]


@pytest.mark.parametrize("stage", ["solv", "topo"])
def test_direct_tool_does_not_apply_cupric_parameters_to_neutral_copper(tmp_path, stage, monkeypatch):
    from mdclaw.solvation import water
    from tests.test_water_xml_identity import _CELL, _openmm

    copper = _atom(1, 101, 0, res="CU")[:78] + " 0\n"
    if stage == "solv":
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
        path = _source(tmp_path, copper, ".pdb")
        result = water.solvate_structure(pdb_file=str(path), output_dir=str(tmp_path), water_model="tip3p",
                                         salt=True, saltcon=0, dist=12)
    else:
        ions = _atom(2, 102, 10, res="CL") + _atom(3, 103, -10, res="CL")
        path = _source(tmp_path, _CELL + copper + ions, ".pdb")
        result = _openmm(path, "amber14/tip3p.xml")
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert not result.get("system_xml") and not result.get("output_file")


def test_invalid_charge_is_not_an_omitted_charge(tmp_path):
    path = _source(tmp_path, _atom(1, 101, 0, res="CU")[:78] + "??\n", ".pdb")
    refusal = validate_pdb_ion_identities(path)
    assert refusal and refusal["code"] == "unsupported_ion_for_water_model"


@pytest.mark.parametrize("check", ["protonation", "geometry", "distance", "declared"])
def test_mmcif_chemistry_matches_cif(tmp_path, check):
    """Both CIF suffixes must yield the same site assignments and bond evidence."""
    from mdclaw.structure.disulfide import (
        _detect_disulfide_candidates,
        _parse_ssbond_records,
        measure_disulfide_pairs,
    )
    from mdclaw.structure.metal_site import detect_metal_sites, protonation_states_for_metal_sites
    from tests.test_disulfide_metal_guard import BPTI, METAL_SITE

    structure = gemmi.read_pdb(str(METAL_SITE if check == "protonation" else BPTI))
    structure.setup_entities()
    cif = tmp_path / "source.cif"
    structure.make_mmcif_document().write_file(str(cif))
    other = cif.with_suffix(".mmcif")
    other.write_bytes(cif.read_bytes())

    def evidence(path):
        if check == "protonation":
            return protonation_states_for_metal_sites(detect_metal_sites(path))
        if check == "geometry":
            return _detect_disulfide_candidates(path)
        if check == "distance":
            return measure_disulfide_pairs(path, _detect_disulfide_candidates(cif))
        return _parse_ssbond_records(path)

    expected = evidence(cif)
    assert expected
    assert evidence(other) == expected
