"""Round boundaries, recovery and budgets with real DAGs and mock stages."""

import json
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw._tool_meta import node_tool
from mdclaw.rounds import batch, driver, scheme
from mdclaw.rounds.scheme import close_rounds, inspect_rounds, scheme_state, segment_node_id
from tests.pipeline_helpers import complete_node_with_placeholders


def _member(round_index, replica):
    return segment_node_id("rep", round_index, replica)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_MD", "1")
    root = str(tmp_path / "job")
    eq = _node.create_node(root, "eq")["node_id"]
    complete_node_with_placeholders(root, eq, {"state": "artifacts/eq.xml"})
    calls = []

    @node_tool(node_type="prod")
    def stage(job_dir, node_id, simulation_time_ns=1.0, **kwargs):
        calls.append(node_id)
        _node.begin_node(job_dir, node_id)
        complete_node_with_placeholders(job_dir, node_id, {"state": "artifacts/state.xml"},
                                        metadata={"simulation_time_ns": simulation_time_ns})
        return {"success": True}

    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "run_production", stage)

    def setup(n_replicas=2, **overrides):
        spec = {"scheme_id": "rep", "start": {"node_ids": [eq], "n_replicas": n_replicas},
                "stage_args": {"simulation_time_ns": 1.0}, **overrides}
        result = scheme.setup_rounds(root, spec)
        assert result["success"], result
        return root, calls

    return setup


@pytest.mark.parametrize("duration,limit", [(0.7, 2.1), (0.35, 1.05), (0.1, 0.3)])
def test_decimal_boundary_does_not_start_an_extra_round(job, duration, limit):
    root, calls = job(n_replicas=3, stage_args={"simulation_time_ns": duration})
    for _ in range(2):
        result = driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=limit)
        assert result["success"] and len(calls) == 3
        assert result["aggregate_ns_estimate"] == limit
        assert result["next"]["action"] == "done"
    raised = driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=limit + 1e-8)
    assert raised["success"] and len(calls) == 6


@pytest.mark.parametrize("executor", ["local", "batch"])
def test_close_during_first_segment_stops_new_claims(job, monkeypatch, executor):
    root, calls = job()
    begin = _node.begin_node

    def begin_and_close(job_dir, node_id):
        begin(job_dir, node_id)
        if node_id == _member(1, 1):
            assert close_rounds(job_dir, "rep")["success"]

    monkeypatch.setattr(_node, "begin_node", begin_and_close)
    if executor == "local":
        result = driver.run_rounds(root, "rep", max_rounds=2)
    else:
        _create_first_round(root)
        result = batch.run_segment_batch(root, [_member(1, 1), _member(1, 2)])
    assert calls == [_member(1, 1)]
    assert result["code"] == "rounds_scheme_closed"
    assert _node.read_node(root, _member(1, 2))["status"] == "pending"
    assert inspect_rounds(root, "rep")["next"]["action"] == "done"


def _create_first_round(root):
    spec = scheme.read_scheme(root, "rep")
    runner = driver._Driver(root, spec, executor="local", platform=None, device_index=None,
                            mps_tasks_per_gpu=1, mps_gpus=1, mps_time_limit="01:00:00",
                            mps_poll_seconds=5, slurm_output_dir=None)
    runner.create_segments(1, driver.first_round_plan(spec), None)


def test_close_before_publication_prevents_new_round(job, monkeypatch):
    from mdclaw.node import lifecycle

    root, calls = job()
    create = lifecycle._create_nodes_bulk

    def close_before_write(job_dir, specs, **kwargs):
        if specs[0]["_metadata"]["scheme"]["round"] == 2:
            assert close_rounds(job_dir, "rep")["success"]
        return create(job_dir, specs, **kwargs)

    monkeypatch.setattr(lifecycle, "_create_nodes_bulk", close_before_write)
    result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_scheme_closed"
    assert calls == [_member(1, 1), _member(1, 2)]
    assert scheme_state(root, "rep")["current_round"] == 1


@pytest.mark.parametrize("interrupt", ["before_second", "before_policy", "after_policy", "none"])
def test_aggregate_resume_finishes_started_round_once(job, monkeypatch, interrupt):
    policy_calls = []

    @node_tool(node_type="analyze")
    def plan(job_dir, node_id, **kwargs):
        policy_calls.append(node_id)
        parent = _member(1, 1)
        path = Path(job_dir, "nodes", node_id, "artifacts", "next_round.json")
        _node.begin_node(job_dir, node_id)
        path.write_text(json.dumps({"children": [{"replica": 7, "parent_node_id": parent}]}))
        _node.complete_node(job_dir, node_id, {"next_round": "artifacts/next_round.json"})
        return {"success": True}

    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "plan", plan)
    root, calls = job(policy="plan")
    opts = {"max_aggregate_ns": 1.0, "max_rounds": 2}
    if interrupt == "none":
        result = driver.run_rounds(root, "rep", **opts)
        assert result["success"] and result["rounds_completed"] == 1
    else:
        def abort(*args, **kwargs):
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            if interrupt == "before_second":
                stage = scheme._TOOL_OVERRIDES["run_production"]

                def refuse(node_id, **kwargs):
                    if node_id == _member(1, 2):
                        return {"success": False, "code": "input_resolution_blocked"}
                    return stage(node_id=node_id, **kwargs)

                patch.setitem(scheme._TOOL_OVERRIDES, "run_production", refuse)
                result = driver.run_rounds(root, "rep", **opts)
                assert result["code"] == "rounds_segment_refused"
            else:
                _create_first_round(root)
                method = "plan_round" if interrupt == "before_policy" else "create_segments"
                patch.setattr(driver._Driver, method, abort)
                with pytest.raises(KeyboardInterrupt):
                    driver.run_rounds(root, "rep", **opts)
    resumed = driver.run_rounds(root, "rep", **opts)
    assert resumed["success"] and resumed["stopped_because"] == "max_aggregate_ns", resumed
    assert calls == [_member(1, 1), _member(1, 2)]
    assert policy_calls == ["analyze_rep_r0001"]
    assert _node.read_node(root, _member(2, 7))["status"] == "pending"
    assert resumed["aggregate_ns_estimate"] == 2.0
    repeated = driver.run_rounds(root, "rep", **opts)
    assert repeated["rounds_completed"] == repeated["segments_run"] == 0
    assert repeated["next"]["action"] == "done"


