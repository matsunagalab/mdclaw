"""External submissions use Slurm IDs and queue markers without a DAG reservation."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from mdclaw.slurm import cancel_job, check_job, submit_array_job, submit_job
from mdclaw.slurm.tracker import _read_job_records
from tests.test_slurm_submit_uncertain import _Slurm, _proc


def _external():
    return {"executable": "train", "argv": ["--platform", "cuda"]}


@pytest.fixture(params=["single", "array"])
def submission(request, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MDCLAW_JOBS_FILE", str(tmp_path / "jobs.jsonl"))
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")
    monkeypatch.setenv("MDCLAW_SLURM_CONFIRM_SECONDS", "0")
    monkeypatch.setattr("mdclaw.slurm._base.check_external_tool", lambda _: True)
    monkeypatch.setattr("mdclaw.slurm.submit._reserve_slurm_submission_on_node",
                        lambda *a, **kw: pytest.fail("External job tried to reserve a node"))
    scheduler = _Slurm(sbatch_stderr=None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    if request.param == "single":
        return lambda **kw: submit_job(external=_external(), **kw), scheduler, "141980"
    return lambda **kw: submit_array_job(tasks=[{"external": _external()}], **kw), scheduler, "141980_0"


def test_scheduler_rejection_allows_corrected_retry(submission):
    submit, scheduler, _ = submission
    scheduler.sbatch_stderr = "sbatch: error: invalid partition specified: bad"
    refused = submit(partition="bad")
    assert not refused["success"] and refused["code"] == "slurm_submit_failed"
    assert not _read_job_records()
    scheduler.sbatch_stderr = None
    assert submit(partition="good")["success"]
    assert len(scheduler.scripts) == 2 and len(_read_job_records()) == 1


@pytest.mark.parametrize("found", [False, True])
def test_timeout_searches_for_this_attempt_before_retry(submission, monkeypatch, found):
    submit, scheduler, job_id = submission
    searches = []

    def lost_reply(cmd, **kwargs):
        if cmd[0] == "sbatch":
            scheduler.scripts.append(Path(cmd[1]).read_text())
            raise subprocess.TimeoutExpired(cmd, timeout=1)
        if cmd[:2] == ["squeue", "--me"]:
            searches.append(cmd)
            scheduler.queue = "1234|mdclaw:unrelated\n"
            if found:
                scheduler.queue += f"{job_id}|{scheduler.marker()}\n"
        return scheduler(cmd, **kwargs)

    monkeypatch.setattr("mdclaw.slurm._base.run_command", lost_reply)
    result = submit()
    assert len(scheduler.scripts) == 1 and searches
    if found:
        assert result["success"] and result["slurm_job_id"] == "141980"
        assert [r["job_id"] for r in _read_job_records()] == [job_id]
    else:
        assert not result["success"] and result["code"] == "slurm_submit_uncertain"
        assert scheduler.marker() in result["next_action"]
        assert "--node-id" not in result["next_action"] and not _read_job_records()


def test_status_and_cancel_by_id_preserve_external_provenance(submission, monkeypatch):
    submit, scheduler, job_id = submission
    submitted = submit()
    assert submitted["success"] and submitted["slurm_job_id"] == "141980"
    if "_" in job_id:
        assert submitted["tasks"][0]["slurm_job_id"] == job_id
    scheduler.states[job_id] = "RUNNING"
    checked = check_job(job_id=job_id)
    assert checked["success"] and checked["state"] == "RUNNING"
    record, = _read_job_records()
    assert record["job_id"] == job_id and record["status"] == "RUNNING"
    assert record["external"] == _external() and record["gpus"] == 0
    assert not record.get("job_dir") and not record.get("node_id")

    cancel = Mock(return_value=_proc())
    monkeypatch.setattr("mdclaw.slurm._base.run_command", cancel)
    assert cancel_job(job_id=job_id)["success"]
    assert cancel.call_count == 1 and cancel.call_args.args[0] == ["scancel", job_id]


def test_failed_dependency_blocks_afterok_but_allows_afterany(submission):
    submit, scheduler, _ = submission
    scheduler.queue = "99|FAILED|99\n"
    refused = submit(dependency="afterok:99")
    assert not refused["success"] and refused["code"] == "dependency_unsatisfiable"
    assert not scheduler.scripts and not _read_job_records()
    success = submit(dependency="afterany:99")
    assert success["success"] and success["dependency"] == "afterany:99"
    record, = _read_job_records()
    assert record["dependency"] == "afterany:99"
    assert "#SBATCH --dependency=afterany:99" in scheduler.scripts[0]


def test_conflicting_tracker_ids_cannot_link_an_external_job(submission, monkeypatch):
    from mdclaw.slurm.tracker import _append_job_record

    submit, scheduler, job_id = submission
    _append_job_record({"job_id": job_id, "job_dir": str(Path.cwd()), "node_id": "prod_001"})
    assert submit()["success"]
    scheduler.states[job_id] = "RUNNING"
    sync = Mock(return_value=None)
    monkeypatch.setattr("mdclaw.slurm.monitor._sync_slurm_state_to_node", sync)
    result = check_job(job_id=job_id)
    sync.assert_not_called()
    assert result["state"] == "RUNNING" and result["warnings"]


def test_interrupted_submitter_can_find_the_original_attempt(submission, monkeypatch):
    submit_one, scheduler, _ = submission

    def interrupt(cmd, **kwargs):
        assert cmd[0] == "sbatch"
        scheduler.scripts.append(Path(cmd[1]).read_text())
        raise KeyboardInterrupt

    monkeypatch.setattr("mdclaw.slurm._base.run_command", interrupt)
    with pytest.raises(KeyboardInterrupt) as error:
        submit_one()
    assert scheduler.marker() in str(getattr(error.value, "__notes__", ()))
    assert not _read_job_records()
