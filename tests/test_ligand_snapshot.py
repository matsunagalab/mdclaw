"""A prepared coordinate set owns its chemistry and its exact component ranges."""
import json
from pathlib import Path

import pytest

from mdclaw.fep.abfe import extract_ligand
from tests.test_structure_component_contracts import _gol


def _input(tmp_path, *, chain="A", name="merge"):
    folder = tmp_path / name
    folder.mkdir()
    source = folder / "merged.pdb"
    source.write_text(_gol("D") + "END\n")
    record = dict(residue_name="GOL", chain_id=chain, resnum=492, net_charge=0, smiles="CO")
    owner = dict(atom_index_start=0, atom_index_end_exclusive=2, source_label_asym_id=chain, pdb_chain_id="D")
    return source, record, dict(components=[owner])


@pytest.mark.parametrize("name", ["merge", "merge_2"])
@pytest.mark.parametrize("layout", ["legacy", "local"])
def test_merge_scope_overrides_unrelated_shared_map(tmp_path, name, layout):
    source, record, mapping = _input(tmp_path, name=name)
    filename = "merged.chain_identity_map.json" if layout == "legacy" else "chain_identity_map.json"
    (source.parent / filename).write_text(json.dumps(mapping))
    (tmp_path / "chain_identity_map.json").write_text(json.dumps({"components": []}))
    result = extract_ligand(pdb_file=str(source), output_dir=str(tmp_path), ligand_chemistry=[record])
    assert result["success"], result


@pytest.mark.parametrize("change", ["none", "coordinates", "partial", "chemistry", "map", "deleted", "other"])
def test_binding_is_stable_across_output_reuse(tmp_path, change):
    from mdclaw.structure.ligand_identity import bind_map

    source, record, mapping = _input(tmp_path)
    sidecar = source.parent / "chain_identity_map.json"
    stored = bind_map(mapping, source, [record])
    sidecar.write_text(json.dumps(stored))
    if change in ("coordinates", "partial"):
        source.write_text("REMARK replaced\n" + source.read_text())
        if change == "partial":
            from mdclaw._common import sha256_file

            sidecar.write_text(json.dumps(dict(stored, merged_pdb_sha256=sha256_file(source))))
    elif change == "chemistry":
        record["smiles"] = "CC"
    elif change == "map":
        sidecar.write_text("[]")
    elif change == "deleted":
        sidecar.unlink()
    elif change == "other":
        other, record, alternate = _input(tmp_path, name="merge_2")
        other.write_text("REMARK second\n" + other.read_text())
        bind_map(alternate, other, [record])
    before = dict(record)
    result = extract_ligand(pdb_file=str(source), output_dir=str(tmp_path), ligand_chemistry=[record])
    assert record == before
    if change == "none":
        assert result["success"] and result["n_atoms"] == 2, result
        data = json.loads(Path(result["output_dir"], "chain_identity_map.json").read_text())
        assert data["merged_pdb_sha256"] != record["merged_pdb_sha256"]
    else:
        assert result["code"] == "abfe_ligand_not_found"
        assert not list(tmp_path.glob("ligand_leg*"))


@pytest.mark.parametrize("edit", ["rename", "replace"])
def test_chemistry_tracks_content_across_moves(tmp_path, edit):
    from mdclaw.structure.ligand_identity import bind_map

    source, record, mapping = _input(tmp_path)
    sdf = tmp_path / "input.sdf"
    sdf.write_text("ligand one")
    record["sdf_file"] = str(sdf)
    (source.parent / "chain_identity_map.json").write_text(json.dumps(bind_map(mapping, source, [record])))
    if edit == "replace":
        sdf.write_text("ligand two")
    else:
        record["sdf_file"] = str(sdf.rename(tmp_path / "moved.sdf"))
    result = extract_ligand(pdb_file=str(source), output_dir=str(tmp_path), ligand_chemistry=[record])
    assert result["success"] == (edit == "rename"), result


