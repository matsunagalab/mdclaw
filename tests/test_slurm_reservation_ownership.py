"""Submission changes and node execution must respect each other's claims."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, begin_node, create_node, read_node, record_node_failure
from mdclaw.node.owner import read_owner
from mdclaw.slurm import node_sync as sync
from tests.test_crystal_water_inputs import _fep_study
from tests.test_md_run_guard import _cli


@pytest.fixture(autouse=True)
def _local_scheduler(monkeypatch):
    for name in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    monkeypatch.setattr(sync, "_slurm_job_in_queue", lambda _: False)
    monkeypatch.setattr("mdclaw.node.owner.slurm_job_alive", lambda _: None)


def _stamp(job, node, job_id="1000", **kwargs):
    assert sync._stamp_slurm_on_node(job, node, job_id, script_file="job.sh",
                                     stdout_log="out", stderr_log="err", **kwargs) is None


@pytest.fixture
def queued(tmp_path):
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    _stamp(job, node)
    return job, node


def _unchanged(job, node, before):
    assert read_node(job, node) == before
    assert read_owner(job, node) is None
    assert not Path(job, "nodes", node, "artifacts", "failure").exists()
    progress = json.loads(Path(job, "progress.json").read_text())
    assert progress["nodes"][node]["status"] == before["status"]


@pytest.mark.parametrize("state", ["FAILED", "COMPLETED", "RUNNING"])
@pytest.mark.parametrize("phase", ["cleared", "reserved", "resubmitted"])
def test_old_observation_cannot_change_reusable_node(queued, state, phase):
    job, node = queued
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    if phase != "cleared":
        assert sync._reserve_slurm_submission_on_node(job, node, "new", kind="single")[0] is None
    if phase == "resubmitted":
        _stamp(job, node, "1001", submission_intent_id="new")
    before = read_node(job, node)
    sync._sync_slurm_state_to_node(job, node, state, slurm_job_id="1000")
    _unchanged(job, node, before)
    if phase == "reserved":
        _stamp(job, node, "1001", submission_intent_id="new")
        assert read_node(job, node)["status"] == "queued"


@pytest.mark.parametrize("state", ["FAILED", "COMPLETED"])
def test_observer_owns_submission_through_failure_write(queued, state, monkeypatch):
    job, node = queued
    record = sync.record_node_failure
    attempts = []

    def pause(*args, **kwargs):
        # Reproduce a second client clearing and resubmitting between the
        # scheduler's locked owner check and the first evidence write.
        other = """
import json, sys
from mdclaw.slurm import node_sync as sync
job, node = sys.argv[1:]
sync._slurm_job_in_queue = lambda _: False
clear = sync.clear_slurm_submission_on_node(job, node)
error, _ = sync._reserve_slurm_submission_on_node(job, node, "new", kind="single")
if not error:
    assert not sync._stamp_slurm_on_node(job, node, "1001", script_file="x", stdout_log="o",
                                         stderr_log="e", submission_intent_id="new")
