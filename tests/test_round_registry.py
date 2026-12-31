"""The index is a cache across scheme setup, replacement and closure."""
import json
import os
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw.rounds import driver, scheme
from tests.test_round_boundaries import job as job


@pytest.mark.parametrize("mutation", ["erase", "rollback", "edit"])
def test_registry_wins_over_stale_cache(job, mutation):
    root, _ = job(seed=12)
    index = Path(root, "progress.json")
    data = json.loads(index.read_text())
    replacement = {"scheme_id": "rep", "start": {"node_ids": ["eq_001"], "n_replicas": 2}, "seed": 24}
    assert scheme.setup_rounds(root, replacement, overwrite=True)["success"]
    if mutation == "erase":
        del data["params"]["sampling_schemes"]
    if mutation == "edit":
        data["params"]["sampling_schemes"]["rep"]["seed"] = 96
    index.write_text(json.dumps(data))
    assert scheme.read_scheme(root, "rep")["seed"] == 24
    assert _node.rebuild_progress_index(root)["success"]
    assert json.loads(index.read_text())["params"]["sampling_schemes"]["rep"]["seed"] == 24


@pytest.mark.parametrize("operation", ["replace", "close"])
def test_failure_after_registry_commit_is_repairable(job, monkeypatch, operation):
    root, _ = job(seed=12)
    index = Path(root, "progress.json")
    replace = os.replace

    def fail(src, dst):
        if Path(dst) == index:
            raise OSError("index offline")
        return replace(src, dst)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", fail)
        if operation == "close":
            result = scheme.close_rounds(root, "rep", reason="halt")
        else:
            result = scheme.setup_rounds(root, {"scheme_id": "rep", "seed": 24,
                "start": {"node_ids": ["eq_001"], "n_replicas": 2}}, overwrite=True)
        assert not result["success"] and result["code"] == "rounds_job_invalid"
    assert _node.rebuild_progress_index(root)["success"]
    restored = scheme.read_scheme(root, "rep")
    if operation == "close":
        assert restored["closed"]["reason"] == "halt"
    else:
        assert restored["seed"] == 24


@pytest.mark.parametrize("damage", ["absent", "invalid"])
def test_unreadable_store_cannot_authorize_rounds(job, damage):
    root, calls = job()
    path = Path(root, "sampling_schemes.json")
    if damage == "absent":
        path.unlink(missing_ok=True)
    else:
        path.write_text("{}")
    out = driver.run_rounds(root, "rep", max_rounds=1)
    assert not calls and out["code"] == "rounds_job_invalid"


@pytest.mark.parametrize("store", ["legacy", "registry", "damaged"])
def test_import_never_reopens_a_committed_closure(job, monkeypatch, store):
    from tests.pipeline_helpers import write_legacy_round_index

    root, calls = job()
    index = Path(root, "progress.json")
    registry = Path(root, "sampling_schemes.json")
    original = json.loads(index.read_text())
    write_legacy_round_index(root, original)
    if store == "damaged":
        registry.write_text(json.dumps({"version": 1, "schemes": {"rep": {"scheme_id": "rep"}}}))
        assert driver.run_rounds(root, "rep", max_rounds=1)["code"] == "rounds_job_invalid"
        assert not calls
        return
    assert scheme.close_rounds(root, "rep", reason="immutable")["success"]
    saved = scheme.read_scheme(root, "rep")
    index.write_text(json.dumps(original))  # final cached write interrupted
    if store == "legacy":
        directory = Path(root, "closed_schemes")
        directory.mkdir()
        (directory / "rep.json").write_text(json.dumps(saved))
        registry.unlink()
    with monkeypatch.context() as fault:
        read, listing = Path.read_text, Path.iterdir
        missed = []

        def once(path, *args, **kwargs):
            if path == registry and not missed:
                missed.append(path)
                raise FileNotFoundError
            return read(path, *args, **kwargs)

        def empty_once(path):
            if path == directory and not missed:
                missed.append(path)
                return iter(())
            return listing(path)

        if store == "registry":
            fault.setattr(Path, "read_text", once)
        else:
            fault.setattr(Path, "iterdir", empty_once)
        _node.rebuild_progress_index(root)
        assert len(missed) == 1
    assert scheme.read_scheme(root, "rep") == saved
    assert scheme.close_rounds(root, "rep", reason="changed")["already_closed"]
    assert json.loads(index.read_text())["params"]["sampling_schemes"]["rep"] == saved
    assert not calls


@pytest.mark.parametrize("source,pin", [("default", None), ("start_nodes", 310), ("not_applicable", None)])
@pytest.mark.parametrize("execution", ["local", "batch"])
def test_recorded_start_and_segment_must_agree(job, source, pin, execution):
    from mdclaw.rounds.batch import run_segment_batch
    from tests.test_round_boundaries import _create_first_round, _member

    root, calls = job()
    _create_first_round(root)
    registry = Path(root, "sampling_schemes.json")
    data = json.loads(registry.read_text())
    stored = data["schemes"]["rep"]
    stored.update(segment_temperature_kelvin=pin, segment_temperature_source=source,
                  start_temperatures_kelvin={"eq_001": 340})
    registry.write_text(json.dumps(data))
    if execution == "local":
        result = driver.run_rounds(root, "rep", max_rounds=1)
    else:
        result = run_segment_batch(root, [_member(1, i) for i in (1, 2)])
    assert not calls and result["code"] == "rounds_scheme_invalid"
    if execution == "local":
        assert "temperature" in result["next_action"]


def test_interruption_after_link_does_not_alias_later_write(job, tmp_path, monkeypatch):
    registry = tmp_path / "job" / "sampling_schemes.json"
    link = os.link
    replace = os.replace

    def stop_after_link(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if Path(dst) == registry:
            raise KeyboardInterrupt

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", stop_after_link)
        with pytest.raises(KeyboardInterrupt):
            job(seed=24)
    original = registry.read_bytes()

    def stop_before_replace(src, dst):
        if Path(dst) == registry:
            raise OSError("stop before publishing the closure")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", stop_before_replace)
    result = scheme.close_rounds(str(registry.parent), "rep", reason="interrupted")
    assert not result["success"]
    assert registry.read_bytes() == original
