"""Retained ions and waters must keep their deposited identities through prep."""

import asyncio
from pathlib import Path

import gemmi
import pytest

from mdclaw._node import create_node, read_node
from mdclaw.research.fetch import fetch_structure
from mdclaw.solvation import water
from mdclaw.structure.crystal_waters import _read_deposit
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_crystal_water_builds import _build
from tests.test_crystal_water_contracts import _atom
from tests.test_water_xml_identity import _ion


def _source(tmp_path, content, suffix):
    pdb = tmp_path / "source.pdb"
    pdb.write_text(content + "END\n")
    if suffix == ".pdb":
        return pdb
    structure = gemmi.read_pdb(str(pdb))
    structure.setup_entities()
    cif = pdb.with_suffix(suffix)
    structure.make_mmcif_document().write_file(str(cif))
    return cif


def _job(tmp_path, path):
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Check retained ion chemistry")
    job = boot["job_dir"]
    result = asyncio.run(fetch_structure(file_path=str(path), job_dir=job, node_id=boot["source_node_id"]))
    assert result["success"], result
    return job, create_node(job, "prep")["node_id"]


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
@pytest.mark.parametrize("name, charge, element, candidate", [
    ("CU", "1+", "CU", "CU1"), ("FE", "2+", "FE", "FE2"),
    ("AG1", "2+", "AG", "Ag"), ("TL1", "3+", "TL", "Tl"),
    ("ag", "2+", "AG", "Ag"), ("tl", "", "TL", "TL"),
    ("CU", "2+", "ZN", "ZN"),
])
def test_source_conflict_is_refused_before_water_selection(tmp_path, suffix, name, charge, element, candidate):
    path = _source(tmp_path, _ion(name, charge, element) + _atom(2, 102, 2.4), suffix)
    job, prep = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=prep)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert read_node(job, prep)["status"] == "pending"
    assert candidate in result["next_action"]
    assert not result.get("crystal_waters") and not result.get("merged_pdb")


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
@pytest.mark.parametrize("name, charge, element, kept", [
    ("FE2", "2+", "FE", 1), ("AG1", "1+", "AG", 0), ("Tl", "3+", "TL", 1), ("CL", "1-", "CL", 0),
])
def test_matching_ion_preserves_declaration_in_both_pdb_files(tmp_path, suffix, name, charge, element, kept):
    path = _source(tmp_path, _ion(name, charge, element) + _atom(2, 102, 2.4), suffix)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"))
    assert result["success"], result.get("errors")
    assert result["crystal_waters"]["kept_count"] == kept
    for output in [*result["retained_ion_files"], result["merged_pdb"]]:
        first = next(line for line in Path(output).read_text().splitlines() if line.startswith(("ATOM", "HETATM")))
        assert first[17:20].strip() == name
        assert first[76:80] == element + charge


def test_matching_iron_charge_reaches_salt_and_xml(tmp_path, monkeypatch):
    job, prep = _job(tmp_path, _source(tmp_path, _ion("FE2", "2+", "FE") + _atom(2, 102, 2.4), ".cif"))
    result = prepare_complex(job_dir=job, node_id=prep)
    assert result["success"], result.get("errors")
    assert "FE2+" in Path(result["merged_pdb"]).read_text()
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    solv = create_node(job, "solv")["node_id"]
    box = water.solvate_structure(job_dir=job, node_id=solv, water_model="tip3p", salt=True, saltcon=0, dist=12)
    assert box["success"], box.get("errors")
    assert box["ion_counts"]["anion_count"] == 2
    xml = _build(Path(box["output_file"]), "tip3p")
    first = xml.find("./Forces/Force[@type='NonbondedForce']/Particles/Particle")
    assert float(first.get("q")) == pytest.approx(2)


def test_tip3_source_matches_mmcif_through_prep(tmp_path):
    content = _atom(1, 101, 0, res="MG") + _atom(2, 1, 2.4).replace("HOH ", "TIP3")
    pdb = _source(tmp_path, content, ".pdb")
    structure = gemmi.read_pdb(str(pdb))
    structure[0][1].name = "W"
    structure[0][1][0].name = "TIP3"
    structure.setup_entities()
    cif = pdb.with_suffix(".cif")
    structure.make_mmcif_document().write_file(str(cif))
    for path in (cif, pdb):
        result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / path.suffix[1:]))
        assert result["success"], result.get("errors")
        site, = result["crystal_waters"]["kept"]
        assert (site["resname"], site["author_chain"], site["resnum"]) == ("TIP3", "W", 1)


@pytest.mark.parametrize("fields, expected", [("TIP3 ", ("TIP3", "")), ("TIP 3", ("TIP", "3")),
                                               ("HOH3W", ("HOH", "3W")), ("TIP X", ("TIP", "X"))])
def test_water_name_and_chain_come_from_distinct_pdb_columns(tmp_path, fields, expected):
    path = _source(tmp_path, _atom(1, 1, 2.4).replace("HOH W", fields), ".pdb")
    waters, _ = _read_deposit(path)
    site, = waters
    assert (site["resname"], site["author_chain"]) == expected


