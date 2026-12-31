"""A declared bond addresses two sites in retained source components."""

import copy
from pathlib import Path

import pytest

from mdclaw._node import read_node
from mdclaw.structure.disulfide import measure_disulfide_pairs
from tests.test_component_addressing import _bpti_copies
from tests.test_polymer_site_identity import _prep


def _pairs(label=None, *, form=True):
    def site(number):
        end = {"chain": "A", "resnum": number}
        if label:
            end["source_label_asym_id"] = label
        return end

    return [{"cys1": site(a), "cys2": site(b), "form_bond": form} for a, b in [(5, 55), (14, 38), (30, 51)]]


def _perturb_one_copy(tmp_path, label):
    import gemmi

    path = Path(_bpti_copies(tmp_path))
    doc = gemmi.cif.read_file(str(path))
    rows = doc.sole_block().find("_atom_site.", ["label_asym_id", "auth_seq_id", "label_atom_id", "Cartn_y"])
    atom, = [r for r in rows if (gemmi.cif.as_string(r[0]), r[1], r[2]) == (label, "5", "SG")]
    atom[3] = str(float(atom[3]) + 6)
    doc.write_file(str(path))
    return path


@pytest.mark.parametrize("selected", ["Axp", "Axp_2"])
def test_selected_copy_measures_its_own_bonds(tmp_path, selected):
    excluded = "Axp_2" if selected == "Axp" else "Axp"
    path = _perturb_one_copy(tmp_path, excluded)
    supplied = _pairs()
    before = copy.deepcopy(supplied)
    job, node, result = _prep(tmp_path, path, select_chains=[selected], disulfide_pairs=supplied)
    assert result["success"], result["errors"]
    assert supplied == before
    assert result["declared_disulfide_input_geometry"][0]["sg_sg_angstrom"] == pytest.approx(2.005, abs=0.002)
    assert read_node(job, node)["status"] == "completed"
    assert {p["cys1"]["source_label_asym_id"] for p in result["disulfide_bonds"]} == {selected}


def test_selected_unbonded_copy_is_refused_before_start(tmp_path):
    path = _perturb_one_copy(tmp_path, "Axp")
    job, node, result = _prep(tmp_path, path, select_chains=["Axp"], disulfide_pairs=_pairs())
    assert result["code"] == "declared_disulfide_unbonded_in_source"
    assert read_node(job, node)["status"] == "pending"


def test_unspecified_copy_never_uses_the_last_observation(tmp_path):
    path = _perturb_one_copy(tmp_path, "Axp_2")
    assert measure_disulfide_pairs(path, _pairs())[0]["sg_sg_angstrom"] is None
    assert measure_disulfide_pairs(path, _pairs("Axp"))[0]["geometry"] == "bonded"
    assert measure_disulfide_pairs(path, _pairs("Axp_2"))[0]["geometry"] == "not_formed"


@pytest.mark.parametrize("form", [True, False])
def test_ambiguous_declaration_needs_a_copy(tmp_path, form):
    job, node, result = _prep(tmp_path, _bpti_copies(tmp_path), disulfide_pairs=_pairs(form=form))
    assert result["code"] == "disulfide_site_not_selected"
    assert "source_label_asym_id" in result["next_action"]
    assert read_node(job, node)["status"] == "pending"


def test_a_declaration_cannot_cover_another_copy(tmp_path):
    job, node, result = _prep(tmp_path, _bpti_copies(tmp_path), disulfide_pairs=_pairs("Axp"))
    assert result["code"] == "detected_disulfides_suppressed"
    assert len(result["context"]["suppressed_disulfides"]) == 3
    assert "Axp_2" in result["next_action"]
    assert read_node(job, node)["status"] == "pending"


def test_explicit_copies_can_have_distinct_oxidation_states(tmp_path, monkeypatch):
    import importlib

    module = importlib.import_module("mdclaw.structure.prepare_complex")
    original = module.clean_protein
    per_chain = []

    def clean(**kwargs):
        per_chain.append([pair["form_bond"] for pair in kwargs["disulfide_pairs"]])
        return original(**kwargs)

    monkeypatch.setattr(module, "clean_protein", clean)
    pairs = _pairs("Axp") + _pairs("Axp_2", form=False)
    _, _, result = _prep(tmp_path, _bpti_copies(tmp_path), disulfide_pairs=pairs)
    assert result["success"], result["errors"]
    assert per_chain == [[True] * 3, [False] * 3]
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    for chain, expected in [("A", "CYX"), ("B", "CYS")]:
        assert [s[17:20] for s in lines if s[21:22] == chain and s[12:16].strip() == "SG"] == [expected] * 6


def test_reduced_pair_also_requires_selected_chains(tmp_path):
    pairs = _pairs("Axp") + [{"cys1": {"chain": "Z", "resnum": 1},
                             "cys2": {"chain": "Y", "resnum": 2}, "form_bond": False}]
    job, node, result = _prep(tmp_path, _bpti_copies(tmp_path), select_chains=["Axp"], disulfide_pairs=pairs)
    assert result["code"] == "disulfide_site_not_selected"
    assert read_node(job, node)["status"] == "pending"
