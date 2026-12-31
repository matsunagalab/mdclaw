"""Dummy terms must agree across legs and only validated hybrids are runnable."""

import json
from pathlib import Path

import pytest

from mdclaw.fep import build
from mdclaw.fep.analysis import check_legs_compatible
from tests import test_fep as fixtures


def test_different_chi1_changes_dummy_partition(tmp_path):
    def leg(name, sites):
        mapping, _, _, shared = fixtures.TestMapping()._map_ser_to(
            fixtures.LEU, "LEU", {"OG": 0, "HB2": 1, "HB3": 2}, sites)
        manifest = tmp_path / name
        manifest.write_text(json.dumps({"mapping": mapping.to_json()}))
        return {"mutation": {"label": "A:S2L"}, "hybrid_manifest_file": str(manifest)}, len(shared)

    folded, nf = leg("folded", {"CG": 0, "HB2": 1, "HB3": 2})
    unfolded, nu = leg("unfolded", {"HB3": 0, "HB2": 1, "CG": 2})
    assert (nf, nu) == (2, 1)
    mismatches, _ = check_legs_compatible(folded, unfolded)
    assert any("dummy" in m for m in mismatches)


def test_different_dummy_terms_same_partition():
    def leg(signature):
        return {"mutation": {"label": "A:S2L"}, "dummy_signature": signature}

    assert not check_legs_compatible(leg("abc"), leg("abc"))[0]
    assert check_legs_compatible(leg("abc"), leg("def"))[0]
    assert check_legs_compatible(leg("abc"), {})[0]


@pytest.mark.slow
@pytest.mark.parametrize("failure", ["fep_dummy_misplaced", "fep_endpoint_validation_failed", None])
def test_validation_before_publication(tmp_path, monkeypatch, failure):
    pytest.importorskip("openmmforcefields")
    from openmm import app

    top, pos = fixtures.TestHybridVacuum._peptide("LEU", tmp_path)
    pdb = tmp_path / "peptide.pdb"
    with pdb.open("w") as fh:
        app.PDBFile.writeFile(top, pos, fh, keepIds=True)
    if failure == "fep_dummy_misplaced":
        monkeypatch.setattr(build, "check_dummy_placement", lambda *args: dict(
            checked=True, passed=False, max_min_angle_deg=100, threshold_deg=60))
    elif failure:
        validate = build.validate_endpoints
        monkeypatch.setattr(build, "validate_endpoints", lambda *a, **kw: dict(validate(*a, **kw), passed=False))
    result = build.build_hybrid_system(
        mutation="A:L2A", pdb_file=str(pdb), output_dir=str(tmp_path / "out"), platform="Reference",
        n_windows=5, endstate_builder="openmm", forcefield_xml=["amber14-all.xml"])
    assert result.get("code") == failure, result
    path = Path(result["hybrid_manifest"])
    manifest = json.loads(path.read_text())
    if failure:
        assert not result["success"]
        assert not {"system_xml", "state_xml", "topology_pdb", "fep_protocol"} & result.keys()
        assert not any(list(path.parent.glob(pattern)) for pattern in (
            "*.system.xml", "*.state.xml", "*.topology.pdb", "fep_protocol.json", "amber_metadata.json"))
        assert manifest["success"] is False
        assert manifest["endpoint_validation"] and manifest["dummy_relaxation"]["placement"]
    else:
        assert result["success"]
        assert manifest["dummy_signature"]
        direct = {"protocol_file": result["fep_protocol"]}
        assert check_legs_compatible(direct, {"dummy_signature": "other"})[0]
        assert not check_legs_compatible(direct, {"dummy_signature": manifest["dummy_signature"]})[0]