def test_excluded_ion_does_not_block_another_instance(tmp_path):
    ions = _ion("CU", "1+", "CU") + _atom(2, 102, 6, res="CU")[:78] + "2+\n"
    path = _source(tmp_path, ions + _atom(3, 1, 8.4), ".pdb")
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"),
                             exclude_ligand_ids=["M:CU:101"])
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == 1
    assert result["crystal_waters"]["kept_count"] == 1


def _zero_source(tmp_path, content, suffix, row):
    path = _source(tmp_path, content, suffix)
    # Gemmi serializes an Atom with charge zero as unspecified. Declare
    # zero explicitly in the source loop, as deposited mmCIF can do.
    if suffix in {".cif", ".mmcif"}:
        doc = gemmi.cif.read(str(path))
        doc[0].find_values("_atom_site.pdbx_formal_charge")[row] = "0"
        doc.write_file(str(path))
    return path


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_explicit_zero_is_not_an_unspecified_ion_charge(tmp_path, suffix):
    path = _zero_source(tmp_path, _ion("CU", "0+", "CU") + _atom(2, 102, 2.4), suffix, 0)
    job, prep = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=prep)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert read_node(job, prep)["status"] == "pending"
    assert "0" in result["message"] and result["next_action"]
    assert not result.get("crystal_waters") and not result.get("merged_pdb")


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_zero_charge_is_local_to_one_source_atom(tmp_path, suffix):
    # Reusing a serial number must not transfer the explicit zero from
    # the skipped ion to the retained one with an unspecified charge.
    source = _ion("CU", "0+", "CU") + _atom(1, 102, 6, res="CU") + _atom(3, 1, 8.4)
    path = _zero_source(tmp_path, source, suffix, 0)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"),
                             exclude_ligand_ids=["M:CU:101"])
    assert result["success"], result.get("errors")
    assert result["crystal_waters"]["kept_count"] == 1
    other = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "other"),
                            exclude_ligand_ids=["M:CU:102"])
    assert other.get("code") == "unsupported_ion_for_water_model"


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_zero_charge_in_unselected_model_is_ignored(tmp_path, suffix):
    source = ("MODEL        1\n" + _ion("CU", "", "CU") + "ENDMDL\n"
              + "MODEL        2\n" + _ion("CU", "0+", "CU") + "ENDMDL\n")
    path = _zero_source(tmp_path, source, suffix, 1)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"))
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == 1


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_implicit_exclusion_ignores_explicit_zero(tmp_path, suffix):
    path = _zero_source(tmp_path, _ion("CU", "0+", "CU"), suffix, 0)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"), solvent_type="implicit")
    assert result["success"], result.get("errors")
    assert result["excluded_ion_files"] and not result["retained_ion_files"]


@pytest.mark.parametrize("suffix", [".pdb", ".cif", ".mmcif"])
@pytest.mark.parametrize("zero_model", [0, 1])
def test_source_candidates_keep_only_their_own_zero_charge(tmp_path, suffix, zero_model):
    content = "".join(f"MODEL     {i + 1:4d}\n" + _ion("CU", "0+" if i == zero_model else "", "CU")
                      + "ENDMDL\n" for i in range(2))
    path = _zero_source(tmp_path, content, suffix, zero_model)
    job, prep = _job(tmp_path, path)
    blocked = prepare_complex(job_dir=job, node_id=prep, source_structure_id=f"candidate_{zero_model + 1:03d}")
    assert blocked.get("code") == "unsupported_ion_for_water_model", blocked.get("errors")
    assert read_node(job, prep)["status"] == "pending"
    accepted = prepare_complex(job_dir=job, node_id=prep, source_structure_id=f"candidate_{2 - zero_model:03d}")
    assert accepted["success"], accepted.get("errors")
    assert len(accepted["retained_ion_files"]) == 1


@pytest.mark.parametrize("input_format", ["pdb", "cif"])
@pytest.mark.parametrize("output_format", ["pdb", "cif"])
def test_assembly_preserves_neutral_ions_on_each_copy(tmp_path, input_format, output_format):
    from mdclaw.source_bundle import generate_biological_assembly_candidates
    from tests.test_source_bundle import BIOMT_PDB

    # Two transforms of the same chain. Serial numbers alone cannot identify
    # the neutral ion, or distinguish its declaration from an absent one.
    raw = (BIOMT_PDB.split("ATOM  ")[0]
           + _ion("CU", "0+", "CU").replace(" M 101", " A 101")
           + _atom(1, 102, 4, res="CU").replace(" M 102", " A 102"))
    path = _zero_source(tmp_path, raw, "." + input_format, 0)
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly",
        assembly_mode="preferred", output_format=output_format)
    candidate = Path(result["candidates"][0]["file_path"])
    if output_format == "pdb":
        fields = [line[78:80].strip() for line in candidate.read_text().splitlines() if line.startswith("HETATM")]
        assert fields == ["0+", "", "0+", ""]
    else:
        doc = gemmi.cif.read(str(candidate))
        assert list(doc[0].find_values("_atom_site.pdbx_formal_charge")) == ["0", "?", "0", "?"]
    job, prep = _job(tmp_path, candidate)
    refusal = prepare_complex(job_dir=job, node_id=prep)
    assert refusal.get("code") == "unsupported_ion_for_water_model"
    assert read_node(job, prep)["status"] == "pending"