print(json.dumps([clear["success"], bool(error)]))
"""
        attempts.append(json.loads(subprocess.check_output(
            [sys.executable, "-c", other, job, node], text=True, timeout=15)))
        return record(*args, **kwargs)

    monkeypatch.setattr(sync, "record_node_failure", pause)
    sync._sync_slurm_state_to_node(job, node, state, slurm_job_id="1000")
    assert attempts == [[False, True]]
    after = read_node(job, node)
    assert after["status"] == "failed"
    assert after["metadata"]["slurm_job_id"] == "1000"
    assert read_owner(job, node) is None


@pytest.mark.parametrize("stamp", [True, False])
def test_squeue_answer_only_frees_the_submission_it_checked(queued, stamp, monkeypatch):
    job, node = queued

    def resubmit(_):
        monkeypatch.setattr(sync, "_slurm_job_in_queue", lambda _: False)
        assert sync.clear_slurm_submission_on_node(job, node)["success"]
        assert sync._reserve_slurm_submission_on_node(job, node, "new", kind="single")[0] is None
        if stamp:
            _stamp(job, node, "1001", submission_intent_id="new")
        return False

    monkeypatch.setattr(sync, "_slurm_job_in_queue", resubmit)
    assert not sync.clear_slurm_submission_on_node(job, node)["success"]
    meta = read_node(job, node)["metadata"]
    if stamp:
        assert meta["slurm_job_id"] == "1001"
    else:
        assert meta["slurm_submission_intent_id"] == "new"


@pytest.mark.parametrize("job_id", [None, "1001", "1000"])
def test_queued_prep_refusal_belongs_only_to_submitted_job(tmp_path, monkeypatch, capsys, job_id):
    job = str(_fep_study(tmp_path)[1])
    node = create_node(job, "prep")["node_id"]
    _stamp(job, node)
    if job_id:
        monkeypatch.setenv("SLURM_JOB_ID", job_id)
    before = read_node(job, node)
    code, out = _cli(["--job-dir", job, "--node-id", node, "prepare_complex", "--keep-waters", "all"], capsys)
    assert code == 1
    if job_id == "1000":
        after = read_node(job, node)
        assert after["status"] == "failed"
        assert out["code"] == after["metadata"]["failure_code"] == "crystal_waters_route_unsupported"
    else:
        _unchanged(job, node, before)
        assert out["code"] == "node_already_running"


def test_external_failure_cannot_replace_existing_evidence_or_begin_a_reserved_node(queued):
    job, node = queued
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    record_node_failure(job, node, {"code": "first"}, keep_pending=True)
    root = Path(job, "nodes", node, "artifacts", "failure", "latest")
    files = {path: path.read_bytes() for path in root.iterdir()}
    assert sync._reserve_slurm_submission_on_node(job, node, "new", kind="single")[0] is None
    for phase in ("reserved", "queued", "running"):
        if phase == "queued":
            _stamp(job, node, "1001", submission_intent_id="new")
        if phase == "running":
            sync._sync_slurm_state_to_node(job, node, "RUNNING", slurm_job_id="1001")
        before = read_node(job, node)
        with pytest.raises(NodeAlreadyRunningError):
            record_node_failure(job, node, {"code": "other"}, keep_pending=True)
        with pytest.raises(NodeAlreadyRunningError):
            begin_node(job, node)
        assert read_node(job, node) == before
        assert read_owner(job, node) is None
        assert {path: path.read_bytes() for path in root.iterdir()} == files


def test_array_worker_uses_task_identity_and_parent_can_monitor(tmp_path, monkeypatch):
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    _stamp(job, node, "1000_0", parent_job_id="1000", array_task_id=0)
    monkeypatch.setenv("SLURM_JOB_ID", "1002")
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "1000")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "1")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    begin_node(job, node)
    assert read_owner(job, node)["slurm_job_id"] == "1000_0"
    sync._sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id="1000_1")
    assert read_node(job, node)["status"] == "running"
    sync._sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id="1000")
    assert read_node(job, node)["metadata"]["failure_code"] == "slurm_failed"
    assert read_owner(job, node) is None


@pytest.mark.parametrize("uncertain", [True, False])
def test_worker_can_start_before_submitter_stamps(tmp_path, monkeypatch, uncertain):
    from mdclaw._node import complete_node

    monkeypatch.chdir(tmp_path)
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    assert sync._reserve_slurm_submission_on_node(job, node, "intent", kind="single")[0] is None
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    if uncertain:
        sync._mark_slurm_submission_uncertain(job, node, "intent", "socket timeout")
        monkeypatch.setattr(sync, "_squeue_markers", lambda: [("1001", "mdclaw:intent")])
    else:
        # Simulate the submitter answering during the worker's first wait.
        monkeypatch.setattr(sync.time, "sleep", lambda _: _stamp(job, node, "1001", submission_intent_id="intent"))
    begin_node(job, node)
    after = read_node(job, node)
    assert after["status"] == "running" and after["metadata"].get("slurm_job_id") == "1001"
    assert "slurm_submission_intent_id" not in after["metadata"]
    complete_node(job, node, artifacts={})


@pytest.mark.parametrize("rows", [[], [("1002", "mdclaw:intent")], [("1001", "mdclaw:other")]])
def test_unverified_worker_cannot_adopt_or_clear_unknown_job(tmp_path, monkeypatch, rows):
    monkeypatch.chdir(tmp_path)
    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    assert sync._reserve_slurm_submission_on_node(job, node, "intent", kind="single")[0] is None
    sync._mark_slurm_submission_uncertain(job, node, "intent", "socket timeout")
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    monkeypatch.setattr(sync, "_squeue_markers", lambda: rows)
    before = read_node(job, node)
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)
    _unchanged(job, node, before)


def test_cleanenv_forwards_only_runtime_array_identity(tmp_path, monkeypatch):
    from mdclaw.slurm.config import _build_singularity_command

    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    _stamp(job, node, "1000_0", parent_job_id="1000", array_task_id=0)
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: "1002")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)  # a numeric cgroup id alone does not identify the task
    command = _build_singularity_command("mdclaw --list", {"image": "job.sif", "extra_flags": "--cleanenv"},
                                          str(tmp_path))
    # Evaluate the host's actual shell expansions with a stand-in container.
    shell = 'singularity() { printf "%s\\n" "$@"; }; ' + command
    args = subprocess.check_output(["bash", "-uc", shell], text=True, env={
        "SLURM_JOB_ID": "1002", "SLURM_ARRAY_JOB_ID": "1000", "SLURM_ARRAY_TASK_ID": "0",
    }).splitlines()
    for i, arg in enumerate(args):
        if arg == "--env":
            name, value = args[i + 1].split("=", 1)
            monkeypatch.setenv(name, value)
    begin_node(job, node)
    assert read_owner(job, node)["slurm_job_id"] == "1000_0"
    sync._sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id="1000_0")


def test_slow_sbatch_does_not_refuse_its_worker(tmp_path, monkeypatch):
    from mdclaw._node import complete_node

    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    assert sync._reserve_slurm_submission_on_node(job, node, "slow", kind="single")[0] is None
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    monkeypatch.setattr(sync, "get_timeout", lambda _: 12)

    class Clock:
        now = 0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds
            if self.now >= 12:
                _stamp(job, node, "1001", submission_intent_id="slow")

    monkeypatch.setattr(sync, "time", Clock())
    begin_node(job, node)
    assert read_node(job, node)["metadata"]["slurm_job_id"] == "1001"
    complete_node(job, node, artifacts={})


def test_rollback_does_not_reconnect_old_tracker(queued):
    job, node = queued
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    _stamp(job, node, "1001")
    assert sync._rollback_slurm_stamp_on_node(job, node, "1001", "pending") is None
    before = read_node(job, node)
    for old in ("1000", "1001"):
        sync._sync_slurm_state_to_node(job, node, "FAILED", slurm_job_id=old)
        _unchanged(job, node, before)


def test_stamp_cannot_demote_worker_after_publishing_id(tmp_path, monkeypatch):
    from mdclaw._node import complete_node

    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    assert sync._reserve_slurm_submission_on_node(job, node, "fast", kind="single")[0] is None
    monkeypatch.setenv("SLURM_JOB_ID", "1001")
    original = sync.file_lock
    from contextlib import contextmanager

    @contextmanager
    def start_after_unlock(path):
        with original(path):
            yield
        if not read_owner(job, node) and read_node(job, node)["metadata"].get("slurm_job_id"):
            begin_node(job, node)

    monkeypatch.setattr(sync, "file_lock", start_after_unlock)
    _stamp(job, node, "1001", submission_intent_id="fast")
    assert read_node(job, node)["status"] == "running"
    complete_node(job, node, artifacts={})


def test_stale_mps_segment_recovers_for_matching_job_only(queued, monkeypatch):
    from types import SimpleNamespace

    from mdclaw.node.owner import owner_path, write_owner
    from mdclaw.rounds.driver import _Driver

    job, node = queued
    sync._sync_slurm_state_to_node(job, node, "RUNNING", slurm_job_id="1000")
    owner = write_owner(job, node, executor="mps", scheme_id="rep")
    owner.update(host="other-host", slurm_job_id="1000")
    owner_path(job, node).write_text(json.dumps(owner))
    monkeypatch.setattr("mdclaw.node.owner.slurm_job_alive", lambda _: False)
    record = {"node_id": node, "owner": owner, "stale": True}
    driver = SimpleNamespace(job_dir=job, recovered=[])
    assert _Driver._seal_stale(driver, [record], 1) == 1
    assert read_node(job, node)["metadata"]["failure_code"] == "rounds_owner_lost"


def test_stale_mps_report_cannot_take_a_new_worker_of_the_same_job(queued, monkeypatch):
    from types import SimpleNamespace

    from mdclaw.node.owner import write_owner
    from mdclaw.rounds.driver import _Driver

    job, node = queued
    monkeypatch.setenv("SLURM_JOB_ID", "1000")
    sync._sync_slurm_state_to_node(job, node, "RUNNING", slurm_job_id="1000")
    current = write_owner(job, node, executor="mps", scheme_id="rep")
    stale = {"node_id": node, "owner": {**current, "host": "other-host"}, "stale": True}
    monkeypatch.delenv("SLURM_JOB_ID")
    driver = SimpleNamespace(job_dir=job, recovered=[])
    assert _Driver._seal_stale(driver, [stale], 1) == 0
    assert read_owner(job, node) == current
    assert read_node(job, node)["status"] == "running"


def test_cleared_worker_cannot_begin_released_node(queued, monkeypatch):
    job, node = queued
    assert sync.clear_slurm_submission_on_node(job, node)["success"]
    before = read_node(job, node)
    monkeypatch.setenv("SLURM_JOB_ID", "1000")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)
    _unchanged(job, node, before)
    monkeypatch.delenv("SLURM_JOB_ID")
    assert begin_node(job, node) is not False
    assert read_node(job, node)["status"] == "running"
