"""Exercise discovery and argv decoding, stopping before any scheduler call."""

import json
from unittest.mock import Mock

import pytest

from mdclaw import _cli, slurm


EXTERNAL = {
    "executable": "python",
    "argv": [
        "-m", "train", "--job-dir", "./mdclaw", "--node-id", "run_production",
        "--model", "mdclaw", "--platform", "cuda", "--device-index", "0,1",
        "--json-input", '{"label":"mdclaw"}', "", "a b", "a'b", '"$HOME"', "$(echo x); * | &",
    ],
}
TASK = {"job_dir": "/study/jobs/main", "node_id": "prod_001"}


def _invoke(capsys, *argv, status=0):
    with pytest.raises(SystemExit) as exc:
        _cli.main(list(argv))
    result = json.loads(capsys.readouterr().out)
    assert exc.value.code == status, result
    return result


@pytest.fixture
def dispatch(monkeypatch):
    record = Mock(return_value={"success": True})
    monkeypatch.setattr(_cli, "_run_tool", record)
    return record


@pytest.mark.parametrize("tool, field", [("submit_job", "external"), ("submit_array_job", "tasks")])
def test_discovery_exposes_json_input(capsys, tool, field):
    contract = _invoke(capsys, "--list-json", tool)["tools"][0]
    params = {p["name"]: p for p in contract["parameters"]}
    assert params[field]["cli_flag"] == "--" + field
    assert params[field]["expects_json"]
    if tool == "submit_job":
        assert not params["external"]["required"] and not params["script"]["required"]


@pytest.mark.parametrize("tool, field, value", [
    pytest.param("submit_job", "external", EXTERNAL, id="external"),
    pytest.param("submit_array_job", "tasks", [dict(external=EXTERNAL)], id="external-array"),
    pytest.param("submit_job", "script", 'echo "$HOME" && ./fit', id="script"),
    pytest.param("submit_array_job", "tasks", [dict(TASK, command="./fit")], id="command-array"),
])
@pytest.mark.parametrize("via_json", [False, True], ids=["flags", "json-input"])
def test_cli_preserves_payload_and_context(capsys, dispatch, tool, field, value, via_json):
    if via_json:
        options = ["--json-input", json.dumps({field: value, "cpus_per_task": 3})]
    else:
        options = ["--" + field, value if field == "script" else json.dumps(value), "--cpus-per-task", "3"]
    _invoke(capsys, tool, *options)
    dispatch.assert_called_once()
    fn, _, kwargs = dispatch.call_args.args
    assert fn is slurm.TOOLS[tool]
    assert kwargs[field] == value and kwargs["cpus_per_task"] == 3
    assert kwargs.get("job_dir") is None and kwargs.get("node_id") is None
    if tool == "submit_job":
        assert kwargs.get("script" if field == "external" else "external") is None


def test_invalid_external_json_stops_before_dispatch(capsys, dispatch):
    result = _invoke(capsys, "submit_job", "--external", "{broken", status=1)
    assert result["code"] == "invalid_json_input" and result["context"]["field"] == "--external"
    dispatch.assert_not_called()


@pytest.mark.parametrize("tool, field", [("submit_job", "external"), ("submit_array_job", "tasks")])
def test_published_example_reaches_submission(capsys, monkeypatch, tmp_path, tool, field):
    from tests.test_slurm_submit_uncertain import _Slurm

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MDCLAW_JOBS_FILE", str(tmp_path / "jobs.jsonl"))
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")
    monkeypatch.setattr("mdclaw.slurm._base.check_external_tool", lambda _: True)
    scheduler = _Slurm(None)
    monkeypatch.setattr("mdclaw.slurm._base.run_command", scheduler)
    contract = _invoke(capsys, "--list-json", tool)["tools"][0]
    spec = next(p for p in contract["parameters"] if p["name"] == field)
    example = spec["json_examples"][0]
    assert "external" in spec["description"].lower()
    result = _invoke(capsys, tool, "--" + field, json.dumps(example), "--gpus", "2")
    assert result["success"] and "#SBATCH --gpus=2" in scheduler.scripts[0]
    assert "exec -- " in scheduler.scripts[0]


@pytest.mark.parametrize("tool", ["submit_job", "submit_array_job"])
def test_help_uses_real_external_payloads(capsys, tool):
    with pytest.raises(SystemExit) as exit_:
        _cli.main([tool, "--help"])
    assert exit_.value.code == 0
    options = capsys.readouterr().out.split("options:")[-1]
    assert '"executable"' in options and '"argv"' in options and '"key":"val"' not in options
