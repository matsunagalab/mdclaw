"""Only the current execution owner may enter a stage, including before begin_node."""

import subprocess
from pathlib import Path

import pytest

from mdclaw._node import NodeAlreadyRunningError, begin_node, create_node, read_node
from mdclaw.node.lifecycle import _node_reservation
from mdclaw.node.owner import owner_path, read_owner
from mdclaw.rounds.driver import _Driver, run_rounds
from mdclaw.rounds.plan import first_round_plan
from mdclaw.rounds.scheme import read_scheme, setup_rounds
from mdclaw.slurm import node_sync
from mdclaw.slurm.mps import submit_mps_job
from mdclaw.slurm.submit import submit_array_job
from tests.test_rounds import _job_with_eq, _scheme, periodic_triple  # noqa: F401
from tests.test_slurm_server import _mock_run_command, _mps_tasks
from tests.test_slurm_submit_uncertain import _Slurm
from tests.test_water_refusal_ownership import _other_owner


@pytest.fixture(autouse=True)
def _local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("SLURM_JOB_ID", "SLURM_JOBID", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MDCLAW_SLURM_CONFIRM_SECONDS", "0")
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")
    monkeypatch.setattr("mdclaw.simulation.run_guard._cgroup_slurm_job", lambda: None)
    monkeypatch.setattr("mdclaw.node.owner.slurm_job_alive", lambda _: None)
    monkeypatch.setattr("mdclaw.slurm._base.check_external_tool", lambda _: True)


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("failure", ["miss", "invalid_json", "io_error"])
def test_unreadable_owner_never_releases_live_prep(tmp_path, monkeypatch, pending, failure):
    job = str(tmp_path / "job")
    node = create_node(job, "prep")["node_id"]
    path = owner_path(job, node)
    read = Path.read_text
    faults = []

    def failing_read(self, *args, **kwargs):
        if self == path:
            if failure == "io_error":
                raise OSError("storage unavailable")
            if not faults:
                faults.append(True)
                if failure == "miss":
                    raise FileNotFoundError("transient miss during rename")
                return "{"
        return read(self, *args, **kwargs)

    with _other_owner(job, node, pending=pending) as worker:
        before = read_node(job, node)
        with monkeypatch.context() as fault:
            fault.setattr(Path, "read_text", failing_read)
            with pytest.raises(NodeAlreadyRunningError):
                with _node_reservation(job, node):
                    pytest.fail("competing prep can replace the selected input")
        assert worker.poll() is None and read_owner(job, node)["pid"] == worker.pid
        assert read_node(job, node) == before


def test_local_round_cannot_steal_a_pending_batch_claim(tmp_path, periodic_triple):  # noqa: F811
    jd, eq = _job_with_eq(tmp_path, periodic_triple)
    job = str(jd)
    assert setup_rounds(job, _scheme(eq))["success"]
    scheme = read_scheme(job, "rep")
    driver = _Driver(job, scheme, executor="local", platform=None, device_index=None,
                     mps_tasks_per_gpu=8, mps_gpus=1, mps_time_limit="01:00:00",
                     mps_poll_seconds=30, slurm_output_dir=None)
    node = driver.create_segments(1, first_round_plan(scheme), None)[0]
    with _other_owner(job, node, pending=True) as worker:
        before = read_node(job, node)
        result = run_rounds(job, "rep", max_rounds=1, executor="local", platform="Reference")
        assert read_node(job, node) == before
        assert worker.poll() is None and read_owner(job, node)["pid"] == worker.pid
        assert not result["success"] and result["code"] == "rounds_round_in_progress"


def _tasks(tmp_path, kind):
    jobs = [str(tmp_path / f"job{i}") for i in range(2)]
    role = {"scheme": {"role": "segment", "scheme_id": "rep"}} if kind == "mps" else {}
    for job in jobs:
        assert create_node(job, "prod", _metadata=role)["node_id"] == "prod_001"
    tasks = _mps_tasks(jobs)
    nodes = [(job, "prod_001") for job in jobs]
    if kind == "mps":
        follower = create_node(jobs[0], "prod", _metadata=role)["node_id"]
        tasks[0]["batch_node_ids"] = ["prod_001", follower]
        tasks[0]["command"] = (
            f"mdclaw run_segment_batch --job-dir {jobs[0]} --node-ids prod_001 {follower} --platform CUDA"
        )
        nodes.append((jobs[0], follower))
    return tasks, nodes


@pytest.mark.parametrize("kind,submit", [("array", submit_array_job), ("mps", submit_mps_job)])
@pytest.mark.parametrize("reply", ["timeout", "socket", "unparsed", "rejected"])
def test_group_submission_lost_answer(tmp_path, monkeypatch, kind, submit, reply):
    tasks, nodes = _tasks(tmp_path, kind)
    slurm = _Slurm()

    def run(cmd, **kwargs):
        if cmd[0] == "sbatch" and reply != "socket":
            slurm.scripts.append(Path(cmd[1]).read_text())
            if reply == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout=1)
            if reply == "rejected":
                raise subprocess.CalledProcessError(1, cmd, stderr="invalid partition")
            return _mock_run_command(stdout="missing job id")
        return slurm(cmd, **kwargs)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", run)
    result = submit(tasks=tasks, output_dir=str(tmp_path))
    assert not result["success"] and len(slurm.scripts) == 1
    if reply == "rejected":
        assert all(not read_node(*node)["metadata"].get("slurm_submission_intent_id") for node in nodes)
        return
    for idx, node in enumerate(nodes):
        before = read_node(*node)
        with monkeypatch.context() as worker:
            worker.setenv("SLURM_JOB_ID", "99999")
            if kind == "array":
                worker.setenv("SLURM_ARRAY_JOB_ID", "99999")
                worker.setenv("SLURM_ARRAY_TASK_ID", str(idx))
            with pytest.raises(NodeAlreadyRunningError):
                begin_node(*node)
        assert read_node(*node) == before
        assert before["metadata"]["slurm_submission_uncertain_at"]
        assert read_owner(*node) is None
    assert result["code"] == "slurm_submit_uncertain" and "check_job" in result["next_action"]
    assert not submit(tasks=tasks, output_dir=str(tmp_path))["success"]
    assert len(slurm.scripts) == 1
    # A positive queue match grants the real allocation, including array task zero.
    queue_id = "99999_[0-1]" if kind == "array" else "99999"
    slurm.queue = f"{queue_id}|{slurm.marker()}\n"
    for idx, node in enumerate(nodes[:2]):
        node_sync.settle_uncertain_submission(*node)
        meta = read_node(*node)["metadata"]
        assert meta["slurm_parent_job_id"] == "99999"
        assert meta["slurm_job_id"] == (f"99999_{idx}" if kind == "array" else "99999")
        assert meta["slurm_array_task_id" if kind == "array" else "slurm_mps_slot"] == idx
        assert "slurm_submission_intent_id" not in meta
    if kind == "mps":
        follower = read_node(*nodes[-1])
        assert follower["status"] == "pending"
        assert "slurm_submission_intent_id" not in follower["metadata"]


