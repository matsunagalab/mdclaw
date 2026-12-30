"""Topology input integrity, dry builds and recovery from immutable wet parents."""

import json
import shlex
import shutil
from pathlib import Path

import pytest

from mdclaw._common import sha256_file
from mdclaw._envelope import dag_context
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.amber.build_system import build_amber_system
from mdclaw.fep.abfe import build_decoupled_system
from mdclaw.fep.build import build_hybrid_system
from mdclaw.node.failure import trace_failure
from mdclaw.openmm_system.build import build_openmm_system
from mdclaw.solvation.membrane import embed_in_membrane
from mdclaw.structure import crystal_waters as cw
from tests.test_crystal_water_contracts import _box
from tests.test_crystal_waters import _job, _water
from tests.test_openmm_system_server import _hydrogenated_dipeptide


def _assert_branch(job, node, result):
    assert read_node(job, node)["status"] == "pending"
    assert result.get("retry_same_node") is False, result
    assert not any("no new node" in h.lower() for h in result.get("hints", []))
    assert dag_context(job, node, {})["next"]["action"] == "branch"
    trace = trace_failure(job, node)
    assert not trace["can_retry_same_node"]
    assert all(o["action"] != "run_node" for o in trace["recovery_options"])


def test_fixed_membrane_removal_requires_another_solv(tmp_path):
    job, _, _ = _box(tmp_path)
    node = create_node(job, "solv", parent_node_ids=["prep_001"],
                       conditions={"drop_crystal_waters": False})["node_id"]
    r = embed_in_membrane(job_dir=job, node_id=node, water_model="opc")
    assert r.get("code") == "crystal_waters_tool_unsupported"
    _assert_branch(job, node, r)
    assert "--drop-crystal-waters" in r["next_action"]
    assert "same" not in r["next_action"]
    command = shlex.split(r["next_command"])
    assert command[command.index("--node-type") + 1] == "solv"
    assert command[command.index("--parent-node-ids") + 1] == "prep_001"


@pytest.mark.parametrize("tool, conditions, options", [
    (build_hybrid_system, {}, {"mutation": "A:A1G"}),
    (build_decoupled_system, {}, {}),
    (build_openmm_system, {"nonbonded_method": "NoCutoff"}, {}),
    (build_amber_system, {"implicit_solvent": "OBC2"}, {}),
])
def test_topology_cannot_change_parent_water_retention(tmp_path, tool, conditions, options):
    job, solv, _ = _box(tmp_path)
    parent = "prep_001" if conditions else solv
    node = create_node(job, "topo", parent_node_ids=[parent], conditions=conditions)["node_id"]
    r = tool(job_dir=job, node_id=node, **conditions, **options)
    assert r.get("code") == ("crystal_waters_route_unsupported" if conditions
                             else "crystal_waters_tool_unsupported")
    assert "--keep-waters none" in r["next_action"]
    _assert_branch(job, node, r)


def test_wet_derived_prep_recovery_branches_from_source_in_current_job(tmp_path):
    job = str(tmp_path / "job")
    src = create_node(job, "source")["node_id"]
    complete_node(job, src, artifacts={})
    job, first = _job(tmp_path, "", source="argument")
    child = create_node(job, "prep", parent_node_ids=[first])["node_id"]
    before = Path(job, "nodes", first, "artifacts")
    after = Path(job, "nodes", child, "artifacts")
    after.mkdir(parents=True, exist_ok=True)
    for name in ["merged.pdb", "crystal_waters.json"]:
        shutil.copyfile(before / name, after / name)
    complete_node(job, child, artifacts={"merged_pdb": "artifacts/merged.pdb",
                                         "crystal_waters": "artifacts/crystal_waters.json"})
    topo = create_node(job, "topo", parent_node_ids=[child])["node_id"]
    result = build_openmm_system(job_dir=job, node_id=topo, nonbonded_method="NoCutoff")
    assert result.get("code") == "crystal_waters_route_unsupported"
    copied = str(shutil.copytree(job, tmp_path / "another job"))
    command = dag_context(copied, topo, {})["next"]["create_command"]
    assert shlex.split(command) == ["mdclaw", "create_node", "--job-dir", copied, "--node-type", "prep",
                                    "--parent-node-ids", src]
    assert trace_failure(copied, topo)["next_commands"] == [command]


