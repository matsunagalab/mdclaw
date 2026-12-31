"""Batch temperature resolution must finish before the first segment is claimed."""

import pytest

from mdclaw import _node
from mdclaw.rounds import batch, driver, scheme
from tests.test_rounds import STAGE_ARGS, _job_with_eq, _scheme, periodic_triple  # noqa: F401


def _publish(job, spec):
    assert scheme.setup_rounds(job, spec)["success"]
    stored = scheme.read_scheme(job, spec["scheme_id"])
    runner = driver._Driver(job, stored, executor="local", platform=None, device_index=None,
                            mps_tasks_per_gpu=1, mps_gpus=1, mps_time_limit="01:00:00",
                            mps_poll_seconds=5, slurm_output_dir=None)
    return runner.create_segments(1, driver.first_round_plan(stored), None)


@pytest.fixture
def members(tmp_path, periodic_triple, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_MD", "1")
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    ids = []
    for name, temperature, seed in (("hot", 340.0, 25), ("cold", 300.0, 11)):
        spec = _scheme(eq, scheme_id=name, seed=seed, stage_args={**STAGE_ARGS, "temperature_kelvin": temperature},
                       start={"node_ids": [eq], "n_replicas": 1})
        ids.extend(_publish(str(job), spec))
    return str(job), ids


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("fault", ["missing", "unreadable", "explicit_mismatch"])
def test_refuse_whole_batch_before_claim(members, monkeypatch, reverse, fault):
    job, ids = members
    if reverse:
        ids.reverse()
    before = [_node.read_node(job, nid) for nid in ids]
    original = batch.read_scheme
    args = dict(STAGE_ARGS)
    if fault == "explicit_mismatch":
        args["temperature_kelvin"] = 340.0

    def read(job_dir, scheme_id):
        if scheme_id == "cold":
            if fault == "missing":
                raise scheme.RoundsError(code="rounds_scheme_missing", message="stale index")
            if fault == "unreadable":
                raise OSError("lost access")
        return original(job_dir, scheme_id)

    monkeypatch.setattr(batch, "read_scheme", read)
    monkeypatch.setattr(batch, "_node_reservation", lambda *a, **kw: pytest.fail("claimed a segment"))
    result = batch.run_segment_batch(job, ids, stage_args=args, platform="Reference")
    assert not result["success"] and result["next_action"]
    assert result["code"] == {"missing": "rounds_scheme_missing", "unreadable": "rounds_job_invalid",
                              "explicit_mismatch": "rounds_batch_invalid"}[fault]
    assert [_node.read_node(job, nid) for nid in ids] == before


@pytest.mark.parametrize("legacy", [False, True])
def test_resolved_temperature_reaches_each_integrator(members, monkeypatch, legacy):
    job, ids = members
    original = batch.read_scheme

    def read(job_dir, scheme_id):
        stored = original(job_dir, scheme_id)
        if legacy and scheme_id == "cold":
            stored["stage_args"].pop("temperature_kelvin")
            for key in ("segment_temperature_kelvin", "segment_temperature_source", "start_temperatures_kelvin"):
                stored.pop(key)
        return stored

    monkeypatch.setattr(batch, "read_scheme", read)
    result = batch.run_segment_batch(job, ids, stage_args=STAGE_ARGS, platform="Reference")
    assert result["success"] and result["completed"] == 2, result
    for nid, expected in zip(ids, (340.0, 300.0)):
        meta = _node.read_node(job, nid)["metadata"]
        assert meta["temperature_kelvin_source"] == "explicit"
        assert meta["integrator_signature"]["temperature_kelvin"] == expected


@pytest.mark.parametrize("reverse", [False, True])
def test_unregistered_label_cannot_mask_a_planned_member(tmp_path, monkeypatch, reverse):
    job = str(tmp_path / "job")
    tag = {"role": "segment", "scheme_id": "rep"}
    ids = [_node.create_node(job, "prod", _metadata={"scheme": {**tag, **plan}})["node_id"]
           for plan in ({}, {"round": 1, "replica": 1})]
    if reverse:
        ids.reverse()
    monkeypatch.setattr(batch, "_node_reservation", lambda *a, **kw: pytest.fail("claimed a segment"))
    result = batch.run_segment_batch(job, ids)
    assert result["code"] == "rounds_scheme_missing" and result["next_action"]


@pytest.mark.parametrize("closed", [False, True])
def test_temperature_free_stage_respects_closure(tmp_path, periodic_triple, monkeypatch, closed):  # noqa: F811
    from mdclaw._tool_meta import node_tool

    calls = []

    @node_tool(node_type="prod")
    def ladder(job_dir, node_id, random_seed, simulation_time_ns):
        calls.append(node_id)
        _node.begin_node(job_dir, node_id)
        _node.complete_node(job_dir, node_id, artifacts={})
        return {"success": True}

    monkeypatch.setitem(scheme._TOOL_OVERRIDES, "ladder", ladder)
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    args = {"simulation_time_ns": 0.002}
    spec = _scheme(eq, stage_tool="ladder", stage_args=args, start={"node_ids": [eq], "n_replicas": 1})
    ids = _publish(str(job), spec)
    if closed:
        assert scheme.close_rounds(str(job), "rep")["success"]
    result = batch.run_segment_batch(str(job), ids, stage_tool="ladder",
                                     stage_args={**args, "temperature_kelvin": None})
    if closed:
        assert result["code"] == "rounds_scheme_closed" and not calls
        assert "resume" not in result["next_action"]
        assert _node.read_node(str(job), ids[0])["status"] == "pending"
    else:
        assert result["completed"] == 1 and calls == ids


@pytest.mark.parametrize("record", [
    {"segment_temperature_source": "start_nodes", "segment_temperature_kelvin": x}
    for x in (None, False, 0, -3, "340", float("nan"), float("inf"))
] + [
    {"segment_temperature_source": "start_nodes"},
    {"segment_temperature_kelvin": None},
    {"start_temperatures_kelvin": {"eq_001": 340}},
    {"segment_temperature_source": "default", "segment_temperature_kelvin": 340},
    {"segment_temperature_source": "stage_args", "segment_temperature_kelvin": 340},
    {"segment_temperature_source": "stage_args", "segment_temperature_kelvin": 340,
     "stage_args": {"temperature_kelvin": 300}},
    {"stage_args": {"temperature_kelvin": "340"}},
    {"stage_args": [340]},
])
def test_invalid_pin_never_becomes_a_stage_default(record):
    with pytest.raises(scheme.RoundsError) as error:
        scheme.scheme_segment_temperature(record)
    assert error.value.code == "rounds_scheme_invalid"


@pytest.mark.parametrize("record,expected", [
    ({"stage_args": {}}, 300),
    ({"stage_args": {"temperature_kelvin": 340}}, 340),
    ({"segment_temperature_source": "default", "segment_temperature_kelvin": None}, 300),
    ({"segment_temperature_source": "start_nodes", "segment_temperature_kelvin": 310}, 310),
    ({"segment_temperature_source": "not_applicable", "segment_temperature_kelvin": None,
      "stage_tool": "run_sst2"}, None),
])
def test_existing_scheme_temperature_contract(record, expected):
    assert scheme.scheme_segment_temperature(record) == expected


@pytest.mark.parametrize("seed", [None, 123])
def test_independent_batch_can_supply_a_seed(tmp_path, periodic_triple, monkeypatch, seed):  # noqa: F811
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_MD", "1")
    job, eq = _job_with_eq(tmp_path, periodic_triple)
    label = {"scheme_id": "tag", "role": "segment"}
    if seed is not None:
        label["random_seed"] = seed
    member = _node.create_node(str(job), "prod", parent_node_ids=[eq], _metadata={"scheme": label})["node_id"]
    result = batch.run_segment_batch(str(job), [member], stage_args=dict(STAGE_ARGS), platform="Reference")
    assert result["completed"] == 1, result
