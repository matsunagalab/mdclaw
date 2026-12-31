"""An assembly copy remains the same site across split, clean and merge."""
import asyncio
from pathlib import Path

import pytest

from mdclaw._node import create_node, read_node
from mdclaw._receipt import build_receipt
from mdclaw.research.fetch import fetch_structure
from mdclaw.research.inspection import inspect_molecules
from mdclaw.structure.phosphorylation import _apply_phosphorylation_to_pdb, phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_metal_site import METAL_SITE
from tests.test_polymer_partitions import _HEADER, _assembly


def _copies(tmp_path, fmt, naming, *, phosphorylated=False):
    source = (METAL_SITE.parent / "6kuy_trp99_piece1.pdb").read_text()
    peptide = "".join(line.replace("TRP", "ALA") for line in source.splitlines(keepends=True)
                      if line.startswith("ATOM") and 103 <= int(line[22:26]) <= 107)
    if phosphorylated:
        ser = tmp_path / "ser.pdb"
        sep = tmp_path / "sep.pdb"
        ser.write_text(peptide.replace("CYS", "SER").replace(" SG ", " OG ")
                       .replace("74.14           S", "74.14           O")
                       .replace("35.130  -1.935  58.135", "35.330  -2.235  58.035") + "END\n")
        _apply_phosphorylation_to_pdb(ser, sep, [{"chain": "A", "resnum": 106, "target": "SEP"}])
        peptide = "".join(line[:6] + f"{i:5d}" + line[11:]
                          for i, line in enumerate(sep.read_text().splitlines(keepends=True), 1)
                          if line.startswith(("ATOM", "HETATM")))
        header = _HEADER
        ions = ("HETATM 7373 MG    MG A 402      27.900  -0.600  59.650  1.00 15.00          MG2+\n"
                "HETATM 7375  O   HOH A 403      27.900   1.800  59.650  1.00 23.87           O  \n")
    else:
        # Only copy the peptide. The first Cys is 2.685 A from Zn, the second 33 A away.
        header = _HEADER + "REMARK 350 APPLY THE FOLLOWING TO CHAINS: M\n" + "".join(
            line for line in _HEADER.splitlines(keepends=True) if "BIOMT" in line and "   1  " in line)
        ions = ("HETATM 7373 ZN    ZN M 402      36.900  -0.600  59.650  1.00 15.00          ZN2+\n"
                "HETATM 7375  O   HOH M 403      36.900   1.800  59.650  1.00 23.87           O  \n")
    return _assembly(tmp_path, header + peptide + "TER\n" + ions, fmt, naming)


def _prep(tmp_path, path, **kwargs):
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Track assembly copies")
    job = boot["job_dir"]
    result = asyncio.run(fetch_structure(file_path=str(path), job_dir=job, node_id=boot["source_node_id"]))
    assert result["success"], result
    node = create_node(job, "prep")["node_id"]
    result = prepare_complex(job_dir=job, node_id=node, include_types=["protein", "ion"],
                             process_ligands=False, cap_termini=False, **kwargs)
    return job, node, result


def _residues_at_106(path):
    return [(line[21], line[17:20]) for line in Path(path).read_text().splitlines()
            if line[12:16].strip() == "CA" and line[22:26].strip() == "106"]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
def test_restore_phosphorylation_on_both_copies(tmp_path, fmt):
    path = _copies(tmp_path, fmt, "dup", phosphorylated=True)
    job, node, prep = _prep(tmp_path, path)
    assert prep["success"], prep["errors"]
    child = create_node(job, "prep", parent_node_ids=[node])["node_id"]
    result = phosphorylate_residues(restore_from_detection=True, job_dir=job, node_id=child)
    assert result["success"], result["errors"]
    assert result["crystal_waters"]["kept_count"] == 2
    assert _residues_at_106(result["output_path"]) == [("A", "SEP"), ("B", "SEP")]
    sites = read_node(job, node)["metadata"]["detected_ptm_residues"]
    assert [(s["chain"], s["topology_chain_index"]) for s in sites] == [("A", 0), ("B", 1)]


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("naming", ["dup", "add_number"])
def test_explicit_override_only_affects_requested_copy(tmp_path, fmt, naming):
    path = _copies(tmp_path, fmt, naming)
    components = [c for c in inspect_molecules(structure_file=path)["chains"]
                  if c["chain_type"] == "protein"]
    chain = components[1]["chain_id" if naming == "dup" else "author_chain"]
    job, node, result = _prep(tmp_path, path, protonation_states={f"{chain}:106": "CYS"})
    assert result["success"], result["errors"]
    assert _residues_at_106(result["merged_pdb"]) == [("A", "CYM"), ("B", "CYS")]
    records = read_node(job, node)["metadata"]["protonation_states"]
    assert [(r["chain"], r["source"]) for r in records] == [
        ("A", "auto_detected"), ("B", "user_override")]
    assert result["confirmation_needed"]["protonation_states"]["source"] == "mixed"