@pytest.mark.parametrize("direct", [False, True])
def test_periodic_amber_checks_identity_before_using_water_ordinals(tmp_path, direct):
    job, solv, pdb = _box(tmp_path)
    metadata = pdb.parent / "solvation_metadata.json"
    metadata.write_text(json.dumps({**json.loads(metadata.read_text()), "output_pdb_sha256": sha256_file(pdb)}))
    dims = {"box_a": 32, "box_b": 32, "box_c": 32}
    (pdb.parent / "box_dimensions.json").write_text(json.dumps(dims))
    assert cw.topology_water_count(pdb, None, None) == 1
    # All residue labels, positions and counts still match. Only order differs.
    pdb.write_text(pdb.read_text().replace(_water(1, 2.4) + _water(2, 8), _water(2, 8) + _water(1, 2.4)))
    assert sha256_file(pdb) != json.loads(metadata.read_text())["output_pdb_sha256"]
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    args = (dict(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), box_dimensions=dims)
            if direct else dict(job_dir=job, node_id=node))
    r = build_amber_system(**args, water_model="tip3p", forcefield="ff14SB",
                           minimize_max_iterations=1, pablo_auto_download=False)
    assert r.get("code") == "crystal_water_record_invalid", r.get("errors")
    assert "differs" in r["message"] and r["next_action"]
    if not direct:
        assert read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("alias", ["H2O", "TIP3", "SPC", "OPC", "T5P"])
@pytest.mark.parametrize("tool", [build_amber_system, build_openmm_system])
def test_gb_removes_all_recorded_water_aliases(tmp_path, tool, alias):
    job, prep = _job(tmp_path, _hydrogenated_dipeptide(tmp_path).read_text(), x=9)
    pdb = Path(job, "nodes", prep, "artifacts", "merged.pdb")
    pdb.write_text(pdb.read_text().replace("WAT ", f"{alias:<4}"))
    assert cw.topology_water_count(pdb, None, None) == 1
    before = pdb.read_bytes()
    options = (dict(forcefield_xml=["amber14-all.xml", "amber14/tip3p.xml", "implicit/obc2.xml"],
                    nonbonded_method="NoCutoff", minimize=False) if tool is build_openmm_system
               else dict(water_model="tip3p", forcefield="ff14SB", minimize_max_iterations=1))
    result = tool(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), implicit_solvent="OBC2",
                  pablo_auto_download=False, **options)
    assert result["success"], result.get("errors")
    assert not cw.water_residue_indices(result["topology_pdb"])
    assert result["crystal_waters"] == {"count": 0, "dropped": 1}
    assert "CustomGBForce" in Path(result["system_xml"]).read_text()
    assert pdb.read_bytes() == before


@pytest.mark.parametrize("tool,conditions", [
    (build_openmm_system, {"nonbonded_method": "NoCutoff"}),
    (build_openmm_system, {"forcefield_xml": ["implicit/obc2.xml"]}),
    (build_openmm_system, {"forcefield_xml": ["tip5p.xml"]}),
    (build_amber_system, {"implicit_solvent": "OBC2"}),
    (build_amber_system, {"water_model": "opc"}),
])
def test_fixed_topology_option_conflicts_with_existing_box(tmp_path, tool, conditions):
    job, solv, pdb = _box(tmp_path)
    (pdb.parent / "box_dimensions.json").write_text(json.dumps({"box_a": 32, "box_b": 32, "box_c": 32}))
    node = create_node(job, "topo", parent_node_ids=[solv], conditions=conditions)["node_id"]
    result = tool(job_dir=job, node_id=node, **conditions)
    assert result.get("code") in {"crystal_waters_route_unsupported", "implicit_solvent_explicit_box_conflict",
                                  "solvation_topology_water_model_mismatch"}
    _assert_branch(job, node, result)
    assert shlex.split(result["next_command"])[-4:] == ["--node-type", "topo", "--parent-node-ids", solv]