@pytest.mark.parametrize("fault", ["none", "different_record", "changed_chain", "changed_coordinates"])
def test_old_extracted_leg_uses_the_recorded_selection(tmp_path, fault):
    from mdclaw.fep.abfe import AbfeError, select_ligand_block
    from mdclaw.fep.tripeptide import _chain_identity_map

    prep = tmp_path / "nodes" / "prep_002"
    artifacts = prep / "artifacts"
    merged = artifacts / "merge" / "merged.pdb"
    merged.parent.mkdir(parents=True)
    parent = tmp_path / "nodes" / "prep_001" / "artifacts" / "complex.pdb"
    parent.parent.mkdir(parents=True)
    parent.write_text(_gol("D") + "END\n")
    atoms = _gol("D")
    if fault == "changed_coordinates":
        atoms = atoms.replace("1.000", "5.000")
    if fault == "changed_chain":
        atoms = _gol("B")
    merged.write_text("REMARK   1 MDCLAW extract_ligand C:GOL:492 from complex.pdb\n" + atoms + "TER\nEND\n")
    mapping = _chain_identity_map(merged, parent)
    (artifacts / "chain_identity_map.json").write_text(json.dumps(mapping))
    ligand = dict(residue_name="GOL", chain_id="Cxp", author_chain="C", resnum=492, net_charge=0)
    for node, body in [(parent.parent.parent, {"artifacts": {"merged_pdb": "artifacts/complex.pdb"}}),
                      (prep, {"artifacts": {"merged_pdb": "artifacts/merge/merged.pdb",
                                            "ligand_chemistry": [ligand]},
                              "parent_node_ids": ["prep_001"],
                              "metadata": {"tool": "extract_ligand", "ligand": ligand,
                                           "derived_from_prep_node_id": "prep_001"}})]:
        (node / "node.json").write_text(json.dumps(dict(body, status="completed", node_id=node.name, node_type="prep")))
    if fault == "different_record":
        ligand["author_chain"] = "A"
    if fault == "none":
        assert select_ligand_block(merged, ligand).key[0] == "D"
    else:
        with pytest.raises(AbfeError):
            select_ligand_block(merged, ligand)


@pytest.mark.parametrize("insertion,valid", [("A", False), ("B", True)])
def test_insertion_code_is_part_of_the_selected_address(tmp_path, insertion, valid):
    pdb = tmp_path / "input.pdb"
    pdb.write_text(_gol("A").replace(" 492 ", " 492B") + "END\n")
    record = dict(residue_name="GOL", chain_id="A", resnum=492, net_charge=0, insertion_code=insertion)
    result = extract_ligand(pdb_file=str(pdb), ligand_chemistry=[record], output_dir=str(tmp_path))
    assert result["success"] == valid, result


def test_other_chemistry_passed_to_amber_must_also_match(tmp_path):
    from mdclaw.fep.abfe import AbfeError, select_ligand_block
    from mdclaw.structure.ligand_identity import bind_map

    source, record, mapping = _input(tmp_path)
    other = dict(residue_name="DRG", chain_id="B", resnum=1, net_charge=0, smiles="CO")
    records = [record, other]
    (source.parent / "chain_identity_map.json").write_text(json.dumps(bind_map(mapping, source, records)))
    other["smiles"] = "CCC"
    with pytest.raises(AbfeError):
        select_ligand_block(source, record, records=records)


@pytest.mark.parametrize("change", ["reorder", "duplicate", "drop"])
def test_full_prep_chemistry_is_an_unordered_collection_with_multiplicities(tmp_path, change):
    from mdclaw.structure.ligand_identity import bind_map, read_map

    source, record, mapping = _input(tmp_path)
    other = dict(residue_name="DRG", chain_id="B", resnum=1, net_charge=0, smiles="CC")
    mapping = bind_map(mapping, source, [record, other])
    if change == "reorder":
        assert read_map(source, mapping, records=[other, record]) == mapping
    else:
        with pytest.raises(ValueError):
            read_map(source, mapping, records=[record, record] if change == "duplicate" else [record])
