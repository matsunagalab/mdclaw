"""A phosphorylation prep must own the post-edit ligand atom ranges."""
import json
from pathlib import Path

import pytest

from mdclaw._node import create_node, read_node
from mdclaw.fep.abfe import extract_ligand
from mdclaw.research.source_node import register_local_structure
from mdclaw.structure.phosphorylation import phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow


def _complex(path, chain):
    fragment = Path(__file__).with_name("data").joinpath("6kuy_trp99_piece1.pdb")
    peptide = "".join(
        line.replace("TRP", "ALA") for line in fragment.read_text().splitlines(True)
        if line.startswith("ATOM") and 103 <= int(line[22:26]) <= 107
    )
    peptide = (peptide.replace("CYS", "SER").replace(" SG ", " OG ")
               .replace("74.14           S", "74.14           O")
               .replace("35.130  -1.935  58.135", "35.330  -2.235  58.035"))
    path.write_text(peptide + f"""TER
ATOM      1 C1   ALA {chain}   1      20.000   0.000   0.000  1.00 15.00           C
ATOM      2 O1   ALA {chain}   1      21.430   0.000   0.000  1.00 15.00           O
ATOM      3 C1   GLY {chain}   2      22.100   1.180   0.000  1.00 15.00           C
ATOM      4 O1   GLY {chain}   2      23.520   1.100   0.000  1.00 15.00           O
END
""")


@pytest.mark.parametrize("chain", ["C", "B"])
def test_phosphorylated_ligand_identity(tmp_path, chain):
    path = tmp_path / "input.pdb"
    _complex(path, chain)
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Follow a ligand through phosphorylation")
    job, source = boot["job_dir"], boot["source_node_id"]
    assert register_local_structure(str(path), job, source)["success"]

    def new(parent):
        return create_node(job, "prep", parent_node_ids=[parent])["node_id"]

    parent = new(source)
    prep = prepare_complex(
        job_dir=job, node_id=parent, select_chains=["A", chain],
        ligand_components=[dict(selection=f"{chain}:1-2", residue_name="LIG", smiles="COCO")],
    )
    assert prep["success"], prep
    original = Path(prep["chain_identity_map_file"]).read_bytes()
    child = new(parent)
    ptm = phosphorylate_residues(job_dir=job, node_id=child, sites_str="A:106:SEP")
    assert ptm["success"], ptm
    for node in (parent, child):
        result = extract_ligand(job_dir=job, node_id=new(node), ligand=f"{chain}:LIG:1")
        assert result["success"], result
        assert result["n_atoms"] == 10
    artifacts = read_node(job, child)["artifacts"]
    updated = json.loads((Path(job) / "nodes" / child / artifacts["chain_identity_map"]).read_text())
    protein, ligand = updated["components"]
    old_ligand = json.loads(original)["components"][1]
    start = old_ligand["atom_index_start"] + 5
    assert protein["atom_count"] == protein["atom_index_end_exclusive"] == start
    assert ligand["atom_index_start"] == start
    assert ligand["atom_index_end_exclusive"] == start + 10
    assert ligand["ligand_instance_id"] == f"{chain}:LIG:1"
    assert ligand["pdb_chain_id"] == "B"
    heavy = ligand["source_conversion"]["heavy_atom_mapping"]
    assert [entry["merged_atom_index"] for entry in heavy] == list(range(start, start + 4))
    assert artifacts["ligand_chemistry"][0]["source_conversion"]["heavy_atom_mapping"] == heavy
    direct = phosphorylate_residues(
        pdb_file=prep["merged_pdb"], sites_str="A:106:SEP", output_dir=str(tmp_path / "direct"),
    )
    assert direct["success"], direct
    pulled = extract_ligand(pdb_file=direct["output_path"], ligand_chemistry=direct["ligand_chemistry"],
                            output_dir=str(tmp_path / "extracted"))
    assert pulled["success"] and pulled["n_atoms"] == 10, pulled
    assert Path(prep["chain_identity_map_file"]).read_bytes() == original


