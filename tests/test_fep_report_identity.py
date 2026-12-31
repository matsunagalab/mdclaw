"""Comparison uses recorded evidence even when the original protocol is missing."""

import json
from pathlib import Path

import pytest

from mdclaw.fep.abfe import estimate_binding_dg
from mdclaw.fep.analysis import estimate_ddg
from mdclaw.fep.identity import leg_identity
from mdclaw.fep.protocol import build_protocol, windows_from_schedule
from tests.test_abfe import _leg_file, _restraint


@pytest.mark.parametrize("label", ["decouple:OTHER", "decouple:BNZ"])
def test_legacy_abfe_report_label_agrees_with_manifest(tmp_path, label):
    complex_path = Path(_leg_file(tmp_path, "complex", "complex", 5, boresch=_restraint().to_json()))
    solvent = _leg_file(tmp_path, "solvent", "solvent", 3)
    report = json.loads(complex_path.read_text())
    report["mutation"]["label"] = label
    complex_path.write_text(json.dumps(report))
    result = estimate_binding_dg(complex=str(complex_path), solvent=solvent, output_file=str(tmp_path / "binding.json"))
    if label == "decouple:BNZ":
        assert result["success"], result
    else:
        assert result.get("code") == "abfe_legs_invalid", result
        assert not (tmp_path / "binding.json").exists()


@pytest.mark.parametrize("other_label,legacy", [("A:L2A", False), ("B:L2A", False), ("A:L2A", True)])
@pytest.mark.parametrize("other_schedule", ["0,0.5,1", "0,0.1,1"])
@pytest.mark.parametrize("missing", [1, 2, 0])
def test_compare_stored_schedules(tmp_path, other_label, legacy, other_schedule, missing):
    paths = []
    for i, (label, schedule) in enumerate([("A:L2A", "0,0.5,1"), (other_label, other_schedule)]):
        protocol = build_protocol(mutation={"label": label}, windows=windows_from_schedule(schedule))
        proto_file = tmp_path / f"protocol{i}.json"
        if i >= missing:
            proto_file.write_text(json.dumps(protocol))
        report = dict(protocol_file=str(proto_file), mutation=protocol["mutation"], dG_kj_mol=8 + i,
                      n_states=3, temperature_kelvin=300, pressure_bar=None, ensemble="NVT")
        identity = leg_identity(report, protocol)
        report["leg_identity"] = {"protocol_sha256": identity["protocol_sha256"]} if legacy else identity
        path = tmp_path / f"report{i}.json"
        path.write_text(json.dumps(report))
        paths.append(str(path))
    result = estimate_ddg(*paths, output_file=str(tmp_path / "ddg.json"))
    if other_schedule == "0,0.5,1":
        assert result["success"], result
    else:
        assert result.get("code") == "fep_legs_incompatible", result
        assert not (tmp_path / "ddg.json").exists()
