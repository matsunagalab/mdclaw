"""Corrupt artifacts are rejected before requesting an OpenMM Context."""

import json

import pytest

from mdclaw.fep.identity import FepRunError, leg_identity, write_manifest
from mdclaw.fep.protocol import build_protocol, load_protocol, windows_from_schedule
from mdclaw.fep.run import run_fep


def _build(tmp_path):
    files = {"system_xml": tmp_path / "system.xml", "fep_protocol": tmp_path / "fep_protocol.json",
             "hybrid_manifest": tmp_path / "hybrid_manifest.json"}
    files["system_xml"].write_text("example")
    mutation = {"label": "A:L2A"}
    write_manifest(files, {"mutation": mutation}, build_protocol(
        mutation=mutation, windows=windows_from_schedule("0,0.5,1")))
    return files


@pytest.mark.parametrize("edit", ["system", "schedule", None])
def test_builder_binds_system_and_schedule(tmp_path, edit):
    files = _build(tmp_path)
    protocol = load_protocol(files["fep_protocol"])
    if edit == "schedule":
        protocol["windows"][1]["parameters"]["fep_core"] = 0.1
    if edit == "system":
        files["system_xml"].write_text("second")
    paths = dict(system_xml_file=str(files["system_xml"]), fep_protocol_file=str(files["fep_protocol"]))
    if edit:
        with pytest.raises(FepRunError, match="sha256"):
            leg_identity(paths, protocol)
    else:
        assert leg_identity(paths, protocol)["mutation"] == "A:L2A"


@pytest.mark.parametrize("where,change", [
    ("fep_protocol", {"mutation": "bad"}),
    ("fep_protocol", {"windows": ["bad"]}),
    ("fep_protocol", {"transformation": "bad"}),
    ("fep_protocol", {"global_parameters": [{}]}),
    ("hybrid_manifest", {"dummy_relaxation": {"placement": "bad"}}),
    ("hybrid_manifest", {"mapping": {"unique_old": 0, "unique_new": []}}),
    ("hybrid_manifest", {"charge_correction_detail": "bad"}),
    ("hybrid_manifest", {"endpoint_validation": "bad"}),
])
def test_malformed_artifact_is_structured_refusal(tmp_path, where, change):
    files = _build(tmp_path)
    path = files[where]
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    result = run_fep(system_xml_file=str(files["system_xml"]), fep_protocol_file=str(files["fep_protocol"]),
                     topology_pdb_file=str(tmp_path / "unused.pdb"), platform="Reference", output_dir=str(tmp_path / "out"))
    assert result.get("code") == ("fep_protocol_invalid" if where == "fep_protocol" else "fep_hybrid_topology_required")
    assert "unused.pdb" not in str(result["errors"])
