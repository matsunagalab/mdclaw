"""Copies in a PDB assembly share author IDs but keep separate polymer chains."""
from pathlib import Path

import pytest
from openmm.app import PDBFile

from mdclaw.research.inspection import inspect_molecules
from mdclaw.source_bundle import generate_biological_assembly_candidates
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_metal_site import METAL_SITE
from tests.test_source_bundle import BIOMT_PDB


_HEADER = BIOMT_PDB.split("ATOM  ")[0].replace("10.00000", "35.00000")


def _assembly(tmp_path, contents, fmt, naming):
    source = tmp_path / "input.pdb"
    source.write_text(contents + "END\n")
    result = generate_biological_assembly_candidates(
        structure_path=source, output_dir=tmp_path / "assembly",
        assembly_mode="preferred", output_format=fmt, chain_naming=naming)
    return result["candidates"][0]["file_path"]


@pytest.mark.parametrize("fmt,naming", [("pdb", "dup"), ("cif", "dup"), ("pdb", "short")])
@pytest.mark.parametrize("metal", ["ZN", "MG"])
def test_both_peptides_keep_their_bonds(tmp_path, fmt, naming, metal):
    # Include an ion and a water after each peptide. The second polymer
    # must not look like a series of non-polymer groups following the first.
    lines = (METAL_SITE.parent / "6kuy_trp99_piece1.pdb").read_text().splitlines(keepends=True)
    if metal == "ZN":
        numbers = range(103, 108)
        peptide = "".join(line.replace("TRP", "ALA") for line in lines if line.startswith("ATOM")
                          and int(line[22:26]) in numbers)
        ions = ("HETATM 7373 ZN    ZN A 402      36.900  -0.600  59.650  1.00 15.00          ZN2+\n"
                "HETATM 7375  O   HOH A 403      36.900   1.800  59.650  1.00 23.87           O  \n")
    else:
        numbers = range(97, 101)
        peptide = "".join(line.replace("TYR", "ALA").replace("TRP", "ALA") for line in lines
                          if line.startswith("ATOM") and int(line[22:26]) in numbers
                          and line[12:16].strip() in {"N", "CA", "C", "O", "CB"})
        ions = ("HETATM 7373 MG    MG A 402      30.000   0.000  60.000  1.00 15.00          MG2+\n"
                "HETATM 7375  O   HOH A 403      30.000   2.400  60.000  1.00 23.87           O  \n")
    path = _assembly(tmp_path, _HEADER + peptide + "TER\n" + ions, fmt, naming)
    chains = inspect_molecules(structure_file=path)["chains"]
    ids = [c["unique_id"] for c in chains if c["chain_type"] == "ion"]
    result = prepare_complex(structure_file=path, output_dir=str(tmp_path / "prep"),
                             include_types=["protein", "ion"], cap_termini=False,
                             exclude_ligand_ids=ids[1:] if metal == "ZN" else None)
    assert result["success"], result["errors"]
    assert result["crystal_waters"]["kept_count"] == (1 if metal == "ZN" else 2)
    topology = PDBFile(result["merged_pdb"]).topology
    peptide_bonds = {(a.residue.chain.id, a.residue.id, b.residue.id) for a, b in topology.bonds()
                     if {a.name, b.name} == {"C", "N"} and a.residue != b.residue}
    assert peptide_bonds == {(ch, str(i), str(i + 1)) for ch in "AB" for i in numbers[:-1]}
    assert sum(a.name == "OXT" for a in topology.atoms()) == 2
    assert [c["num_residues"] for c in chains if c["chain_type"] == "protein"] == [len(numbers)] * 2


def _check_adjacent_copies(tmp_path, fmt, bound, close):
    # Only the protein is copied. The 2.15 A pair bonds in each unbound copy.
    header = _HEADER.replace("CHAINS: A", "CHAINS: C")
    header += "REMARK 350 APPLY THE FOLLOWING TO CHAINS: M\n" + "".join(
        line for line in header.splitlines(keepends=True) if "BIOMT" in line and "   1  " in line)
    source = METAL_SITE.read_text().replace("-73.746", "-72.646" if close else "-74.046")
    protein = "".join(line for line in source.splitlines(keepends=True) if line.startswith("ATOM"))
    metal = source.splitlines()[-2].replace("ZN C 402", "ZN M 402") + "\n"
    water = "HETATM 7375  O   HOH M 403     -72.359  36.797  40.498  1.00 23.87           O  \n"
    if bound == "B":
        metal = metal.replace("-72.359", "-37.359")
        water = water.replace("-72.359", "-37.359")
    elif bound is None:
        metal = ""
    path = _assembly(tmp_path, header + protein + "TER\n" + metal + water, fmt, "dup")
    result = prepare_complex(structure_file=path, output_dir=str(tmp_path / "prep"),
                             include_types=["protein", "ion"], cap_termini=False)
    assert result["success"], result["errors"]
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    unbound = ["CYS", "CYX", "CYX"] if close else ["CYS"] * 3
    for chain in "AB":
        sg = [line[17:20] for line in lines if line[12:16].strip() == "SG" and line[21] == chain]
        assert sg == (["CYM"] * 3 if chain == bound else unbound)
    assert [(b["cys1"]["chain"], b["cys2"]["chain"]) for b in result["disulfide_bonds"]] == [
        (chain, chain) for chain in "AB" if close and chain != bound]
    assert result["crystal_waters"]["kept_count"] == int(bound is not None)


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
def test_adjacent_assembly_copies_assign_thiolates_only_to_the_bound_chain(tmp_path, fmt):
    _check_adjacent_copies(tmp_path, fmt, "A", False)


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("bound", ["A", "B", None])
def test_disulfides_follow_the_unbound_assembly_copies(tmp_path, fmt, bound):
    _check_adjacent_copies(tmp_path, fmt, bound, True)
