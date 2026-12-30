"""A retry is useful only if the node can accept a valid correction."""

import json
import shlex
from pathlib import Path

import pytest

from mdclaw._envelope import dag_context
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.fep.abfe import build_decoupled_system
from mdclaw.fep.build import build_hybrid_system
from mdclaw.node.failure import trace_failure
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_inputs import _fep_study
from tests.test_crystal_waters import _water


def _check_recovery(job, node, result, *, branch):
    assert read_node(job, node)["status"] == "pending"
    trace = trace_failure(job, node)
    advice = dag_context(job, node, {})["next"]
    assert trace["can_retry_same_node"] is not branch
    assert advice["action"] == ("branch" if branch else "run")
    if branch:
        assert result["retry_same_node"] is False
        assert all("no new node" not in hint.lower() for hint in result.get("hints", []))
        assert trace["next_commands"] == [advice["create_command"]] == [result["next_command"]]
        original = read_node(job, node)
        assert shlex.split(result["next_command"])[-4:] == [
            "--node-type", original["node_type"], "--parent-node-ids", *original["parent_node_ids"]]


@pytest.mark.parametrize("fixed,requested", [("all", None), ("metal-site", "none"), ("none", "all")])
def test_fep_prep_recovery_uses_the_allowed_modes(tmp_path, fixed, requested):
    _, path = _fep_study(tmp_path)
    job = str(path)
    node = create_node(job, "prep", conditions={"keep_waters": fixed})["node_id"]
    result = prepare_complex(job_dir=job, node_id=node, keep_waters=requested)
    _check_recovery(job, node, result, branch=fixed != "none")
    assert "--keep-waters none" in result["next_action"]
    if fixed == "none":
        retried = prepare_complex(job_dir=job, node_id=node, keep_waters="none")
        assert retried["success"] and read_node(job, node)["status"] == "completed"


def _tip3p_parent(tmp_path):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    complete_node(job, prep, artifacts={})
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    artifacts = Path(job, "nodes", solv, "artifacts")
    artifacts.mkdir(exist_ok=True)
    (artifacts / "solvated.pdb").write_text(_water(1, 10) + "END\n")
    (artifacts / "box_dimensions.json").write_text(json.dumps(dict(box_a=35, box_b=35, box_c=35)))
    complete_node(job, solv, artifacts={"solvated_pdb": "artifacts/solvated.pdb",
                                        "box_dimensions": "artifacts/box_dimensions.json"},
                  metadata={"water_model": "tip3p", "crystal_waters": {"count": 0}})
    return job, solv


@pytest.mark.parametrize("builder,options", [
    (build_hybrid_system, {"mutation": "A:A1G"}),
    (build_decoupled_system, {}),
])
@pytest.mark.parametrize("fixed,requested", [("opc", "opc"), ("opc", None), ("tip3p", "opc"), (None, "opc")])
def test_alchemical_model_recovery_checks_parent_and_conditions(tmp_path, builder, options, fixed, requested):
    job, solv = _tip3p_parent(tmp_path)
    conditions = {"water_model": fixed} if fixed else {}
    node = create_node(job, "topo", parent_node_ids=[solv], conditions=conditions)["node_id"]
    result = builder(job_dir=job, node_id=node, water_model=requested, **options)
    assert result.get("code") == "solvation_topology_water_model_mismatch"
    _check_recovery(job, node, result, branch=fixed == "opc")
    assert "tip3p" in result["next_action"] and "build_amber_system" not in result["next_action"]
    if fixed != "opc":
        assert builder.__name__ in result["next_action"]
