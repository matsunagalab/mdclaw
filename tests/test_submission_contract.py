"""Submission and execution must agree on the effective command and exact batch."""

import json
import shlex
from pathlib import Path

import pytest

from mdclaw import _node
from mdclaw._tool_meta import node_tool
from mdclaw.rounds.batch import run_segment_batch
from mdclaw.rounds.scheme import _TOOL_OVERRIDES
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job, submit_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_round_boundaries import job as job
from tests.test_slurm_submit_uncertain import _Slurm


@pytest.fixture
def allocation(tmp_path, monkeypatch):
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    jd = str(tmp_path / "job")
    ids = [_node.create_node(jd, "prod", _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})
           ["node_id"] for _ in range(3)]
    return jd, ids, slurm


def _assert_invalid_script(allocation, submit, *args, **kwargs):
    """Unsupported shell input must fail before writing or reserving any slot."""
    job, ids, slurm = allocation
    before = [_node.read_node(job, nid) for nid in ids]
    result = submit(*args, **kwargs)
    assert not result["success"] and not slurm.scripts, result
    assert result["code"] == "script_arguments_invalid" and result["next_action"], result
    assert not list(Path(job).glob("*.sbatch"))
    assert [_node.read_node(job, nid) for nid in ids] == before


@pytest.mark.parametrize("kind", ["job", "array", "mps"])
@pytest.mark.parametrize("arguments,gpu", [
    ("--platform CUDA", True), ("--platform 'CUDA'", True),
    ("""--json-input '{"platform":"CUDA"}'""", True),
    ("""--platform CUDA --json-input '{"platform":"CPU"}'""", False),
    ("--platform CUDA --platform CPU", False),
    ("--platform CUDA > od.log", True),
    ('--platform CUDA --device-index "$CUDA_VISIBLE_DEVICES"', True),
    ("""--platform CUDA --json-input '{"platform":"CPU"}' > od.log""", False),
])
def test_effective_platform(allocation, kind, arguments, gpu):
    job, ids, slurm = allocation
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production {arguments}"

    def submit(command, **options):
        if kind == "job":
            return submit_job(script=command, job_dir=job, node_id=ids[0], output_dir=job, **options)
        task = {"command": command, "job_dir": job, "node_id": ids[0]}
        dispatch = submit_array_job if kind == "array" else submit_mps_job
        return dispatch(tasks=[task], output_dir=job, **options)

    if "$CUDA_VISIBLE_DEVICES" in arguments:
        _assert_invalid_script(allocation, submit, cmd)
        _assert_invalid_script(allocation, submit, cmd, gpus=1)
        cmd = cmd.replace("$CUDA_VISIBLE_DEVICES", "0")
    result = submit(cmd)
    if kind == "mps" and not gpu:
        assert not slurm.scripts
        assert result["code"] == "mps_task_requires_cuda_platform"
    else:
        assert result["success"], result
        assert len(slurm.scripts) == 1
        assert ("#SBATCH --gpus=1" in slurm.scripts[0]) == gpu


def test_rounds_preflight_matches_single_run_guard(allocation):
    job, _, slurm = allocation
    cmd = f"mdclaw run_rounds --job-dir {job} --scheme-id rep --device-index 0,1 --platform CUDA"
    result = submit_job(script=cmd, output_dir=job)
    assert not slurm.scripts
    assert result["code"] == "multi_gpu_device_index"


def _batch(job, ids, *, payload=False):
    args = ["mdclaw", "--job-dir", job, "run_segment_batch"]
    if payload:
        args += ["--json-input", json.dumps({"node_ids": ids, "platform": "CUDA"})]
    else:
        args += ["--node-ids", *ids, "--platform", "CUDA"]
    return shlex.join(args)


@pytest.mark.parametrize("variant", ["different", "order", "duplicate", "directory", "truncated", "single"])
def test_mps_refuses_batch_mismatch_before_reserving(allocation, variant):
    job, ids, slurm = allocation
    members = ids[:2]
    target = ids.copy()
    command_job = job
    if variant == "different":
        target = [ids[0], ids[2]]
    elif variant == "order":
        members = ids
        target = [ids[0], ids[2], ids[1]]
    elif variant == "duplicate":
        target = members = [ids[0], ids[0]]
    elif variant == "directory":
        target = members
        command_job += "/other"
    elif variant == "truncated":
        target = ids[:1]
    cmd = _batch(command_job, target)
    if variant == "single":
        cmd = f"mdclaw run_production --job-dir {job} --node-id {ids[0]} --platform CUDA"
    task = dict(job_dir=job, node_id=ids[0], command=cmd, batch_node_ids=members)
    result = submit_mps_job(tasks=[task], output_dir=job)
    assert not slurm.scripts
    assert result["code"] == "rounds_batch_invalid"
    for nid in ids:
        assert _node.read_node(job, nid)["status"] == "pending"
        assert "slurm_submission_intent_id" not in _node.read_node(job, nid)["metadata"]


