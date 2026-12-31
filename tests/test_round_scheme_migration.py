"""A delayed index read must not change registration or reopen a legacy scheme."""

import json
import shutil
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.rounds import driver, scheme
from tests.test_round_boundaries import _member, job as job


def _legacy(snapshot):
    progress = json.loads(snapshot)
    progress.pop("round_registry_version", None)
    return json.dumps(progress)


@pytest.mark.parametrize("writer", ["legacy_closed", "current_closed", "current_open", "legacy_open"])
@pytest.mark.parametrize("operation", ["control", "params", "clear", "rebuild"])
def test_scheme_survives_index_update(job, tmp_path, monkeypatch, writer, operation):
    index = tmp_path / "job" / "progress.json"
    prior = index.read_text()
    root, calls = job(seed=5, stage_args={"simulation_time_ns": 1.0, "temperature_kelvin": 300.0})
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    assert calls == [_member(1, 1), _member(1, 2)]
    calls.clear()
    if operation == "clear":
        assert _node.update_workflow_state(root, _member(2, 1), status="queued")["success"]

    first = index.read_text()
    closed = writer.endswith("_closed")
    if closed:
        assert scheme.close_rounds(root, "rep", reason="keep closed")["success"]
    original = json.loads(index.read_text())["params"]["sampling_schemes"]["rep"]
    if writer.startswith("legacy_"):
        # Old writers kept the scheme (including the closure) only in progress.json.
        legacy = tmp_path / "legacy"
        shutil.copytree(Path(root, "nodes"), legacy / "nodes")
        (legacy / "progress.json").write_text(_legacy(index.read_text()))
        first, prior = _legacy(first), _legacy(prior)
        root = str(legacy)
        index = legacy / "progress.json"

    stale = [] if operation == "control" else [first if closed else prior]
    read = Path.read_text

    def once(path, *args, **kwargs):
        if path == index and stale:
            return stale.pop()
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", once)
        if operation == "clear":
            result = _node.update_workflow_state(root, _member(2, 1), clear_slurm_metadata=True)
        elif operation == "rebuild":
            result = _node.rebuild_progress_index(root)
        else:
            result = _node.update_job_params(root, {"execution_mode": "autonomous"})
    assert result["success"] and not stale, result
    assert _node.rebuild_progress_index(root)["success"]
    if operation in ("params", "control"):
        assert json.loads(index.read_text())["params"]["execution_mode"] == "autonomous"
    assert _node.read_node(root, _member(2, 1))["status"] == "pending"

    report = driver.run_rounds(root, "rep", max_rounds=1)
    if closed:
        assert calls == []
        assert report["code"] == "rounds_scheme_closed"
        again = scheme.close_rounds(root, "rep", reason="replacement")
        assert again["already_closed"] and again["closed"] == original["closed"]
    else:
        assert report["success"], report
        assert calls == [_member(2, 1), _member(2, 2)]
        changed = {"scheme_id": "rep", "start": original["start"],
                   "stage_args": {"simulation_time_ns": 1.0, "temperature_kelvin": 340.0}}
        assert scheme.setup_rounds(root, changed, overwrite=True)["code"] == "rounds_scheme_exists"
    assert scheme.read_scheme(root, "rep") == original