@pytest.mark.parametrize("corrupt", ["overlap", "ligand", "missing_record"])
def test_phosphorylation_rejects_ambiguous_parent_map(tmp_path, corrupt):
    from mdclaw.structure.ligand_identity import bind_map
    from tests.test_phosphorylation import _write_ser_pdb

    pdb = tmp_path / "merged.pdb"
    _write_ser_pdb(pdb)
    part = dict(atom_index_start=0, atom_index_end_exclusive=7, pdb_chain_id="A")
    mapping = {"components": [part]}
    if corrupt == "overlap":
        mapping["components"].append(dict(part))
    elif corrupt == "ligand":
        part["prepared_fragment_role"] = "ligand"
    else:
        mapping = bind_map(mapping, pdb, [{"ligand_instance_id": "C:LIG:1"}])
    (tmp_path / "chain_identity_map.json").write_text(json.dumps(mapping))
    result = phosphorylate_residues(pdb_file=str(pdb), sites_str="A:65:SEP", output_dir=str(tmp_path))
    assert not result["success"]
    assert result["code"] == "input_resolution_blocked"
    assert result["next_action"]
    assert not list(tmp_path.glob("phosphorylated*"))


def test_multiple_edits_preserve_repeated_chain_id_and_count_actual_insertions(tmp_path):
    from tests.test_phosphorylation import _atom_line, _write_ser_pdb

    pdb = tmp_path / "merged.pdb"
    _write_ser_pdb(pdb)
    ser = pdb.read_text().split("END")[0]
    second = "".join(f"{row[:6]}{i:5}{row[11:]}" for i, row in enumerate(ser.splitlines(True)[:-1], 9))
    pdb.write_text(ser + _atom_line(8, "O", "LIG", "B", 2, 1, 2, 3, "O") + second + "END\n")
    mapping = {"components": [
        dict(atom_index_start=0, atom_index_end_exclusive=7, pdb_chain_id="A"),
        dict(atom_index_start=7, atom_index_end_exclusive=8, pdb_chain_id="B", prepared_fragment_role="ligand"),
        dict(atom_index_start=8, atom_index_end_exclusive=14, pdb_chain_id="A"),
    ]}
    (tmp_path / "chain_identity_map.json").write_text(json.dumps(mapping))
    for index, ends in [(0, [12, 13, 19]), (2, [12, 13, 25])]:
        result = phosphorylate_residues(
            pdb_file=str(pdb), output_dir=str(tmp_path),
            sites=[dict(chain="A", resnum=65, target="SEP", topology_chain_index=index)],
        )
        assert result["success"], result
        pdb = Path(result["output_path"])
        assert [p["atom_index_end_exclusive"] for p in result["chain_identity_map"]["components"]] == ends


@pytest.mark.parametrize("chain, waters", [("B", 0), ("C", 0), ("B", 1), ("C", 2)])
def test_mutation_publishes_the_same_ligand_in_its_own_coordinates(tmp_path, monkeypatch, chain, waters):
    from mdclaw import sidechain_packer
    from mdclaw.structure.mutation import create_mutated_structure
    from tests.test_sidechain_packer import FakeHPacker

    monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: (FakeHPacker, "fixture"))
    def add_sidechain_atoms(src, dst, reference_pdb):
        # The packer stub changes the residue name only. Add two carbon
        # records so the ligand's old offsets cannot work by accident.
        rows = []
        for line in Path(src).read_text().splitlines(True):
            rows.append(line)
            if line.startswith("ATOM") and line[12:16].strip() == "CA" and line[17:26] == "VAL A 104":
                for name in ("CG1", "CG2"):
                    rows.append(line[:12] + f"{name:>4}" + line[16:])
        Path(dst).write_text("".join(rows))

    monkeypatch.setattr(sidechain_packer, "_rebuild_protein_hydrogens", add_sidechain_atoms)
    path = tmp_path / "input.pdb"
    _complex(path, chain)
    if waters:
        from tests.test_crystal_waters import _water
        path.write_text(path.read_text().split("END")[0] + "TER\n" +
                        "".join(_water(i, 80 + 10 * i) for i in range(1, waters + 1)) + "END\n")
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Follow a ligand through mutation")
    job, source = boot["job_dir"], boot["source_node_id"]
    assert register_local_structure(str(path), job, source)["success"]

    def new(parent):
        return create_node(job, "prep", parent_node_ids=[parent])["node_id"]

    parent = new(source)
    prep = prepare_complex(job_dir=job, node_id=parent, select_chains=["A", chain], keep_waters="all",
                           ligand_components=[dict(selection=f"{chain}:1-2", residue_name="LIG", smiles="COCO")])
    assert prep["success"], prep
    original = read_node(job, parent)
    path = Path(prep["chain_identity_map_file"])
    before = path.read_bytes()
    if waters:
        from mdclaw.structure import crystal_waters
        assert prep["crystal_waters"]["kept_count"] == waters
        monkeypatch.setattr(crystal_waters, "_clash", lambda oxygen, *args: 1.0 if oxygen[0] == 90 else None)
    child = new(parent)
    edit = create_mutated_structure(job_dir=job, node_id=child, mutations=["A:A104V"])
    assert edit["success"], edit
    result = extract_ligand(job_dir=job, node_id=new(child), ligand=f"{chain}:LIG:1")
    assert result["success"] and result["n_atoms"] == 10, result
    assert read_node(job, parent)["artifacts"] == original["artifacts"]
    assert path.read_bytes() == before
    start = json.loads(before)["components"][1]["atom_index_start"] + 2
    owner = edit["chain_identity_map"]["components"][1]
    assert owner["atom_index_start"] == start and owner["atom_index_end_exclusive"] == start + 10
    heavy = edit["ligand_chemistry"][0]["source_conversion"]["heavy_atom_mapping"]
    assert [atom["merged_atom_index"] for atom in heavy] == list(range(start, start + 4))
    assert heavy == owner["source_conversion"]["heavy_atom_mapping"]
    if waters:
        assert edit["crystal_waters"]["kept_count"] == waters - 1
        components = edit["chain_identity_map"]["components"]
        assert len(components) == 2 + (waters - 1)
        if waters > 1:
            assert components[-1]["atom_count"] == 3 and components[-1]["residue_count"] == 1