def test_running_without_a_readable_owner_needs_explicit_recovery(tmp_path):
    from mdclaw.node.lifecycle import update_node_status

    job = str(tmp_path / "job")
    node = create_node(job, "prep")["node_id"]
    update_node_status(job, node, "running")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(job, node)
    assert read_owner(job, node) is None
    assert node_sync.clear_slurm_submission_on_node(job, node)["success"]
    with _node_reservation(job, node):
        assert read_owner(job, node)


@pytest.mark.parametrize("kind,submit", [("array", submit_array_job), ("mps", submit_mps_job)])
def test_unconfirmed_worker_cannot_start_after_a_queue_miss(tmp_path, monkeypatch, kind, submit):
    tasks, nodes = _tasks(tmp_path, kind)
    slurm = _Slurm()
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    result = submit(tasks=tasks, output_dir=str(tmp_path))
    assert result.get("code") == "slurm_submit_uncertain"
    # Check from a packed follower or the first array task.
    first = nodes[-1] if kind == "mps" else nodes[0]
    assert node_sync.settle_uncertain_submission(*first)["outcome"] == "not_submitted"
    with monkeypatch.context() as worker:
        worker.setenv("SLURM_JOB_ID", "99999")
        if kind == "array":
            worker.setenv("SLURM_ARRAY_JOB_ID", "99999")
            worker.setenv("SLURM_ARRAY_TASK_ID", "0")
        with pytest.raises(NodeAlreadyRunningError):
            begin_node(*nodes[0])
    with _node_reservation(*nodes[0]):
        assert read_owner(*nodes[0])
    assert not read_node(*first)["metadata"].get("slurm_submission_intent_id")


