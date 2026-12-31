"""Ambiguous hydrogens must not be assigned to a water by accident."""

import pytest

from mdclaw.amber.content_detection import validate_pdb_ion_identities
from tests.test_site_partition_roundtrip import _alt_water
from tests.test_water_source_identity import _source


@pytest.mark.parametrize("label", ["A", " "])
def test_repeated_water_with_unassignable_hydrogens_is_refused(tmp_path, label):
    first = _alt_water("HOH", label, 2.4, 1)
    second = _alt_water("HOH", label, -2.4, 1)
    # Two oxygens, only one H1. There is no complete one-to-one mapping.
    source = _source(tmp_path, first + second.splitlines(keepends=True)[0], ".pdb")
    result = validate_pdb_ion_identities(source)
    assert result and result["code"] == "invalid_parameter_value"
    assert "Ambiguous" in result["message"] and "residue" in result["next_action"]


def test_shared_atom_cannot_duplicate_a_labelled_hydrogen(tmp_path):
    a = _alt_water("HOH", "A", 2.4, .8).splitlines(keepends=True)
    b = _alt_water("HOH", "B", 2.6, .2).splitlines(keepends=True)
    shared = a[1][:16] + " " + a[1][17:]
    source = _source(tmp_path, "".join(a + b + [shared]), ".pdb")
    refusal = validate_pdb_ion_identities(source)
    assert refusal and refusal["code"] == "invalid_parameter_value"
    assert "shared" in refusal["next_action"]


@pytest.mark.parametrize("blank_first", [False, True])
def test_shared_and_labelled_companions_resolve_at_distinct_oxygen_sites(tmp_path, blank_first):
    from mdclaw.solvation.preflight import SolutePositions

    pair = _alt_water("HOH", "A", 2.4, .8) + _alt_water("HOH", "B", 2.6, .2)
    single = _alt_water("HOH", " ", -2.4, 1)
    source = _source(tmp_path, (single + pair if blank_first else pair + single), ".pdb")
    assert validate_pdb_ion_identities(source) is None
    with SolutePositions(source).path() as chosen:
        ys = [float(line[38:46]) for line in chosen.read_text().splitlines() if line.startswith("HETATM")]
    assert sorted(ys) == pytest.approx(sorted([2.4, 3.157, 1.643, -2.4, -1.643, -3.157]))
