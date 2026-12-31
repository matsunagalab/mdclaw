"""Only a committed plan may restore a missing segment. Closing is monotonic."""

import json
import os
from pathlib import Path

import pytest

from mdclaw import _cli, _node
from mdclaw.analyze.registry import register_analysis_result
from mdclaw.rounds import driver, scheme
from tests.pipeline_helpers import complete_node_with_placeholders
from tests.test_round_boundaries import _member, job as job


@pytest.mark.parametrize("mode", ["api", "cli", "old_lock"])
def test_missing_analysis_does_not_consume_next_id(tmp_path, capsys, mode):
    root = str(tmp_path)
    prod = _node.create_node(root, "prod")["node_id"]
    complete_node_with_placeholders(root, prod, {"state": "artifacts/state.xml"})
    first = tmp_path / "nodes" / "analyze_001"
    if mode == "old_lock":
        first.mkdir()
        (first / "node.lock").touch()
        assert _node.rebuild_progress_index(root)["success"]
    else:
        if mode == "api":
            result = register_analysis_result(job_dir=root, node_id=first.name, metrics={"value": 2})
        else:
            capsys.readouterr()
            with pytest.raises(SystemExit):
                _cli.main(["--job-dir", root, "--node-id", first.name,
                           "register_analysis_result", "--metrics", '{"value":2}'])
            result = json.loads(capsys.readouterr().out)
        assert result["code"] == "node_missing" and result["next_action"]
        assert not first.exists()
    created = _node.create_node(root, "analyze", parent_node_ids=[prod], conditions={"analysis_data_scope": "segment"})
    assert created["node_id"] == ("analyze_002" if mode == "old_lock" else first.name)
    if mode == "old_lock":
        assert list(first.iterdir()) == [first / "node.lock"]


@pytest.mark.parametrize("writer", ["settings", "create", "retry", "claim", "rebuild"])
def test_stale_read_cannot_reopen_rounds(job, monkeypatch, writer):
    root, calls = job()
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    calls.clear()
    index = Path(root, "progress.json")
    stale = [index.read_text()]
    closed = scheme.close_rounds(root, "rep", reason="stop")["closed"]
    read = Path.read_text

    def stale_once(path, *args, **kwargs):
        if path == index and stale:
            return stale.pop()
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", stale_once)
    if writer == "settings":
        assert _node.update_job_params(root, {"execution_mode": "autonomous"})["success"]
    elif writer == "create":
        assert _node.create_node(root, "prep")["success"]
    elif writer == "retry":
        result = scheme.close_rounds(root, "rep", reason="replacement")
        assert result["already_closed"] and result["closed"] == closed
    elif writer == "claim":
        from mdclaw.node.lifecycle import SchemeClosedError
        with pytest.raises(SchemeClosedError):
            _node.begin_node(root, _member(2, 1))
    else:
        assert _node.rebuild_progress_index(root)["success"]
    assert not stale
    assert _node.rebuild_progress_index(root)["success"]
    assert scheme.read_scheme(root, "rep")["closed"] == closed
    assert driver.run_rounds(root, "rep", max_rounds=1)["code"] == "rounds_scheme_closed"
    assert not calls


def _interrupt_round(root, monkeypatch, stop):
    rename, replace = os.rename, os.replace
    nodes = Path(root, "nodes")

    def publish(src, dst):
        if Path(dst) == nodes / _member(1, stop):
            raise OSError("rename unavailable")
        return rename(src, dst)

    def index(src, dst):
        if not stop and Path(dst) == Path(root, "progress.json"):
            raise OSError("index unavailable")
        return replace(src, dst)

    with monkeypatch.context() as fault:
        fault.setattr(os, "rename", publish)
        fault.setattr(os, "replace", index)
        result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_round_incomplete" and "rebuild_progress_index" in result["next_action"]


@pytest.mark.parametrize("stop", [1, 2, 0], ids=["first", "second", "index"])
@pytest.mark.parametrize("repair", ["resume", "rebuild"])
def test_recover_interrupted_publication(job, monkeypatch, stop, repair):
    root, calls = job()
    _interrupt_round(root, monkeypatch, stop)
    assert not calls
    members = [_member(1, i) for i in (1, 2)]
    if repair == "rebuild":
        assert _node.rebuild_progress_index(root)["success"]
        assert all(_node.read_node(root, nid)["status"] == "pending" for nid in members)
    for _ in range(2):
        assert driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=2)["success"]
        assert calls == members
    spec = scheme.read_scheme(root, "rep")
    for i, nid in enumerate(members, 1):
        record = _node.read_node(root, nid)
        assert record["parent_node_ids"] == spec["start"]["node_ids"]
        assert record["conditions"]["random_seed"] == scheme.segment_seed(spec["seed"], 1, i)


