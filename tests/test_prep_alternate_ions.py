"""Keep source site partitions until prep has resolved component selection."""

from pathlib import Path

import gemmi
import pytest

from mdclaw._node import read_node
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_direct_site_conservation import _metal
from tests.test_water_source_identity import _job, _source


def _deposit(tmp_path, fmt, *, case=None, alias=False):
    first = _metal("MG", "A", "MG", 2)
    second = _metal("MG2", "B", "MG", 2) if alias else _metal("ZN", "B", "ZN", 2)
    if case == "atom":
        first = first[:12] + "MG2 " + first[16:]
        second = _metal("MG", "B", "MG", 2)
    elif case == "ter":
        first += "TER\n"
    elif case == "icode":
        second = second[:26] + "A" + second[27:]
    elif case == "blank":
        first, second = (r[:16] + " " + r[17:] for r in (first, second))
    elif case in ("implicit", "other-chain"):
        source = Path(__file__).parent / "data" / "6kuy_trp99_piece1.pdb"
        peptide = "".join(row for row in source.read_text().splitlines(keepends=True)
                          if row.startswith("ATOM") and 103 <= int(row[22:26]) <= 107)
        first = peptide + "TER\n" + first
    path = _source(tmp_path, first + second, fmt)
    if fmt == ".cif" and case != "labels":
        doc = gemmi.cif.read(str(path))
        labels = doc.sole_block().find_values("_atom_site.label_asym_id")
        labels[len(labels) - 1] = labels[len(labels) - 2]
        doc.write_file(str(path))
    return path


@pytest.mark.parametrize("fmt", [".pdb", ".cif"])
def test_prep_refuses_retained_mixed_altloc_across_residue_names(tmp_path, fmt):
    job, prep = _job(tmp_path, _deposit(tmp_path, fmt))
    result = prepare_complex(job_dir=job, node_id=prep, include_types=["ion"])
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert "altloc" in result["next_action"] and not result.get("merged_pdb")
    assert read_node(job, prep)["status"] == "pending"


@pytest.mark.parametrize("fmt", [".pdb", ".cif"])
@pytest.mark.parametrize("alias", ["atom", "residue"])
def test_prep_selects_one_alias_by_quality(tmp_path, fmt, alias):
    job, prep = _job(tmp_path, _deposit(tmp_path, fmt, alias=True, case=alias))
    result = prepare_complex(job_dir=job, node_id=prep, include_types=["ion"])
    assert result["success"], result.get("errors")
    rows = Path(result["merged_pdb"]).read_text().splitlines()
    assert [float(r[30:38]) for r in rows if r.startswith("HETATM")] == [14]


@pytest.mark.parametrize("case,expected", [
    ("ter", 2), ("icode", 2), ("blank", 2), ("labels", 2),
    ("one-label", 1), ("implicit", 0), ("other-chain", 0),
])
def test_prep_separates_partitions_and_respects_selection(tmp_path, case, expected):
    fmt = ".cif" if case == "labels" else ".pdb"
    job, prep = _job(tmp_path, _deposit(tmp_path, fmt, case=case))
    options = {"one-label": {"select_chains": ["Mx2"]},
               "implicit": {"solvent_type": "implicit"}, "other-chain": {"select_chains": ["A"]}}
    result = prepare_complex(job_dir=job, node_id=prep, include_types=["ion", "protein"],
                             cap_termini=False, **options.get(case, {}))
    assert result["success"], result.get("errors")
    assert len(result["retained_ion_files"]) == expected
