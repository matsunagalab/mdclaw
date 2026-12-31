"""Site identity through mutation, membrane preparation and receipts."""

from pathlib import Path

import pytest

from mdclaw import sidechain_packer
from mdclaw._node import create_node, read_node
from mdclaw._receipt import build_receipt
from mdclaw.solvation import membrane
from mdclaw.structure import crystal_waters
from tests.test_crystal_waters import _job
from tests.test_mutation_polymer import _residue
from tests.test_protonation_method_alias import _prep_result


def test_isolated_amino_acid_ligand_is_not_a_peptide():
    protein = _residue(1, "SER", 119, 0)
    ligand = [line[:21] + "B" + line[22:] for line in _residue(6, "ARL", 204, 7)]
    sequence = sidechain_packer._peptide_sequence
    assert sequence(protein + ligand) == sequence(protein)
    with pytest.raises(sidechain_packer.HPackerExecutionError, match="ARL"):
        sequence(protein + _residue(6, "ARL", 120, 3.3))


def test_receipt_distinguishes_insertion_codes():
    result = _prep_result("pdb2pqr+propka", [
        dict(chain="A", resnum=106, state="CYM", icode=""),
        dict(chain="A", resnum=106, state="GLH", icode="A"),
    ], {})
    receipt = build_receipt(tool_name="prepare_complex", node_type="prep", result=result, node_mode=True)
    assert receipt["facts"]["protonation"]["non_fixed_states"] == ["CYMA106", "GLHA106A"]


@pytest.mark.parametrize("node_mode", [True, False])
def test_drop_water_after_alternate_selection(tmp_path, monkeypatch, node_mode):
    ions = "".join(
        f"HETATM{i:5d} MG  {alt}{name:>3} M 101    {x:8.3f}{0:8.3f}{0:8.3f}{occ:6.2f}{15:6.2f}          MG2+\n"
        for i, alt, name, x, occ in [(6, "A", "MG", 13, .3), (7, "B", "MG2", 13.3, .7)]
    )
    job, prep = _job(tmp_path, "\n".join(_residue(1, "ALA", 1, 0)) + "\nTER\n" + ions + "TER\n",
                     x=15.7, source="argument")

    def orient(*, protein_pdb, **kwargs):
        assert not crystal_waters.water_residue_indices(protein_pdb)
        assert "13.300" in Path(protein_pdb).read_text()
        return {"success": False, "code": "probe_stop", "errors": ["Stop before packing"]}

    monkeypatch.setattr(membrane.packmol_memgen_wrapper, "is_available", lambda: True)
    monkeypatch.setattr(membrane, "_orient_for_membrane", orient)
    if node_mode:
        node = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
        args = dict(job_dir=job, node_id=node)
    else:
        args = dict(pdb_file=str(Path(job, "nodes", prep, "artifacts", "merged.pdb")), output_dir=str(tmp_path))
    result = membrane.embed_in_membrane(**args, drop_crystal_waters=True, preoriented=False,
                                        membrane_backend="packmol-memgen", water_model="tip3p")
    assert result["code"] == "probe_stop"
    if node_mode:
        assert read_node(job, node)["status"] == "failed"


def test_free_ligand_sharing_author_chain_has_no_peptide_bond():
    protein = _residue(1, "SER", 119, 0)
    ligand = _residue(6, "ARL", 204, 15)
    sequence = sidechain_packer._peptide_sequence
    assert sequence(protein + ligand) == sequence(protein)
    assert sequence(ligand + protein) == sequence(protein)


def test_receipt_does_not_merge_numeric_insertions_or_drop_zero():
    result = _prep_result("pdb2pqr+propka", [
        dict(chain="A", resnum=0, state="CYM"),
        dict(chain="A", resnum=10, state="GLH", icode="6"),
        dict(chain="A", resnum=106, state="GLH"),
    ], {})
    receipt = build_receipt(tool_name="prepare_complex", node_type="prep", result=result, node_mode=True)
    assert receipt["facts"]["protonation"]["non_fixed_states"] == ["CYMA0", "GLHA10^6", "GLHA106"]