@pytest.mark.parametrize("conflict", ["parent", "seed", "occupied"])
def test_recovery_refuses_unrelated_member(job, monkeypatch, conflict):
    root, calls = job()
    _interrupt_round(root, monkeypatch, 2)
    nodes = Path(root, "nodes")
    second = nodes / _member(1, 2)
    if conflict == "occupied":
        second.mkdir(exist_ok=True)
        path = second / "owner.json"
        path.write_text("reserved")
    else:
        path = nodes / _member(1, 1) / "node.json"
        data = json.loads(path.read_text())
        if conflict == "parent":
            data["parent_node_ids"] = ["eq_404"]
        else:
            data["conditions"]["random_seed"] += 1
        path.write_text(json.dumps(data))
    original = path.read_bytes()
    assert not _node.rebuild_progress_index(root)["success"]
    assert driver.run_rounds(root, "rep", max_rounds=1)["code"] == "rounds_round_incomplete"
    assert not calls and path.read_bytes() == original and not (second / "node.json").exists()


def test_close_survives_index_failure_and_prevents_replacement(job, monkeypatch):
    root, calls = job()
    spec = scheme.read_scheme(root, "rep")
    replace = os.replace

    def fail_index(src, dst):
        if Path(dst) == Path(root, "progress.json"):
            raise OSError("index unavailable")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_index)
        failed = scheme.close_rounds(root, "rep", reason="stop here")
    assert not failed["success"] and "close_rounds" in failed["next_action"]
    assert scheme.inspect_rounds(root, "rep")["closed"]["reason"] == "stop here"
    assert not scheme.setup_rounds(root, spec, overwrite=True)["success"]
    retry = scheme.close_rounds(root, "rep", reason="replacement")
    assert retry["already_closed"] and retry["closed"]["reason"] == "stop here"
    assert driver.run_rounds(root, "rep", max_rounds=1)["code"] == "rounds_scheme_closed"
    assert not calls


def test_crash_during_round_publication(job):
    """Exit without any Python cleanup between two directory renames."""
    import subprocess
    import sys

    root, calls = job()
    crash = """
import os, sys
from pathlib import Path
from tests.test_round_boundaries import _create_first_round
rename = os.rename
def publish(src, dst):
    if Path(dst) == Path(sys.argv[1], 'nodes', sys.argv[2]):
        os._exit(42)
    return rename(src, dst)
os.rename = publish
_create_first_round(sys.argv[1])
"""
    assert subprocess.run([sys.executable, "-c", crash, root, _member(1, 2)]).returncode == 42
    first = Path(root, "nodes", _member(1, 1), "node.json")
    saved = first.read_bytes()
    assert _node.rebuild_progress_index(root)["success"]
    assert first.read_bytes() == saved
    for _ in range(2):
        assert driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=2)["success"]
        assert calls == [_member(1, 1), _member(1, 2)]


def test_invalid_child_cannot_publish_a_round_prefix(job):
    from mdclaw.node.lifecycle import _create_nodes_bulk

    root, calls = job()
    spec = scheme.read_scheme(root, "rep")
    children = [dict(node_type="prod", parent_node_ids=parent, _node_id=_member(1, i),
                     _metadata={"scheme": {"scheme_id": "rep", "role": "segment", "replica": i, "round": 1}})
                for i, parent in enumerate([spec["start"]["node_ids"], ["eq_404"]], 1)]
    result = _create_nodes_bulk(root, children)
    assert len(result) == 1 and result[0]["code"] == "referenced_node_missing"
    assert not list(Path(root, "nodes").glob("prod*"))
    assert not calls


def test_retire_published_member_after_lost_index_reply(job, monkeypatch):
    root, calls = job()
    replace = os.replace

    def lose_reply(src, dst):
        replace(src, dst)
        if Path(dst) == Path(root, "progress.json"):
            raise OSError("index written but reply lost")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", lose_reply)
        assert not driver.run_rounds(root, "rep", max_rounds=1)["success"]
    closed = scheme.close_rounds(root, "rep")
    first = closed["open_node_ids"][0]
    assert _node.update_workflow_state(root, first, abandon=True)["success"]
    path = Path(root, "nodes", first, "node.json")
    sealed = path.read_bytes()
    assert _node.rebuild_progress_index(root)["success"]
    assert path.read_bytes() == sealed
    assert not calls and _node.create_node(root, "prep")["success"]


def test_stale_registry_cannot_replace_active_scheme(job, monkeypatch):
    from tests.test_round_boundaries import _create_first_round

    root, _ = job()
    index = Path(root, "progress.json")
    previous = index.read_text()
    original = scheme.read_scheme(root, "rep")
    _create_first_round(root)
    read = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda p, *a, **kw: previous if p == index else read(p, *a, **kw))
    with pytest.raises(scheme.RoundsError) as error:
        scheme.write_scheme(root, dict(original, seed=original["seed"] + 1), overwrite=True)
    assert error.value.code == "rounds_scheme_exists"