def test_running_without_owner_cannot_acquire_a_new_scheduler_grant(tmp_path, monkeypatch):
    from mdclaw.node.lifecycle import update_node_status
    from mdclaw.slurm.submit import submit_job

    job = str(tmp_path / "job")
    node = create_node(job, "prod")["node_id"]
    update_node_status(job, node, "running")
    before = read_node(job, node)
    slurm = _Slurm(sbatch_stderr=None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)

    def submit():
        return submit_job("bash run.sh", job_dir=job, node_id=node, output_dir=str(tmp_path))

    result = submit()
    assert result.get("code") == "node_already_running" and not slurm.scripts
    assert "--clear-slurm-metadata" in result["next_action"]
    assert read_node(job, node) == before
    assert node_sync.clear_slurm_submission_on_node(job, node)["success"]
    assert submit()["success"] and len(slurm.scripts) == 1


@pytest.mark.parametrize("kind,submit", [("array", submit_array_job), ("mps", submit_mps_job)])
@pytest.mark.parametrize("reply", ["signal_after_id", "timeout_after_id", "signal_no_id"])
def test_interrupted_sbatch_preserves_grant_or_reservation(tmp_path, monkeypatch, kind, submit, reply):
    tasks, nodes = _tasks(tmp_path, kind)
    slurm = _Slurm()

    def interrupted(cmd, **kwargs):
        if cmd[0] == "sbatch":
            output = "" if reply == "signal_no_id" else "Submitted batch job 99999\n"
            if reply == "timeout_after_id":
                raise subprocess.TimeoutExpired(cmd, 1, output=output.encode())
            raise subprocess.CalledProcessError(-9, cmd, output=output, stderr="")
        return slurm(cmd, **kwargs)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", interrupted)
    result = submit(tasks=tasks, output_dir=str(tmp_path))
    if reply == "signal_no_id":
        assert result.get("code") == "slurm_submit_uncertain"
        assert all(read_node(*n)["metadata"]["slurm_submission_uncertain_at"] for n in nodes)
    else:
        assert result["success"] and result["slurm_job_id"] == "99999"
        for idx, node in enumerate(nodes[:2]):
            expected = f"99999_{idx}" if kind == "array" else "99999"
            assert read_node(*node)["metadata"]["slurm_job_id"] == expected
    monkeypatch.setenv("SLURM_JOB_ID", "99998")
    with pytest.raises(NodeAlreadyRunningError):
        begin_node(*nodes[0])


def test_adopted_mps_preserves_wrapper_evidence_for_silent_slot(tmp_path, monkeypatch):
    from mdclaw.slurm.monitor import _check_job_finalize
    from mdclaw.slurm.tracker import _find_records_by_job_id

    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm()
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)
    result = submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    assert result["code"] == "slurm_submit_uncertain"
    slurm.queue = f"88888|{slurm.marker()}\n"
    assert node_sync.settle_uncertain_submission(*nodes[0])["outcome"] == "adopted"
    assert all(read_node(*target)["metadata"]["slurm_job_id"] == "88888" for target in nodes[:2])
    assert node_sync.settle_uncertain_submission(*nodes[1])["outcome"] == "settled"
    records = _find_records_by_job_id("88888")
    for stream in ("stdout", "stderr"):
        key = f"{stream}_log"
        Path(result[key].replace("%j", "88888")).write_text(f"wrapper {stream}")
        Path(records[0][key]).write_text(f"slot zero {stream}")
    report = {"state": "FAILED", "success": True}
    _check_job_finalize(report, "88888")
    for stream in ("stdout", "stderr"):
        assert report[f"{stream}_tail"] == f"wrapper {stream}"
        for (job, node), expected in zip(nodes, ("slot zero", "wrapper")):
            evidence = Path(job, "nodes", node, "artifacts", "failure", "latest", f"{stream}_tail.txt")
            assert evidence.read_text().strip() == f"{expected} {stream}"


def test_terminal_job_id_check_releases_only_its_packed_followers(tmp_path, monkeypatch):
    from mdclaw.slurm.monitor import check_job

    tasks, nodes = _tasks(tmp_path, "mps")
    slurm = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", slurm)

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("mdclaw.slurm.mps._clear_slurm_submission_intent", interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit_mps_job(tasks=tasks, output_dir=str(tmp_path))
    # The tracker survived, but the submitter never released the follower.
    before = read_node(*nodes[2])
    assert before["metadata"]["slurm_submission_intent_id"]
    assert node_sync._sync_slurm_state_to_node(*nodes[0], "FAILED", slurm_job_id="99999")
    assert read_node(*nodes[2]) == before
    slurm.states["141980"] = "TIMEOUT"
    assert check_job(job_id="141980")["state"] == "TIMEOUT"
    assert read_node(*nodes[0])["status"] == "failed"
    follower = read_node(*nodes[2])
    assert follower["status"] == "pending"
    assert "slurm_submission_intent_id" not in follower["metadata"]
