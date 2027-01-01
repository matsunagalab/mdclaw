"""Compare submission checks to the actual CLI with a recording tool only."""

import json
from pathlib import Path

import pytest

from mdclaw import _cli
from mdclaw.slurm.script_check import check_command


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    def probe(job_dir: str, node_id: str, platform: str = "auto", device_index: str | None = None,
              stage_args: dict | None = None, terms: list[dict] | None = None, steps: int = 10,
              temperature_kelvin: float | None = None, fast: bool = True,
              names: list[str] | None = None, input_file: Path | None = None):
        recorded.append(dict(job_dir=job_dir, node_id=node_id, platform=platform, device_index=device_index,
                             stage_args=stage_args, terms=terms, steps=steps, temperature_kelvin=temperature_kelvin,
                             fast=fast, names=names, input_file=input_file))
        return {"success": True}

    tools = {"probe": dict(fn=probe, description="", is_async=False, server="fixture")}
    monkeypatch.setattr(_cli, "_TOOLS", tools)
    monkeypatch.setattr(_cli, "_discover_tools", lambda: tools)
    return recorded


@pytest.mark.parametrize(("options", "explicit"), [
    (["--stage-args", '{"a":[1,"b"]}', "--terms", '[{"a":1}]', "--no-fast", "--temperature=310",
      "--names", "a", "b", "--names=c", "--platform", "CUDA", "--platform=CPU"],
     {"stage_args", "terms", "fast", "temperature_kelvin", "names", "platform"}),
    (["--json-input", "{ignored", "--platform=CUDA", "--device-index=0,1", "--stage-args", "{ignored",
      "--json-input=" + json.dumps(dict(steps="9", stage_args='{"a":1}', names="abc", input_file="a b",
                                      job_dir="shadow", node_id="shadow", fast=False))],
     {"steps", "stage_args", "names", "input_file", "fast"}),
    (["--json-input", '{"platform":"CPU"}', "--json-input=", "--platform=CUDA", "--fast", "false"],
     {"platform", "fast"}),
    (["--json-input", "{}", "--device-index=0,1"], set()),
])
def test_effective_values_match_cli(calls, tmp_path, options, explicit):
    argv = ["--job-dir", str(tmp_path), "--node-id=n", "probe", "--output", "brief", *options]
    check = check_command("", ["mdclaw"], argv)
    assert check.ok and not calls
    with pytest.raises(SystemExit) as exit_info:
        _cli.main(argv)
    assert exit_info.value.code == 0
    assert calls == [check.values]
    assert check.explicit == explicit | {"job_dir", "node_id"}
    assert (check.target_job_dir, check.target_node_id) == (str(tmp_path), "n")


@pytest.mark.parametrize(("options", "field"), [
    (["--stage-args", "{broken"], "--stage-args"),
    (["--json-input", '{"stage_args":"{"}'], "--stage-args"),
    (["--json-input", '{"steps":"abc"}'], "--steps"),
    (["--json-input", '{"steps":{}}'], "--steps"),
    (["--json-input", '{"steps":1e400}'], "--steps"),
    (["--json-input", '[]'], "--json-input"),
])
def test_malformed_value_rejected_before_execution(calls, options, field, capsys, tmp_path):
    argv = ["--job-dir", str(tmp_path), "--node-id", "n", "probe", *options]
    check = check_command("", ["mdclaw"], argv)
    assert not check.ok and field in check.error
    assert not capsys.readouterr().out
    with pytest.raises(SystemExit) as exit_info:
        _cli.main(argv)
    assert exit_info.value.code == 1
    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_json_input"
    assert error["context"]["field"] == field
    assert not calls


def test_job_dir_data_is_not_execution_context():
    check = check_command("", ["mdclaw"], ["--job-dir", "global", "add_study_job", "--study-dir", "s",
                                            "--job-id", "a", "--job-dir", "jobs/a"])
    assert check.ok and check.target_job_dir is None
    assert check.values["job_dir"] == "jobs/a"


@pytest.mark.parametrize("value", ["", "  ", "probe"])
def test_cli_refuses_an_empty_or_swallowed_node_id(calls, value, capsys, tmp_path):
    argv = ["--job-dir", str(tmp_path), "--node-id", value, "probe"]
    check = check_command("", ["mdclaw"], argv)
    assert not check.ok and "--node-id" in check.error
    with pytest.raises(SystemExit):
        _cli.main(argv)
    assert json.loads(capsys.readouterr().out)["code"] == "node_id_value_missing"
    assert not calls