@pytest.mark.parametrize("output_format", ["pdb", "cif"])
def test_assembly_selects_extended_waters_on_their_actual_chain(tmp_path, output_format):
    from mdclaw.source_bundle import generate_biological_assembly_candidates
    from tests.test_source_bundle import BIOMT_PDB

    raw = (BIOMT_PDB.split("ATOM  ")[0]
           + _atom(1, 101, 0, res="MG").replace(" M 101", " A 101")
           + _atom(2, 102, 2.4).replace("HOH W", "TIP3A"))
    path = _source(tmp_path, raw, ".pdb")
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly",
        assembly_mode="preferred", output_format=output_format)
    candidate = Path(result["candidates"][0]["file_path"])
    waters, _ = _read_deposit(candidate)
    assert [(w["resname"], w["author_chain"]) for w in waters] == [("TIP3", "A"), ("TIP3", "B")]
    assert [w["positions"][0]["xyz"][0] for w in waters] == [2.4, 12.4]


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_split_model_preserves_extended_water_and_chain(tmp_path, suffix):
    from mdclaw.source_bundle import _write_single_model

    water = _atom(2, 102, 2.4).replace("HOH W", "TIP3A")
    candidate = tmp_path / ("selected" + suffix)
    path = _source(tmp_path, f"MODEL        1\n{water}ENDMDL\nMODEL        2\n{water}ENDMDL\n", ".pdb")
    _write_single_model(path, 1, candidate)
    waters, _ = _read_deposit(candidate)
    assert [(w["resname"], w["author_chain"]) for w in waters] == [("TIP3", "A")]


@pytest.mark.parametrize("suffix", [".pdb", ".cif"])
def test_extended_water_zero_charge_survives_model_selection(tmp_path, suffix):
    from mdclaw.source_bundle import _write_single_model

    # A Gemmi-only parse would see TIP on chain 3A. The formal charge and
    # the normalized residue name must still refer to the same source atom.
    water = _atom(2, 102, 2.4).replace("HOH W", "TIP3A")
    neutral = water[:78] + "0+\n"
    path = _source(tmp_path, f"MODEL        1\n{water}ENDMDL\nMODEL        2\n{neutral}ENDMDL\n", ".pdb")
    for index in range(2):
        candidate = tmp_path / (str(index) + suffix)
        _write_single_model(path, index, candidate)
        if suffix == ".pdb":
            line = next(line for line in candidate.read_text().splitlines() if line.startswith("HETATM"))
            assert line[17:22] == "TIP3A"
            assert line[78:80].strip() == ("0+" if index else "")
        else:
            doc = gemmi.cif.read(str(candidate))
            assert list(doc[0].find_values("_atom_site.pdbx_formal_charge")) == ["0" if index else "?"]


@pytest.mark.parametrize("suffix", [".pdb", ".cif", ".mmcif"])
def test_source_models_preserve_distinct_water_sites_with_reused_ids(tmp_path, suffix):
    from mdclaw.source_bundle import build_source_bundle

    # The oxygen labels alone would look like two alternatives at a single site.
    content = "".join(
        f"MODEL     {i + 1:4d}\n" + _atom(1, 1, 2.4 + i, alt="A") + "TER\n"
        + _atom(2, 1 if suffix == ".pdb" else 2, -2.4, alt="B") + "ENDMDL\n"
        for i in range(2))
    path = _source(tmp_path, content, suffix)
    if suffix != ".pdb":
        doc = gemmi.cif.read(str(path))
        block = doc.sole_block()
        block.find_loop("_struct_asym.id").get_loop().add_row(["Wyw", "water"])
        for i in (1, 3):
            block.find_values("_atom_site.label_asym_id")[i] = "Wyw"
            block.find_values("_atom_site.auth_seq_id")[i] = "1"
        doc.write_file(str(path))
    assert len(_read_deposit(path)[0]) == 2
    bundle = build_source_bundle(source_type="local", source_id=path.name,
                                 structure_paths=[path], source_node_dir=tmp_path)
    assert len(bundle["structures"]) == 2
    for i, entry in enumerate(bundle["structures"]):
        waters, _ = _read_deposit(tmp_path / entry["candidate_file"])
        assert [(w["author_chain"], w["resnum"], w["positions"][0]["xyz"][0])
                for w in waters] == [("W", 1, 2.4 + i), ("W", 1, -2.4)]


def test_mmcif_source_alias_identifies_ion_and_water(tmp_path):
    from mdclaw.research.inspection import inspect_molecules

    path = _source(tmp_path, _atom(1, 101, 0, res="MG") + _atom(2, 1, 2.4), ".mmcif")
    job, _ = _job(tmp_path, path)
    assert read_node(job, "source_001")["metadata"]["format"] == "cif"
    info = inspect_molecules(structure_file=str(path))
    assert info["success"] and info["file_format"] == "cif"
    assert info["summary"]["num_ion_chains"] == 1 and info["summary"]["num_water_chains"] == 1
