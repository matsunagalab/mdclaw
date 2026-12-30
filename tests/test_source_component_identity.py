"""Source components must be identifiable after partitioning and conversion."""

from pathlib import Path

import gemmi
import pytest

from mdclaw._node import read_node
from mdclaw.research.inspection import inspect_molecules
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure import ligand_chemistry
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.structure.split import split_molecules
from tests.test_crystal_water_contracts import _atom
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _job, _source
from tests.test_water_xml_identity import _ion

_BIOMT = BIOMT_PDB.split("ATOM  ")[0]
_LIGAND = (
    "HETATM    1  C1  LIG A 100       5.000   5.000   0.000  1.00 15.00           C\n"
    "HETATM    2  O1  LIG A 100       6.300   5.000   0.000  1.00 15.00           O\n"
)
_WATER = _atom(4, 201, 2.4).replace(" W 201", " A 201")


def _assembly(source, fmt, naming="dup"):
    result = generate_biological_assembly_candidates(
        structure_path=source, output_dir=source.parent / "assembly", assembly_mode="preferred",
        output_format=fmt, chain_naming=naming)
    return Path(result["candidates"][0]["file_path"])


def _ligand_source(tmp_path, fmt, naming="dup"):
    ion = _atom(3, 101, 0, res="MG").replace(" M 101", " A 101")
    return _assembly(_source(tmp_path, _BIOMT + _LIGAND + ion + _WATER, ".pdb"), fmt, naming)


def _ligand_x(path):
    return [float(line[30:38]) for line in Path(path).read_text().splitlines()
            if line[17:20] == "LIG" and line[12:16].strip() in ("C1", "O1")]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("naming", ["dup", "short"])
def test_assembly_ligand_copies_reach_prep(tmp_path, fmt, naming, monkeypatch):
    source = _ligand_source(tmp_path, fmt, naming)
    monkeypatch.setattr(ligand_chemistry, "_fetch_smiles_from_ccd", lambda *a, **kw: None)
    result = prepare_complex(
        structure_file=str(source), output_dir=str(tmp_path / "prep"),
        include_types=["ligand", "ion"], ligand_smiles={"LIG": "CO"}, protonate_ligands=False)
    assert result["success"], result.get("errors")
    assert len({entry["ligand_instance_id"] for entry in result["ligands"]}) == 2
    assert _ligand_x(result["merged_pdb"]) == [5, 6.3, 15, 16.3]
    assert result["crystal_waters"]["kept_count"] == 2


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
def test_inspected_ligand_ids_select_individual_assembly_copies(tmp_path, fmt):
    path = _ligand_source(tmp_path, fmt)
    chains = inspect_molecules(structure_file=str(path))["chains"]
    ligands = [c for c in chains if c["chain_type"] == "ligand"]
    ids = [c["unique_id"] for c in ligands]
    assert ids == [f"A:LIG:100@{c['chain_id']}" for c in ligands]
    for options, expected in [
        ({}, [[5, 6.3], [15, 16.3]]),
        ({"include_ligand_ids": [ids[0]]}, [[5, 6.3]]),
        ({"exclude_ligand_ids": [ids[0]]}, [[15, 16.3]]),
    ]:
        split = split_molecules(structure_file=str(path), output_dir=str(tmp_path),
                                include_types=["ligand"], **options)
        assert split["success"], split.get("errors")
        assert [_ligand_x(p) for p in split["ligand_files"]] == expected


def test_covalent_member_alias_selects_its_own_assembly_copy(tmp_path):
    # The bonded residues are separate during inspection. Grouping them
    # must not change the scope of an ID copied from inspect_molecules.
    pair = _LIGAND.replace("O1  LIG A 100", "O1  MOH A 102")
    path = _assembly(_source(tmp_path, _BIOMT + pair, ".pdb"), "cif")
    chains = inspect_molecules(structure_file=str(path))["chains"]
    alias = next(c["unique_id"] for c in chains if c["residue_names"] == ["MOH"])
    split = split_molecules(structure_file=str(path), output_dir=str(tmp_path),
                            include_types=["ligand"], include_ligand_ids=[alias])
    assert split["success"], split.get("errors")
    file, = split["ligand_files"]
    assert [float(line[30:38]) for line in Path(file).read_text().splitlines()
            if line.startswith("HETATM")] == [5, 6.3]


def _charged_cif(tmp_path, content, charge):
    path = _source(tmp_path, content, ".cif")
    document = gemmi.cif.read(str(path))
    document.sole_block().find_values("_atom_site.pdbx_formal_charge")[0] = charge
    document.write_file(str(path))
    return path


@pytest.mark.parametrize("charge", ["258", "-254", "256"])
@pytest.mark.parametrize("route", ["direct", "model", "assembly-pdb", "assembly-cif"])
def test_out_of_range_cif_charge_does_not_wrap(tmp_path, charge, route):
    copper = _ion("CU", "2+", "CU").replace(" M 101", " A 101") + _WATER
    if route == "model":
        content = f"MODEL        1\n{copper}ENDMDL\nMODEL        2\n{copper}ENDMDL\n"
    else:
        content = _BIOMT + copper
    path = _charged_cif(tmp_path, content, charge)
    if route == "direct":
        result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"))
    else:
        if route.startswith("assembly-"):
            path = _assembly(path, route.split("-")[1])
        job, prep = _job(tmp_path, path)
        result = prepare_complex(job_dir=job, node_id=prep, source_structure_id="candidate_001")
        assert read_node(job, prep)["status"] == "pending", result.get("errors")
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert result["next_action"] and not result.get("merged_pdb")


@pytest.mark.parametrize("charge", ["2", "+2", "?", "."])
def test_excluded_out_of_range_charge_does_not_affect_another_ion(tmp_path, charge):
    copper = _ion("CU", "2+", "CU") + _atom(2, 102, 10, res="CU") + _atom(3, 201, 12.4)
    path = _charged_cif(tmp_path, copper, "-128")
    document = gemmi.cif.read(str(path))
    document.sole_block().find_values("_atom_site.pdbx_formal_charge")[1] = charge
    document.write_file(str(path))
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"),
                             exclude_ligand_ids=["M:CU:101"])
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == result["crystal_waters"]["kept_count"] == 1


@pytest.mark.parametrize("charge,valid", [
    ("'2'", True), ('"+02"', True), ("+02", True), ("-0", False),
    ("'258'", False), ("2_5", False), ("2+", False),
])
def test_cif_formal_charge_integer_syntax(tmp_path, charge, valid):
    content = _ion("CU", "2+", "CU") + _atom(2, 201, 2.4)
    path = _charged_cif(tmp_path, content, charge)
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "prep"))
    if valid:
        assert result["success"], result.get("errors")
        assert result["crystal_waters"]["kept_count"] == 1
        assert "CU2+" in Path(result["merged_pdb"]).read_text()
    else:
        assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
