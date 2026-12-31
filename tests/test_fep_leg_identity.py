"""The same leg must be sampled across both extension and MBAR pooling."""

import json

import pytest

from mdclaw.fep.analysis import FepAnalysisError, collect_windows
from mdclaw.fep.run import run_fep
from tests.test_fep import _harmonic_windows


def _leg(directory, signature="a", counts=3, xml="system", mutation="A:L99A", **flags):
    directory.mkdir()
    indexes, protocol, _ = _harmonic_windows(directory)
    data = json.loads(protocol.read_text())
    data["mutation"]["label"] = mutation
    protocol.write_text(json.dumps(data))
    system = directory / "system.xml"
    system.write_text(xml)
    manifest = {"dummy_signature": signature, "mapping_summary": {"n_unique_old": counts, "n_unique_new": 1}}
    (directory / "hybrid_manifest.json").write_text(json.dumps({**manifest, **flags}))
    index = indexes[0]
    index.write_text(json.dumps({**json.loads(index.read_text()), "system_xml_file": str(system)}))
    return str(index), dict(system_xml_file=str(system), fep_protocol_file=str(protocol),
                            topology_pdb_file=str(directory / "unused.pdb"), platform="Reference")


@pytest.mark.parametrize("change", [dict(signature="b"), dict(signature=None, counts=4),
                                    dict(xml="other"), dict(mutation="A:L99S")])
def test_leg_identity(tmp_path, change):
    old, _ = _leg(tmp_path / "parent", signature=None if "counts" in change else "a")
    new, kwargs = _leg(tmp_path / "child", **change)
    result = run_fep(**kwargs, restart_windows_file=old)
    assert result["code"] == "fep_windows_incompatible", result
    with pytest.raises(FepAnalysisError) as exc:
        collect_windows([old, new])
    assert exc.value.code == "fep_windows_incompatible"


def test_pooling_checks_signatures_before_mbar(tmp_path):
    old, _ = _leg(tmp_path / "parent")
    new, _ = _leg(tmp_path / "child", signature="different")
    with pytest.raises(FepAnalysisError, match="dummy"):
        collect_windows([old, new])


@pytest.mark.parametrize("flags", [dict(endpoint_validation={"passed": False}),
                                   dict(dummy_relaxation={"placement": {"checked": True, "passed": False}})])
def test_preexisting_rejected_build(tmp_path, flags):
    old, kwargs = _leg(tmp_path / "rejected", **flags)
    result = run_fep(**kwargs)
    assert result["code"] == "fep_hybrid_topology_required" and "manifest" in str(result["errors"])
    with pytest.raises(FepAnalysisError):
        collect_windows([old])


def test_identical_files_can_move(tmp_path):
    a, _ = _leg(tmp_path / "a")
    b, _ = _leg(tmp_path / "b")
    assert len(collect_windows([a, b])["windows"][0]) == 2
