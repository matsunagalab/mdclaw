"""The node owns its state. Index publication can fail independently."""

import json
import os
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.node.lifecycle import _create_nodes_bulk
from mdclaw.rounds import driver, scheme
from tests.pipeline_helpers import complete_node_with_placeholders
from tests.test_round_boundaries import _create_first_round, _member, job as job


def _files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("stale", [True, False])
def test_allocate_never_replaces_a_completed_node(tmp_path, monkeypatch, stale):
    root = str(tmp_path)
    source = _node.create_node(root, "source")["node_id"]
    complete_node_with_placeholders(root, source, {})
    index = tmp_path / "progress.json"
    previous = index.read_text()

    def allocate():
        return _node.create_node(root, "prep", parent_node_ids=[source])

    first = allocate()["node_id"]
    complete_node_with_placeholders(root, first, {"merged_pdb": "artifacts/merged.pdb"})
    folder = tmp_path / "nodes" / first
    saved = _files(folder)
    current = index.read_bytes()
    read = Path.read_text
    snapshot = [previous] if stale else []

    def read_once(path, *args, **kwargs):
        if path == index and snapshot:
            return snapshot.pop()
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_once)
    result = allocate()
    assert not snapshot and saved == _files(folder)
    if stale:
        assert not result["success"] and result["code"] == "node_id_exists"
        assert "rebuild_progress_index" in result["next_action"]
        assert index.read_bytes() == current
        assert _node.rebuild_progress_index(root)["success"]
        result = allocate()
    assert result["node_id"] == "prep_002" and saved == _files(folder)


@pytest.mark.parametrize("explicit", [True, False])
def test_allocation_excludes_partially_published_directories(tmp_path, explicit):
    node_id = _member(1, 1) if explicit else "prod_001"
    folder = tmp_path / "nodes" / node_id
    folder.mkdir(parents=True)
    (folder / "owner.json").write_text("{}")
    saved = _files(folder)
    spec = {"node_type": "prod", "_node_id": node_id if explicit else None}
    result, = _create_nodes_bulk(str(tmp_path), [spec])
    assert result.get("code") == "node_id_exists"
    assert _files(folder) == saved


@pytest.mark.parametrize("executor", ["mps", "local"])
@pytest.mark.parametrize("fault", ["transient", "persistent", "none"])
def test_round_reconciles_completion_before_budget_or_wait(job, monkeypatch, executor, fault):
    root, calls = job()
    _create_first_round(root)
    index = Path(root, "progress.json")
    stage = scheme._TOOL_OVERRIDES["run_production"]
    target = _member(1, 1)
    real_replace = os.replace

    def fail_publication(src, dst, *args, **kwargs):
        if Path(dst) == index and json.loads(Path(src).read_text())["nodes"][target]["status"] == "completed":
            raise OSError("index offline")
        return real_replace(src, dst, *args, **kwargs)

    if fault == "none":
        stage(root, target)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_publication)
            try:
                stage(root, target)
            except OSError:
                pass
        assert _node.read_node(root, target)["status"] == "completed"
        assert json.loads(index.read_text())["nodes"][target]["status"] == "running"
    stage(root, _member(1, 2))
    calls.clear()
    saved = _files(Path(root, "nodes", target))
    before = index.read_bytes()
    view = scheme.inspect_rounds(root, "rep")
    assert index.read_bytes() == before
    assert not view["busy"] and view["aggregate_ns"] == 2

    def forbidden(*args, **kwargs):
        pytest.fail("sealed nodes must never be waited on or dispatched again")

    monkeypatch.setattr(driver._Driver, "_wait_for_nodes", forbidden)
    monkeypatch.setattr(driver, "_SUBMIT_MPS", forbidden)
    if fault == "persistent":
        monkeypatch.setattr(os, "replace", fail_publication)
    report = driver.run_rounds(root, "rep", executor=executor, max_rounds=1, max_aggregate_ns=2)
    assert calls == [] and _files(Path(root, "nodes", target)) == saved
    if fault == "persistent":
        assert report["code"] == "rounds_round_incomplete"
        assert "rebuild_progress_index" in report["next_action"]
    else:
        assert report["success"] and report["aggregate_ns_estimate"] == 2
        assert json.loads(index.read_text())["nodes"][target]["status"] == "completed"


@pytest.mark.parametrize("retired", [0, 1, 2])
def test_unstarted_retirements_preserve_the_round_boundary(job, retired):
    root, calls = job()
    options = dict(max_rounds=1, max_aggregate_ns=2)
    assert driver.run_rounds(root, "rep", **options)["success"]
    for replica in range(1, retired + 1):
        assert _node.update_workflow_state(root, _member(2, replica), abandon=True)["success"]
    calls.clear()
    report = driver.run_rounds(root, "rep", **options)
    assert report["success"] and not calls and report["aggregate_ns_estimate"] == 2
    assert report["next"]["action"] == "done"
    raised = driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=3)
    assert raised["success"] and calls == [_member(2, i) for i in range(retired + 1, 3)]
    if retired == 2:
        assert raised["next"]["action"] == scheme.inspect_rounds(root, "rep")["next"]["action"] == "done"


@pytest.mark.parametrize("payload", ["snapshot", "erase", "combined", "ordinary"])
def test_closed_scheme_owned_by_round_tools(job, payload):
    root, calls = job()
    _create_first_round(root)
    previous = scheme.read_scheme(root, "rep")
    assert scheme.close_rounds(root, "rep")["success"]
    registry = Path(root, "progress.json")
    before = registry.read_bytes()
    params = {"execution_mode": "autonomous"}
    if payload != "ordinary":
        params["sampling_schemes"] = {} if payload == "erase" else {"rep": previous}
    combined = {"node_id": _member(1, 1), "abandon": True} if payload == "combined" else {}
    result = _node.update_workflow_state(root, params=params, **combined)
    if payload == "ordinary":
        assert result["success"] and json.loads(registry.read_text())["params"]["execution_mode"] == "autonomous"
    else:
        assert not result["success"] and result["code"] == "rounds_scheme_invalid"
        assert "setup_rounds" in result["next_action"] and registry.read_bytes() == before
    assert _node.read_node(root, _member(1, 1))["status"] == "pending"
    assert driver.run_rounds(root, "rep", max_rounds=1)["code"] == "rounds_scheme_closed"
    assert not calls


@pytest.mark.parametrize("position", [1, 2])
def test_unpublished_round_leaves_no_partial_members(job, monkeypatch, position):
    root, calls = job()
    written = 0
    replace = os.replace

    def interrupt(src, dst, *args, **kwargs):
        nonlocal written
        if Path(dst).name == "node.json":
            written += 1
            if written == position:
                raise KeyboardInterrupt
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            driver.run_rounds(root, "rep", max_rounds=1)
    assert not calls
    assert _node.rebuild_progress_index(root)["success"]
    report = driver.run_rounds(root, "rep", max_rounds=1)
    assert report["success"] and calls == [_member(1, 1), _member(1, 2)]


def test_publication_loses_directory_race_without_overwrite(tmp_path, monkeypatch):
    root = str(tmp_path)
    target = tmp_path / "nodes" / "prep_001"
    mkdir = Path.mkdir

    def compete(path, *args, **kwargs):
        if path == target and not path.exists():
            mkdir(path, parents=True)
            (path / "owner.json").write_text("reserved")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", compete)
    result = _node.create_node(root, "prep")
    assert result["code"] == "node_id_exists" and "rebuild_progress_index" in result["next_action"]
    assert _files(target) == {Path("owner.json"): b"reserved"}