@pytest.mark.parametrize("variant", [
    "match", "legacy", "other", "truncated", "json", "other_job", "swapped", "different_leader",
    "wrong_slot", "damaged", "no_tracker", "manual_leader", "revoked", "revoked_tagged",
])
def test_mps_worker_matches_registration_before_any_execution(allocation, monkeypatch, variant):
    job, ids, _ = allocation
    members = ids[:2]
    command = _batch(job, members, payload=variant == "json")
    task = dict(job_dir=job, node_id=ids[0], command=command, batch_node_ids=members)
    result = submit_mps_job(tasks=[task], output_dir=job)
    assert result["success"], result
    calls = []

    @node_tool(node_type="prod")
    def record(job_dir, node_id, **kwargs):
        calls.append(node_id)
        _node.begin_node(job_dir, node_id)
        _node.complete_node(job_dir, node_id, artifacts={})
        return {"success": True}

    monkeypatch.setitem(_TOOL_OVERRIDES, "run_production", record)
    worker = "141981" if variant == "other_job" else result["slurm_job_id"]
    monkeypatch.setenv("SLURM_JOB_ID", worker)
    revoked = variant in ("revoked", "revoked_tagged")
    if revoked:
        monkeypatch.setattr("mdclaw.slurm.node_sync._slurm_job_in_queue", lambda _: False)
        assert _node.update_workflow_state(job, members[0], clear_slurm_metadata=True)["success"]
    if revoked or variant in ("no_tracker", "manual_leader"):
        monkeypatch.setenv("MDCLAW_JOBS_FILE", job + "/absent.jsonl")
    if variant not in ("legacy", "swapped", "different_leader", "no_tracker", "manual_leader", "revoked"):
        monkeypatch.setenv("MDCLAW_MPS_SLOT", "1" if variant == "wrong_slot" else "0")
    if variant == "damaged":
        path = Path(job) / "nodes" / ids[0] / "node.json"
        data = json.loads(path.read_text())
        data["metadata"]["slurm_registration"] = []
        path.write_text(json.dumps(data))
    requested = {"other": [ids[0], ids[2]], "truncated": ids[:1], "swapped": members[::-1],
                 "different_leader": [ids[2], ids[1]], "manual_leader": [ids[2], ids[1]]}.get(variant, members)
    if revoked:
        requested = members[::-1]
    run = run_segment_batch(job, requested, platform="CUDA")
    if variant in ("match", "json", "legacy", "no_tracker"):
        assert run["success"] and calls == members, run
    else:
        assert not run["success"] and not calls
        assert [_node.read_node(job, nid)["status"] for nid in ids] == [
            "pending" if revoked else "queued", "pending", "pending",
        ]


@pytest.mark.parametrize("suffix", [
    ' --device-index="$CUDA_VISIBLE_DEVICES"', ' --device-index  "$CUDA_VISIBLE_DEVICES"',
    '>run.out', ' 2>&1 | tee run.out', ' > "$LOG"',
])
def test_shell_syntax_keeps_resource_requests(allocation, suffix):
    job, ids, slurm = allocation
    script = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production --platform CUDA{suffix}"
    if "$CUDA_VISIBLE_DEVICES" in suffix:
        _assert_invalid_script(allocation, submit_job, script=script, job_dir=job, node_id=ids[0], output_dir=job)
        script = script.replace("$CUDA_VISIBLE_DEVICES", "0")
    result = submit_job(script=script, job_dir=job, node_id=ids[0], output_dir=job)
    assert result["success"] and "#SBATCH --gpus=1" in slurm.scripts[0]
    assert result["condition_preflight"]["status"] == "checked"


