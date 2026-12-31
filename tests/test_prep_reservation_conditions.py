"""An unavailable node never authorizes writes or an impossible prep retry."""

import json
from pathlib import Path

import pytest

from mdclaw._envelope import dag_context
from mdclaw._node import NodeAlreadyRunningError, complete_node, create_node, read_node
from mdclaw.node.failure import trace_failure
from mdclaw.node.lifecycle import reserve_during_validation
from mdclaw.node.owner import read_owner
from mdclaw.source_bundle import build_source_bundle, materialize_source_selection, write_source_bundle
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_md_run_guard import _cli
from tests.test_source_bundle import MULTI_MODEL_PDB
from tests.test_water_refusal_ownership import _other_owner
from tests.test_water_route_constraints import _zinc_study


def test_transient_lookup_miss_cannot_bypass_prep_reservation(tmp_path, monkeypatch):
    study = bootstrap_md_workflow(str(tmp_path / "study"), "Choose an NMR model", sampling_stage="fep")
    job, src = study["job_dir"], study["source_node_id"]
    root = Path(job, "nodes", src)
    pdb = root / "artifacts/nmr.pdb"
    pdb.write_text(MULTI_MODEL_PDB)
    bundle = build_source_bundle(source_type="pdb", source_id="NMR", structure_paths=[pdb], source_node_dir=root)
    file = write_source_bundle(root, bundle)
    complete_node(job, src, artifacts={"source_bundle": file})
    node = create_node(job, "prep")["node_id"]
    artifacts = Path(job, "nodes", node, "artifacts")
    materialize_source_selection(bundle_file=root / file, selection={"model_index": 1}, prep_artifacts_dir=artifacts)
    selection = artifacts / "source_selection.json"
    original = selection.read_bytes()
    real = Path.is_file
    misses = [artifacts.parent / "node.json"]

    def is_file(path):
        if path in misses:
            misses.remove(path)
            return False
        return real(path)

    with _other_owner(job, node) as owner:
        monkeypatch.setattr(Path, "is_file", is_file)
        with pytest.raises(NodeAlreadyRunningError):
            prepare_complex(job_dir=job, node_id=node, source_model_index=2, keep_waters="all")
        assert read_owner(job, node)["pid"] == owner.pid
        assert selection.read_bytes() == original


def test_missing_record_never_calls_producer_or_creates_node_directory(tmp_path):
    @reserve_during_validation
    def produce(job_dir=None, node_id=None):
        return {"success": True}

    assert produce()["success"]
    result = produce(job_dir=str(tmp_path), node_id="prep_404")
    assert result.get("code") == "node_missing"
    assert not (tmp_path / "nodes").exists()


@pytest.mark.parametrize("field,choices,value", [
    *(("keep_waters", "metal-site", v) for v in ("alll", "", ["all", "none"], True, None)),
    *(("solvent_type", "vacuum", v) for v in ("unknown", ["explicit", "implicit"], True, None)),
])
def test_invalid_fixed_water_choice_rejected_before_creation(tmp_path, field, choices, value, capsys):
    job = _zinc_study(tmp_path, "explicit")["job_dir"]
    index = Path(job, "progress.json")
    before = index.read_bytes()
    status, response = _cli(["create_node", "--job-dir", job, "--node-type", "prep",
                             "--parent-node-ids", "source_001", "--conditions",
                             json.dumps({field: value})], capsys)
    assert status == 1 and response["code"] == "invalid_parameter_value"
    assert field in response["next_action"] and choices in response["next_action"]
    assert not Path(job, "nodes", "prep_002").exists()
    assert index.read_bytes() == before


@pytest.mark.parametrize("mode", ["alll", "none", "metal-site", "all"])
def test_legacy_bad_water_condition_always_branches(tmp_path, mode, capsys):
    opts = _zinc_study(tmp_path, "explicit")
    job, node = opts["job_dir"], opts["node_id"]
    # Earlier versions accepted impossible fixed conditions and recorded a retry.
    path = Path(job, "nodes", node, "node.json")
    data = read_node(job, node)
    data["conditions"]["keep_waters"] = "alll"
    data["metadata"]["last_refusal"] = {"code": "invalid_parameter_value"}
    path.write_text(json.dumps(data))

    previous = dag_context(job, node, {})["next"]
    status, response = _cli(["--job-dir", job, "--node-id", node, "prepare_complex",
                             "--no-process-proteins", "--keep-waters", mode], capsys)
    assert status == 1 and read_node(job, node)["status"] == "pending"
    assert response["next"]["action"] == previous["action"] == "branch"
    assert "keep_waters" in response["next_action"] and "Retry this pending" not in response["next_action"]
    trace = trace_failure(job, node)
    assert not trace["can_retry_same_node"]
    assert trace["next_commands"] == [previous["create_command"]] == [response["next"]["create_command"]]
    assert "--parent-node-ids source_001" in previous["create_command"]