@pytest.mark.parametrize("naming", ["dup", "add_number"])
def test_ambiguous_protonation_key_is_refused_before_running(tmp_path, naming):
    path = _copies(tmp_path, "cif", naming)
    job, node, result = _prep(tmp_path, path, protonation_states={"A:106": "CYS"})
    assert not result["success"]
    assert result["code"] == "invalid_protonation_state"
    assert "ambiguous" in result["errors"][0].lower()
    assert read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("fmt", ["pdb", "cif"])
@pytest.mark.parametrize("naming", ["dup", "add_number"])
def test_metal_assignment_is_recorded_on_its_actual_copy(tmp_path, fmt, naming):
    path = _copies(tmp_path, fmt, naming)
    job, node, result = _prep(tmp_path, path)
    assert result["success"], result["errors"]
    assert _residues_at_106(result["merged_pdb"]) == [("A", "CYM"), ("B", "CYS")]
    records = read_node(job, node)["metadata"]["protonation_states"]
    assert [(r["chain"], r["resnum"], r["state"], r["source"]) for r in records] == [
        ("A", "106", "CYM", "auto_detected")]
    assert result["confirmation_needed"]["protonation_states"] == {
        "source": "auto_detected", "states": records}
    receipt = build_receipt(tool_name="prepare_complex", node_type="prep", result=result, node_mode=True)
    assert receipt["facts"]["protonation"]["non_fixed_state_count"] == 0


def test_phosphorylation_distinguishes_residue_insertion_codes(tmp_path):
    from mdclaw.research.inspection import detect_ptm_sites
    from tests.test_phosphorylation import _write_ser_pdb

    source = tmp_path / "ser.pdb"
    _write_ser_pdb(source)
    lines = source.read_text().splitlines(keepends=True)[:-1]
    source.write_text("".join(lines + [line[:26] + "A" + line[27:] for line in lines]) + "END\n")
    site = {"chain": "A", "resnum": 65, "icode": "A", "target": "SEP"}
    result = phosphorylate_residues(pdb_file=str(source), output_dir=str(tmp_path), sites=[site])
    assert result["success"], result
    target = Path(result["output_path"])
    assert detect_ptm_sites(str(target)) == [{"chain": "A", "resnum": 65, "icode": "A", "name": "SEP"}]
    assert [line[17:27].strip() for line in target.read_text().splitlines()
            if line[12:16].strip() == "CA"] == ["SER A  65", "SEP A  65A"]


@pytest.mark.parametrize("case", ["unknown", "conflict"])
def test_unknown_and_conflicting_full_chain_ids_leave_node_pending(tmp_path, case):
    path = _copies(tmp_path, "cif", "add_number")
    components = [c for c in inspect_molecules(structure_file=path)["chains"]
                  if c["chain_type"] == "protein"]
    first = components[0]
    states = ({"A3:106": "CYS"} if case == "unknown" else
              {first["chain_id"] + ":106": "CYM", first["author_chain"] + ":106": "CYS"})
    job, node, result = _prep(tmp_path, path, protonation_states=states)
    assert not result["success"]
    assert result["code"] == "invalid_protonation_state"
    assert read_node(job, node)["status"] == "pending"


def test_explicit_thiolate_on_other_copy_is_counted_separately(tmp_path):
    path = _copies(tmp_path, "cif", "dup")
    components = [c for c in inspect_molecules(structure_file=path)["chains"]
                  if c["chain_type"] == "protein"]
    _, _, result = _prep(tmp_path, path, protonation_states={components[1]["chain_id"] + ":106": "CYM"})
    assert result["success"], result["errors"]
    assert _residues_at_106(result["merged_pdb"]) == [("A", "CYM"), ("B", "CYM")]
    receipt = build_receipt(tool_name="prepare_complex", node_type="prep", result=result, node_mode=True)
    assert receipt["facts"]["protonation"]["non_fixed_states"] == ["CYMB106"]


def test_phosphorylation_does_not_transfer_between_selected_copies(tmp_path):
    path = _copies(tmp_path, "cif", "dup", phosphorylated=True)
    copies = [c["chain_id"] for c in inspect_molecules(structure_file=path)["chains"]
              if c["chain_type"] == "protein"]
    job, node, result = _prep(tmp_path, path, select_chains=[copies[1]])
    assert result["success"], result["errors"]
    sites = read_node(job, node)["metadata"]["detected_ptm_residues"]
    assert [(s["source_label_asym_id"], s["chain"], s["topology_chain_index"])
            for s in sites] == [(copies[1], "A", 0)]