@pytest.mark.parametrize("damage", ["none", "absent", "missing_index", "invalid", "temporary"])
def test_submission_never_loses_a_batch_parent(job, monkeypatch, damage):
    root, _ = job(seed=12)
    scheduler = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    parent = _node.create_node(root, "eq")["node_id"]
    members = [_node.create_node(root, "prod", parent_node_ids=[p],
               _metadata={"scheme": {"scheme_id": "rep", "role": "segment"}})["node_id"]
               for p in ("eq_001", parent)]
    _node.fail_node(root, parent, errors=["failed"])
    registry = Path(root, "sampling_schemes.json")
    if damage == "missing_index":
        Path(root, "progress.json").unlink()
    if damage == "absent":
        registry.unlink()
    elif damage == "invalid":
        registry.write_text("{}")
    elif damage == "temporary":
        read = Path.read_text
        fault = [True]

        def transient(path, *args, **kwargs):
            if path == registry and fault:
                fault.pop()
                raise OSError("interrupted read")
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", transient)
    task = dict(command=_batch(root, members), job_dir=root, node_id=members[0], batch_node_ids=members)
    result = submit_mps_job(tasks=[task], output_dir=root)
    assert not scheduler.scripts and not result["success"]
    assert result["code"] == ("node_execution_context_invalid" if damage == "none" else "progress_unreadable")
    assert all(_node.read_node(root, nid)["status"] == "pending" for nid in members)


def test_dependency_read_cannot_downgrade_to_a_repair_directory(job, tmp_path):
    from mdclaw.slurm.dependency import dependency_preflight

    root, _ = job()
    assert dependency_preflight(str(tmp_path), "eq_001", None)["error"] is None
    Path(root, "sampling_schemes.json").write_text("{}")
    error = dependency_preflight(root, "eq_001", None)["error"]
    assert error["code"] == "progress_unreadable" and error["next_action"]


@pytest.mark.parametrize("kind", ["bare", "empty", "bad_entry", "bad_params", "missing_member", "valid"])
def test_one_consistent_submission_view(job, monkeypatch, kind):
    from mdclaw.slurm.preflight import submission_preflight

    root, _ = job()
    member = _node.create_node(root, "prod", parent_node_ids=["eq_001"])["node_id"]
    path = Path(root, "progress.json")
    data = json.loads(path.read_text())
    if kind == "bare":
        path.unlink()
        Path(root, "sampling_schemes.json").unlink()
    else:
        if kind == "empty":
            data["nodes"] = {}
        elif kind == "bad_entry":
            data["nodes"]["eq_001"] = 17
        elif kind == "bad_params":
            data["params"] = []
        path.write_text(json.dumps(data))

    reads = []
    read = Path.read_text

    def read_once(p, *args, **kwargs):
        if p == path:
            reads.append(p)
        if p.name == "node.json" and p.parent.name == member and kind == "missing_member":
            raise OSError("member storage unavailable")
        return read(p, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_once)
    result = submission_preflight("echo ok", root, member)
    if kind in {"bare", "valid"}:
        assert result["error"] is None
        if kind == "valid":
            assert len(reads) == 1
    else:
        assert result["error"]["code"] == ("node_execution_context_invalid" if kind == "empty"
                                           else "progress_unreadable")


@pytest.mark.parametrize("fault", ["misses", "null_index", "null_registry"])
def test_invisible_index_is_not_a_repair_directory(job, monkeypatch, fault):
    from mdclaw.slurm.preflight import submission_preflight

    root, _ = job()
    member = _node.create_node(root, "prod", parent_node_ids=["eq_001"])["node_id"]
    index = Path(root, "progress.json")
    store = Path(root, "sampling_schemes.json")
    index.write_text(json.dumps({"schema_version": 3, "nodes": json.loads(index.read_text())["nodes"]}))
    store.unlink()
    if fault == "null_index":
        index.write_text("null")
    elif fault == "null_registry":
        store.write_text("null")
    else:
        read = Path.read_text

        def miss(p, *args, **kwargs):
            if p == index:
                raise FileNotFoundError("invisible but still present")
            return read(p, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", miss)
    assert submission_preflight("echo ok", root, member)["error"]["code"] == "progress_unreadable"


@pytest.mark.parametrize("status", ["completed", "failed", "queued"])
def test_dependency_uses_current_parent_state(tmp_path, status):
    from mdclaw.slurm.preflight import submission_preflight
    from tests.test_slurm_script_guards import _dag, _queue

    root = _dag(tmp_path)
    _queue(root, "min_001", 2345)
    parent = root / "nodes/min_001/node.json"
    data = json.loads(parent.read_text())
    data["status"] = status  # The parent can seal before its index update is visible.
    parent.write_text(json.dumps(data))
    out = submission_preflight("echo ok", str(root), "eq_001", state_cache={"2345": "COMPLETED"})
    if status == "completed":
        assert not out["error"] and not out["dependency"]
    else:
        assert out["error"]
