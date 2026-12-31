"""A driver's plan and the registered scheme must agree at first publication."""

from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.node import lifecycle
from mdclaw.rounds import driver, scheme
from tests.test_round_boundaries import _create_first_round, _member, job as job


@pytest.mark.parametrize("timing", ["before_lock", "already_published", "seed_only"])
def test_replaced_scheme_rejects_stale_driver(job, monkeypatch, timing):
    root, calls = job(seed=11, stage_args={"temperature_kelvin": 300.0})
    original = scheme.read_scheme(root, "rep")

    def replace_once():
        if timing == "seed_only":
            scheme.write_scheme(root, dict(original, seed=25), overwrite=True)
        else:
            new = {"scheme_id": "rep", "start": original["start"], "seed": 25,
                   "stage_args": {"temperature_kelvin": 340.0}}
            assert scheme.setup_rounds(root, new, overwrite=True)["success"]
        if timing == "already_published":
            _create_first_round(root)

    # Pause after planning, immediately before the publication lock. A different
    # driver may also have published the replacement before we inspect the DAG.
    owner, method = ((driver._Driver, "checked_state") if timing == "already_published"
                     else (lifecycle, "_create_nodes_bulk"))
    resume = getattr(owner, method)

    def interleave(*args, **kwargs):
        monkeypatch.setattr(owner, method, resume)
        replace_once()
        return resume(*args, **kwargs)

    monkeypatch.setattr(owner, method, interleave)
    result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_scheme_changed"
    assert "run_rounds" in result["next_action"] and result["segments_run"] == 0 and not calls
    if timing != "already_published":
        assert not list(Path(root, "nodes").glob("prod_*"))
        assert not scheme.scheme_state(root, "rep")["rounds"]
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    assert calls == [_member(1, 1), _member(1, 2)]
    for i, node_id in enumerate(calls, 1):
        assert _node.read_node(root, node_id)["conditions"]["random_seed"] == scheme.segment_seed(25, 1, i)


def test_published_scheme_refuses_late_replacement(job):
    root, calls = job(seed=11)
    original = scheme.read_scheme(root, "rep")
    _create_first_round(root)
    new = {"scheme_id": "rep", "start": original["start"], "seed": 25}
    assert scheme.setup_rounds(root, new, overwrite=True)["code"] == "rounds_scheme_exists"
    assert scheme.read_scheme(root, "rep") == original
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    assert calls == [_member(1, 1), _member(1, 2)]


def test_unreadable_scheme_at_publication_leaves_no_nodes(job, monkeypatch):
    root, calls = job()
    acquire = lifecycle.file_lock

    def corrupt_before_lock(path, **kwargs):
        assert path == Path(root, "progress.lock")
        Path(root, "sampling_schemes.json").write_text("{")
        monkeypatch.setattr(lifecycle, "file_lock", acquire)
        return acquire(path, **kwargs)

    monkeypatch.setattr(lifecycle, "file_lock", corrupt_before_lock)
    result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_job_invalid" and result["next_action"]
    assert result["segments_run"] == 0 and not calls
    assert not list(Path(root, "nodes").glob("prod_*"))
