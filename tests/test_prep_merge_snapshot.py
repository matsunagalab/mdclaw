"""A merge and its ligand provenance stay paired across direct output reuse."""

import hashlib
import json
from pathlib import Path

import pytest

from mdclaw.fep.abfe import extract_ligand
from mdclaw.structure.prepare_complex import prepare_complex


def _source(tmp_path, chain, offset):
    source = tmp_path / f"{chain}_{offset}.pdb"
    atoms = [("ALA", 1, "C1", 0, 0), ("ALA", 1, "O1", 1.43, 0),
             ("GLY", 2, "C1", 2.1, 1.18), ("GLY", 2, "O1", 3.52, 1.1)]
    source.write_text("".join(
        f"ATOM  {i:5d} {name:<4} {res} {chain}{n:4d}    {x+offset:8.3f}{y:8.3f}{0.:8.3f}"
        f"{1.:6.2f}{15.:6.2f}          {name[0]:>2}\n"
        for i, (res, n, name, x, y) in enumerate(atoms, 1)) + "END\n")
    return source


def _prepare(chain, **kwargs):
    result = prepare_complex(
        select_chains=[chain],
        ligand_components=[dict(selection=f"{chain}:1-2", residue_name="LIG", smiles="COCO")],
        **kwargs)
    assert result["success"], result
    return result


@pytest.mark.parametrize("second", ["C", "B"])
def test_direct_merge_reuse_preserves_both_ligand_snapshots(tmp_path, second):
    results = []
    for chain, offset in [("B", 0), (second, 20)]:
        results.append(_prepare(chain, structure_file=str(_source(tmp_path, chain, offset)),
                                output_dir=str(tmp_path / "same")))
    assert results[0]["merged_pdb"] != results[1]["merged_pdb"]
    for i, result in enumerate(results):
        pdb = Path(result["merged_pdb"])
        local_map = pdb.parent / "chain_identity_map.json"
        assert Path(result["chain_identity_map_file"]) == local_map
        mapping = json.loads(local_map.read_text())
        assert mapping == result["chain_identity_map"]
        records = json.loads((pdb.parent / "ligand_chemistry.json").read_text())
        assert records == result["ligand_chemistry"]
        record, = records
        assert mapping["merged_pdb_sha256"] == record["merged_pdb_sha256"] == hashlib.sha256(pdb.read_bytes()).hexdigest()
        assert len(mapping["ligand_record_sha256"]) == 1
        assert mapping["components"][0]["ligand_instance_id"] == record["ligand_instance_id"]
        assert record["net_charge"] == record["mol_formal_charge"] == 0
        for key in ("sdf", "coordinate_file"):
            assert Path(record[key]).is_file()
            assert record[key] != results[1-i]["ligand_chemistry"][0][key]
        for j, other in enumerate(results):
            extracted = extract_ligand(pdb_file=str(pdb), ligand_chemistry=other["ligand_chemistry"],
                                       output_dir=str(tmp_path / f"extract_{i}_{j}"))
            assert extracted["success"] == (i == j), extracted
            if i == j:
                assert extracted["n_atoms"] == 10


def test_node_and_direct_records_agree(tmp_path):
    from mdclaw._node import create_node, read_node
    from mdclaw.node.io import normalize_artifact_paths
    from mdclaw.research.source_node import register_local_structure
    from mdclaw.study.workflow import bootstrap_md_workflow

    job = bootstrap_md_workflow(str(tmp_path / "study"), "Check ligand provenance")["job_dir"]
    source = create_node(job, "source")["node_id"]
    assert register_local_structure(str(_source(tmp_path, "B", 0)), job, source)["success"]
    prep = create_node(job, "prep")["node_id"]
    result = _prepare("B", job_dir=job, node_id=prep)
    artifacts = read_node(job, prep)["artifacts"]
    assert artifacts["chain_identity_map"] == "artifacts/chain_identity_map.json"
    root = Path(job) / "nodes" / prep / "artifacts"
    assert result["chain_identity_map"] == json.loads((root / "chain_identity_map.json").read_text())
    records = json.loads((root / "ligand_chemistry.json").read_text())
    assert result["ligand_chemistry"] == records
    portable = normalize_artifact_paths(job, prep, {"ligand_chemistry": records})
    assert artifacts["ligand_chemistry"] == portable["ligand_chemistry"]
    assert records[0]["source_conversion"]["heavy_atom_mapping"][0]["merged_atom_index"] == 0
    direct = extract_ligand(pdb_file=result["merged_pdb"], ligand_chemistry=records,
                            output_dir=str(tmp_path / "extract"))
    assert direct["success"] and direct["n_atoms"] == 10


def test_ligand_free_merge_masks_stale_chemistry(tmp_path):
    source = tmp_path / "ion.pdb"
    source.write_text("HETATM    1 MG    MG M 102       8.225   1.668   0.000  1.00 15.00          MG2+\nEND\n")
    (tmp_path / "ligand_chemistry.json").write_text('[{"net_charge": -1}]')
    result = prepare_complex(structure_file=str(source), output_dir=str(tmp_path), include_types=["ion"])
    assert result["success"], result
    merge = Path(result["merged_pdb"]).parent
    assert json.loads((merge / "ligand_chemistry.json").read_text()) == []


def test_chemistry_write_error_cannot_succeed(tmp_path):
    (tmp_path / "ligand_chemistry.json").mkdir()
    result = prepare_complex(
        structure_file=str(_source(tmp_path, "B", 0)), output_dir=str(tmp_path), select_chains=["B"],
        ligand_components=[dict(selection="B:1-2", residue_name="LIG", smiles="COCO")])
    assert not result["success"] and result["overall_status"] == "failed"
    assert "ligand_chemistry.json" in str(result["errors"])
