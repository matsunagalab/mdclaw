"""Crystal water refusals respect the current job and its execution owner."""

import json
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from mdclaw._envelope import dag_context
from mdclaw._node import NodeAlreadyRunningError, complete_node, create_node, read_node, record_node_failure
from mdclaw.node.failure import trace_failure
from mdclaw.node.owner import read_owner
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _box
from tests.test_crystal_water_inputs import _fep_study
from tests.test_md_run_guard import _cli


@contextmanager
def _other_owner(job, node, *, pending=False):
    # A separate process owns the stage while the second CLI fails preflight.
    method = "_claim_node" if pending else "begin_node"
    start = (f"import sys; from mdclaw.node.lifecycle import {method}; {method}(*sys.argv[1:]); "
             "print('ready', flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", start, job, node],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:
        assert owner.stdout.readline().strip() == "ready"
        yield owner


@pytest.mark.parametrize(("tool", "kind", "parent", "args"), [
    ("prepare_complex", "prep", "source_001", ["--keep-waters", "all"]),
    ("embed_in_membrane", "solv", "prep_001", ["--water-model", "opc"]),
    ("build_amber_system", "topo", "prep_001", ["--implicit-solvent", "OBC2"]),
    ("build_hybrid_system", "topo", "solv_001", ["--mutation", "A:A1G"]),
    ("build_decoupled_system", "topo", "solv_001", []),
])
def test_second_water_refusal_cannot_fail_live_stage(tmp_path, capsys, tool, kind, parent, args):
    job = str(_fep_study(tmp_path)[1]) if kind == "prep" else _box(tmp_path)[0]
    node = create_node(job, kind, parent_node_ids=[parent])["node_id"]
    with _other_owner(job, node) as owner:
        before = read_node(job, node)
        code, out = _cli(["--job-dir", job, "--node-id", node, tool, *args], capsys)
        assert owner.poll() is None and before["status"] == "running"
        assert read_node(job, node) == before
        assert read_owner(job, node)["pid"] == owner.pid
        assert not Path(job, "nodes", node, "artifacts", "failure").exists()
        assert code == 1 and out["code"] == "node_already_running"


def test_failure_recorder_respects_pending_reservation(tmp_path):
    _, path = _fep_study(tmp_path)
    job = str(path)
    node = create_node(job, "prep")["node_id"]
    with _other_owner(job, node, pending=True) as owner:
        before = read_node(job, node)
        with pytest.raises(NodeAlreadyRunningError):
            record_node_failure(job, node, {"success": False, "code": "example"}, keep_pending=True)
        assert read_node(job, node) == before
        assert read_owner(job, node)["pid"] == owner.pid
        assert not Path(job, "nodes", node, "artifacts", "failure").exists()


def test_duplicate_prep_cannot_replace_live_source_selection(tmp_path, capsys):
    from mdclaw.source_bundle import build_source_bundle, materialize_source_selection, write_source_bundle
    from mdclaw.study.workflow import bootstrap_md_workflow
    from tests.test_source_bundle import MULTI_MODEL_PDB

    study = bootstrap_md_workflow(str(tmp_path / "study"), "Test FEP", sampling_stage="fep")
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
    with _other_owner(job, node):
        code, out = _cli(["--job-dir", job, "--node-id", node, "prepare_complex",
                          "--source-model-index", "2", "--keep-waters", "all"], capsys)
        assert selection.read_bytes() == original
        assert code == 1 and out["code"] == "node_already_running"


@pytest.mark.parametrize("surface", ["next", "trace_failure"])
@pytest.mark.parametrize("legacy", [False, True])
def test_water_recovery_branches_inside_copied_study(tmp_path, surface, legacy):
    study, job = _fep_study(tmp_path)
    node = create_node(str(job), "prep", conditions={"keep_waters": "all"})["node_id"]
    result = prepare_complex(job_dir=str(job), node_id=node, keep_waters="all")
    assert result["code"] == "crystal_waters_route_unsupported"
    if legacy:
        # Earlier node records only carried the command and its rendered message.
        path = job / "nodes" / node / "node.json"
        data = json.loads(path.read_text())
        data["metadata"]["last_refusal"] = {
            k: result[k] for k in ("retry_same_node", "next_action", "next_command", "code")}
        path.write_text(json.dumps(data))
    moved = shutil.copytree(study, tmp_path / "another user's study") / job.relative_to(study)
    if surface == "next":
        command = dag_context(str(moved), node, {})["next"]["create_command"]
    else:
        trace = trace_failure(str(moved), node)
        command, = trace["next_commands"]
        assert str(job) not in trace["same_node_retry_message"]
        assert str(job) not in trace["recovery_options"][0]["message"]
        assert trace["tool_result"]["next_command"] == command
    assert shlex.split(command) == ["mdclaw", "create_node", "--job-dir", str(moved),
                                    "--node-type", "prep", "--parent-node-ids", "source_001"]
