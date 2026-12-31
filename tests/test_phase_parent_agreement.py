"""An MBAR phase breakdown must be supported by all sampled parents."""

import json
from itertools import permutations
from pathlib import Path

import pytest

from mdclaw.fep.abfe import _protocol, abfe_windows
from mdclaw.fep.analysis import analyze_fep
from tests.test_fep import _harmonic_windows


def _binding_protocol():
    schedules = {"elec_lambdas": [1., 0.], "sterics_lambdas": [1., 0.], "restraint_lambdas": [0., .5, 1.]}
    return _protocol({"residue_name": "LIG"}, "complex", *abfe_windows(*schedules.values()), .5, schedules)


@pytest.mark.parametrize("change", ["bounds", "named", "name", "implicit_default"])
def test_partition_does_not_depend_on_first_parent(tmp_path, change):
    pytest.importorskip("pymbar")
    files, path, _ = _harmonic_windows(tmp_path, split_nodes=True)
    if change in ("named", "name"):
        path.write_text(json.dumps(_binding_protocol()))
    other = json.loads(path.read_text())
    if change == "bounds":
        other["phase_bounds"] = [.5, .75]
    elif change == "named":
        first, second = other["phases"][:2]
        first["lambda_hi"] = second["lambda_lo"] = .25
        first["last_window"] = second["first_window"] = 1
    elif change == "name":
        other["phases"][0]["name"] = "alternate"
    else:
        other.pop("phase_bounds")
    alternate = tmp_path / "alternate.json"
    alternate.write_text(json.dumps(other))
    files[1].write_text(json.dumps({**json.loads(files[1].read_text()), "fep_protocol_file": str(alternate)}))
    inputs = {p: p.read_bytes() for p in [*files, path, alternate]}
    reports = []
    for parents in permutations(map(str, files)):
        result = analyze_fep(list(parents), output_dir=str(tmp_path), subsample=False, discard_fraction=0)
        assert result["success"], result
        report = json.loads(Path(result["fep_result"]).read_text())
        assert report["phases"] == result["phases"]
        reports.append(report)
    for key in ("dG_kj_mol", "dG_error_kj_mol", "phases", "warnings"):
        assert reports[0][key] == reports[1][key]
    assert reports[0]["dG_kj_mol"] == pytest.approx(1.7056276344)
    if change == "implicit_default":
        assert len(reports[0]["phases"]) == 3
    else:
        assert not reports[0]["phases"]
        assert any("phase" in w.lower() and "parent" in w.lower() for w in reports[0]["warnings"])
    assert all(p.read_bytes() == content for p, content in inputs.items())


@pytest.mark.parametrize("field", ["first_window", "last_window"])
def test_single_named_partition_requires_consistent_declared_windows(tmp_path, field):
    pytest.importorskip("pymbar")
    files, path, _ = _harmonic_windows(tmp_path)
    protocol = _binding_protocol()
    protocol["phases"][1][field] = 1
    path.write_text(json.dumps(protocol))
    result = analyze_fep(list(map(str, files)), output_dir=str(tmp_path), subsample=False, discard_fraction=0)
    assert result["success"] and result["dG_kj_mol"] == pytest.approx(1.7056276344)
    assert not result["phases"]
    assert any("phase" in w.lower() and "unavailable" in w.lower() for w in result["warnings"])