@pytest.mark.parametrize("clashes", [{1}, {1, 2}, {3}, {1, 2, 3}])
def test_partial_or_empty_water_chains_after_edit(tmp_path, clashes, monkeypatch):
    from mdclaw.structure import crystal_waters
    from mdclaw.structure.derived_identity import parent_identity, publish_edit
    from tests.test_crystal_waters import _water
    from tests.test_phosphorylation import _write_ser_pdb

    source = tmp_path / "merged.pdb"
    _write_ser_pdb(source)
    output = tmp_path / "edited.pdb"
    kept, components = [], [dict(pdb_chain_id="A", atom_index_start=0, atom_index_end_exclusive=7)]
    body = source.read_text().split("END")[0]
    # Miniature version of a merge spanning the PDB water number limit.
    for chain, ids in (("W", [1, 2]), ("X", [3])):
        components.append(dict(pdb_chain_id=chain, atom_index_start=7 + 3 * len(kept),
                               atom_index_end_exclusive=7 + 3 * (len(kept) + len(ids)),
                               residue_index_start=1 + len(kept), residue_count=len(ids),
                               prepared_fragment_role="crystal_water", topology_chain_index=len(components)))
        for i in ids:
            body += _water(i, 10 * i).replace("WAT W", f"WAT {chain}")
            kept.append(dict(merged_chain=chain, merged_resnum=i, resname="HOH", author_chain="B",
                             resnum=i, icode="", oxygen_xyz_angstrom=[10 * i, 0, 0]))
    source.write_text(body + "END\n")
    output.write_bytes(source.read_bytes())
    (tmp_path / "chain_identity_map.json").write_text(json.dumps({"components": components}))
    parent = parent_identity(source, None, None, source.read_bytes())
    monkeypatch.setattr(crystal_waters, "_clash", lambda xyz, *args: 1.0 if xyz[0] / 10 in clashes else None)
    result = {}
    publish_edit(parent, output, result, dict(kept=kept, dropped=[]), None)
    parts = result["chain_identity_map"]["components"]
    retained = [n for n in (len({1, 2} - clashes), len({3} - clashes)) if n]
    assert [c["residue_count"] for c in parts[1:]] == retained
    for i, count in enumerate(retained):
        part = parts[i + 1]
        start = 1 + sum(retained[:i])
        assert part["residue_index_start"] == start and part["residue_index_end_exclusive"] == start + count
        assert part["topology_chain_index"] == i + 1
    assert parent_identity(output, None, None, output.read_bytes())