def test_rebuild_preserves_known_node_during_one_visibility_gap(job, monkeypatch):
    root, calls = job()
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    path = Path(root, "nodes", _member(2, 2), "node.json")
    index = Path(root, "progress.json")
    original = index.read_bytes()
    exists = Path.exists
    hidden = []

    def miss_once(candidate):
        if candidate == path and not hidden:
            hidden.append(path)
            return False
        return exists(candidate)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", miss_once)
        result = _node.rebuild_progress_index(root)
    assert hidden and not result["success"] and result["code"] == "progress_unreadable"
    assert "rebuild_progress_index" in result["next_action"] and index.read_bytes() == original
    assert _node.rebuild_progress_index(root)["success"]
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    assert calls[-2:] == [_member(2, 1), _member(2, 2)]
    assert scheme_state(root, "rep")["rounds"][-1]["n_replicas"] == 2


@pytest.mark.parametrize("round_index", [1, 2])
def test_index_cannot_silently_drop_a_planned_member(job, round_index):
    root, calls = job()
    if round_index == 1:
        _create_first_round(root)
    else:
        assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    index = Path(root, "progress.json")
    data = json.loads(index.read_text())
    del data["nodes"][_member(round_index, 2)]
    index.write_text(json.dumps(data))
    calls.clear()
    result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_round_incomplete" and not calls
    assert "rebuild_progress_index" in result["next_action"]
    assert _node.rebuild_progress_index(root)["success"]
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    assert calls == [_member(round_index, 1), _member(round_index, 2)]


def test_policy_members_can_change_count_and_replica_numbers(job, monkeypatch):
    @node_tool(node_type="analyze")
    def policy(job_dir, node_id, **kwargs):
        _node.begin_node(job_dir, node_id)
        path = Path(job_dir, "nodes", node_id, "artifacts", "next_round.json")
        parents = _node.read_node(job_dir, node_id)["parent_node_ids"]
        children = [{"replica": i, "parent_node_id": parents[0]} for i in (4, 6, 9)]
        path.write_text(json.dumps({"children": children} if len(parents) == 2 else {"stop": True}))
        _node.complete_node(job_dir, node_id, {"next_round": "artifacts/next_round.json"})
        return {"success": True}

    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "policy", policy)
    root, calls = job(policy="policy")
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    index = Path(root, "progress.json")
    data = json.loads(index.read_text())
    data["nodes"][_member(2, 8)] = data["nodes"].pop(_member(2, 9))
    index.write_text(json.dumps(data))
    calls.clear()
    result = driver.run_rounds(root, "rep", max_rounds=1)
    assert result["code"] == "rounds_round_incomplete" and not calls
    data["nodes"][_member(2, 9)] = data["nodes"].pop(_member(2, 8))
    index.write_text(json.dumps(data))
    assert driver.run_rounds(root, "rep", max_rounds=1)["stopped_because"] == "policy"
    assert calls == [_member(2, i) for i in (4, 6, 9)]


def test_missing_time_uses_and_pins_stage_default(job):
    root, calls = job(stage_args={})
    result = driver.run_rounds(root, "rep", max_rounds=2, max_aggregate_ns=1.0)
    assert result["stopped_because"] == "max_aggregate_ns"
    assert result["aggregate_ns_estimate"] == inspect_rounds(root, "rep")["aggregate_ns"] == 2.0
    assert scheme.read_scheme(root, "rep")["stage_args"]["simulation_time_ns"] == 1.0
    assert len(calls) == 2


def test_legacy_time_uses_completed_metadata(job):
    root, calls = job(stage_args={"simulation_time_ns": 0.25})
    assert driver.run_rounds(root, "rep", max_rounds=1)["success"]
    path = Path(root, "progress.json")
    data = json.loads(path.read_text())
    del data["params"]["sampling_schemes"]["rep"]["stage_args"]["simulation_time_ns"]
    from tests.pipeline_helpers import write_legacy_round_index

    write_legacy_round_index(root, data)
    result = driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=0.5)
    assert result["segments_run"] == 0 and len(calls) == 2
    assert result["aggregate_ns_estimate"] == inspect_rounds(root, "rep")["aggregate_ns"] == 0.5


def test_unknown_stage_time_refuses_budget_before_start(job, monkeypatch):
    @node_tool(node_type="prod")
    def unknown(**kwargs):
        return scheme._TOOL_OVERRIDES["run_production"](**kwargs)

    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "unknown", unknown)
    root, calls = job(stage_tool="unknown", stage_args={})
    result = driver.run_rounds(root, "rep", max_rounds=1, max_aggregate_ns=1.0)
    assert result["code"] == "rounds_scheme_invalid" and not calls
    assert "simulation_time_ns" in result["next_action"]
    assert scheme_state(root, "rep")["current_round"] is None
