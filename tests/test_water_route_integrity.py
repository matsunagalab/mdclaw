"""A topology cannot turn retained waters into membrane waters by changing routes."""

import json
from pathlib import Path

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw._receipt import option_lines
from mdclaw.amber.build_system import build_amber_system
from mdclaw.openmm_system.build import build_openmm_system
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_waters import _job, _water
from tests.test_water_route_constraints import _zinc_study


def _membrane_case(tmp_path, origin, *, drop=False):
    job, prep = _job(tmp_path, "", x=2.4, source="argument")
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    directory = Path(job, "nodes", solv, "artifacts")
    directory.mkdir(exist_ok=True)
    box = directory / "solvated.pdb"
    box.write_text(("" if drop else _water(1, 2.4)) + _water(2, 7) + "END\n")
    info = {
        "water_model": "tip3p", "box_dimensions": dict(box_a=32, box_b=32, box_c=32),
        "crystal_waters": ({"count": 0, "dropped": 1} if drop else {"count": 1, "residue_indices": [0]}),
    }
    complete_node(job, solv, artifacts={"solvated_pdb": str(box)},
                  metadata={**info, "is_membrane": origin == "parent"})
    name = "membrane_metadata.json" if origin == "filename" else "solvation_metadata.json"
    if origin == "parameters":
        info["parameters"] = {"is_membrane": True}
    elif origin == "bundle":
        info["is_membrane"] = True
    (directory / name).write_text(json.dumps({**info, "success": True, "output_file": box.name}))
    return job, prep, solv, box


@pytest.mark.parametrize("builder", ["amber", "openmm"])
@pytest.mark.parametrize("origin", ["parent", "filename", "parameters", "bundle"])
def test_membrane_identity_prevents_carrying_waters_into_topology(tmp_path, builder, origin):
    job, prep, solv, box = _membrane_case(tmp_path, origin)
    if origin == "parent":
        topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
        options = {"job_dir": job, "node_id": topo}
    else:
        options = {"pdb_file": str(box), "output_dir": str(tmp_path / "topo")}
    if builder == "amber":
        # A local override cannot remove the parent or portable record's membrane identity.
        result = build_amber_system(**options, is_membrane=False, minimize_max_iterations=1,
                                    pablo_auto_download=False)
    else:
        result = build_openmm_system(**options, forcefield_xml=["amber14/tip3p.xml"], minimize=False,
                                     pablo_auto_download=False)
    assert result.get("code") == "crystal_waters_route_unsupported", result.get("errors")
    assert not result.get("system_xml") and "--drop-crystal-waters" in result["next_action"]
    if origin == "parent":
        assert read_node(job, topo)["status"] == "pending"
        assert result["recovery_branch"]["parents"] == [prep]
        assert result["recovery_branch"]["node_type"] == "solv"


@pytest.mark.parametrize("parent", ["prep", "solv"])
def test_explicit_membrane_flag_checks_retention_before_topology(tmp_path, parent):
    job, prep, solv, _ = _membrane_case(tmp_path, "ordinary")
    node = create_node(job, "topo", parent_node_ids=[prep if parent == "prep" else solv])["node_id"]
    result = build_amber_system(job_dir=job, node_id=node, is_membrane=True, minimize_max_iterations=1,
                                box_dimensions=dict(box_a=32, box_b=32, box_c=32), pablo_auto_download=False)
    assert result.get("code") == "crystal_waters_route_unsupported", result.get("errors")
    assert read_node(job, node)["status"] == "pending"
    assert "--drop-crystal-waters" in result["next_action"]


@pytest.mark.parametrize("origin,drop", [("ordinary", False), ("parent", True)])
def test_membrane_check_accepts_ordinary_water_or_recorded_removal(tmp_path, origin, drop):
    job, _, solv, _ = _membrane_case(tmp_path, origin, drop=drop)
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    result = build_openmm_system(job_dir=job, node_id=node, forcefield_xml=["amber14/tip3p.xml"],
                                 minimize=False, pablo_auto_download=False)
    assert result["success"], result.get("errors")


@pytest.mark.parametrize("regime", ["implicit", "vacuum", "membrane", "explicit"])
@pytest.mark.parametrize("invalid", ["{", '{"plan": false}'])
def test_linked_plan_checked_before_solvent_route(tmp_path, regime, invalid):
    opts = _zinc_study(tmp_path, regime)
    path = tmp_path / "study" / "study_plan.json"
    original = path.read_text()
    path.write_text(invalid)
    result = prepare_complex(**opts)
    assert result.get("code") == "study_plan_invalid", result.get("errors")
    assert read_node(opts["job_dir"], opts["node_id"])["status"] == "pending"
    assert result["next_action"]
    path.write_text(original)
    retried = prepare_complex(**opts)
    assert retried["success"], retried.get("errors")
    assert retried["keep_waters"] == ("metal-site" if regime == "explicit" else "none")


@pytest.mark.parametrize("requested,status", [
    ("metal_site", "applied"), (" METAL_SITE ", "applied"), ("metal-site", "applied"), ("none", "changed"),
])
def test_keep_waters_receipt_compares_canonical_modes(requested, status):
    options, _ = option_lines({"keep_waters": "metal-site"}, {"keep_waters": requested},
                             node_type="prep", node_mode=True)
    assert options == [{"name": "keep_waters", "requested": requested, "effective": "metal-site", "status": status}]
