"""A retained ion must have one unambiguous source site and charge."""

from pathlib import Path

import gemmi
import pytest

from mdclaw._node import read_node
from mdclaw.research.inspection import inspect_molecules
from mdclaw.solvation import water
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_crystal_waters import _water
from tests.test_source_bundle import BIOMT_PDB
from tests.test_water_source_identity import _job, _source
from tests.test_water_xml_identity import _CELL, _ion, _openmm


def _assembly(tmp_path, ion, fmt):
    content = BIOMT_PDB.split("ATOM  ")[0] + ion.replace(" M 101", " A 101")
    content += _atom(2, 102, 2.4).replace(" W 102", " A 102")
    path = _source(tmp_path, content, ".pdb")
    result = generate_biological_assembly_candidates(
        structure_path=path, output_dir=tmp_path / "assembly", assembly_mode="preferred",
        output_format=fmt, chain_naming="dup")
    return Path(result["candidates"][0]["file_path"])


@pytest.mark.parametrize("case", ["cif", "ter", "dup-cif", "dup-pdb"])
def test_reused_author_number_keeps_each_metal_and_water(tmp_path, case):
    metal = _atom(1, 101, 0, res="MG")
    if case.startswith("dup-"):
        path = _assembly(tmp_path, metal, case[4:])
    else:
        second = _atom(2, 101, 10, res="MG")
        waters = _atom(3, 201, 2.4) + _atom(4, 202, 12.4)
        if case == "ter":
            path = _source(tmp_path, metal + "TER\n" + second + waters, ".pdb")
        else:
            path = _source(tmp_path, metal + second.replace(" M 101", " X 101") + waters, ".cif")
            doc = gemmi.cif.read(str(path))
            doc.sole_block().find_values("_atom_site.auth_asym_id")[1] = "M"
            doc.write_file(str(path))
    inspection = inspect_molecules(structure_file=str(path))
    job, prep = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=prep, include_types=["protein", "ion"])
    assert result["success"], result.get("errors")
    ions = [c for c in inspection["chains"] if c["chain_type"] == "ion"]
    assert len({c["chain_id"] for c in ions}) == 2
    assert len({c["unique_id"] for c in ions}) == 2
    assert len(set(result["retained_ion_files"])) == 2
    assert sorted(site["oxygen_xyz_angstrom"][0] for site in result["crystal_waters"]["kept"]) == [2.4, 12.4]
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    assert sorted(float(line[30:38]) for line in lines if line[17:20].strip() == "MG") == [0, 10]


@pytest.mark.parametrize("case", ["??", " +", "+ ", "duplicate", "model", "dup-pdb", "dup-cif"])
def test_selected_invalid_charge_survives_source_normalization(tmp_path, case):
    ion = _ion("CU", case if len(case) == 2 else "??", "CU")
    if case.startswith("dup-"):
        path = _assembly(tmp_path, ion, case[4:])
    else:
        content = ion + _atom(2, 102, 2.4)
        if case == "duplicate":
            content = _ion("CU", "2+", "CU") + ion
        if case == "model":
            content = "MODEL        1\n" + content + "ENDMDL\nMODEL        2\n" + content.replace("??", "2+") + "ENDMDL\n"
        path = _source(tmp_path, content, ".pdb")
    job, prep = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=prep, source_structure_id="candidate_001")
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert read_node(job, prep)["status"] == "pending"
    assert result["next_action"] and not result.get("merged_pdb")


def test_excluded_malformed_ion_does_not_block_prep(tmp_path):
    good = _atom(2, 102, 0, res="MG").replace(" M 102", " A 102")
    path = _source(tmp_path, _ion("CU", "??", "CU") + good + _atom(3, 103, 2.4), ".pdb")
    result = prepare_complex(structure_file=str(path), select_chains=["A"], output_dir=str(tmp_path / "out"))
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == result["crystal_waters"]["kept_count"] == 1


@pytest.mark.parametrize("stage", ["solv", "topo"])
@pytest.mark.parametrize("case", ["duplicate", "missing-element", "duplicate-matching"])
def test_direct_input_refuses_ambiguous_ions(tmp_path, stage, case, monkeypatch):
    if case == "missing-element":
        ion = _ion("CA", "1+", "").replace(" CA M", "CAL M")
    else:
        charge = "1+" if case == "duplicate" else "2+"
        ion = _ion("CU", charge, "CU") + _atom(2, 101, 0.2, res="CU")[:78] + charge + "\n"
    if stage == "solv":
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
        path = _source(tmp_path, ion, ".pdb")
        result = water.solvate_structure(pdb_file=str(path), output_dir=str(tmp_path), water_model="tip3p",
                                         salt=True, saltcon=0, dist=12)
    else:
        ions = _atom(3, 102, 10, res="CL") + _atom(4, 103, -10, res="CL")
        path = _source(tmp_path, _CELL + ion + ions + _water(5, -5), ".pdb")
        result = _openmm(path, "amber14/tip3p.xml")
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert result["next_action"] and not result.get("system_xml") and not result.get("output_file")


@pytest.mark.parametrize("suffix", [".cif", ".pdb"])
@pytest.mark.parametrize("occ_a,b_a", [(0.3, 5), (0.7, 30)])
def test_metal_altloc_in_prep_and_water_clash_check_is_consistent(tmp_path, suffix, occ_a, b_a):
    from mdclaw.amber.content_detection import validate_pdb_ion_identities
    from mdclaw.structure.crystal_waters import _read_deposit

    first = _atom(1, 101, 0, res="MG", alt="A", occ=occ_a, b=b_a)
    second = _atom(2, 101, 10, res="MG", alt="B", occ=0.7, b=15)
    path = _source(tmp_path, first + second + _atom(3, 201, 2.4) + _atom(4, 202, 12.4), suffix)
    assert validate_pdb_ion_identities(path.with_suffix(".pdb")) is None
    result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "out"))
    assert result["success"], result.get("errors")
    assert _read_deposit(path)[1] == [(10, 0, 0)]
    site, = result["crystal_waters"]["kept"]
    assert site["oxygen_xyz_angstrom"][0] == 12.4


def test_exclusion_uses_the_inspected_site_id(tmp_path):
    path = _assembly(tmp_path, _atom(1, 101, 0, res="MG"), "cif")
    chains = inspect_molecules(structure_file=str(path))["chains"]
    ions = [c["unique_id"] for c in chains if c["chain_type"] == "ion"]
    assert len(set(ions)) == 2
    result = prepare_complex(structure_file=str(path), exclude_ligand_ids=[ions[0]], output_dir=str(tmp_path))
    assert result["success"], result.get("errors")
    site, = result["crystal_waters"]["kept"]
    assert site["oxygen_xyz_angstrom"][0] == 12.4
