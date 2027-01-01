"""Public Slurm contracts for external path declarations and array recovery."""

import csv
from itertools import permutations, product
import json
from pathlib import Path
import subprocess

import pytest

from mdclaw.slurm import submit_array_job, submit_job, submit_mps_job
from tests.test_execution_reservations import _local  # noqa: F401
from tests import test_slurm_external_argv as external

scheduler = external.scheduler
submit = external.submit


def image():
    Path(".mdclaw_cluster.json").write_text(json.dumps({
        "container": {"image": "image.sif", "runtime": "capture_image"}
    }))


def records():
    return [json.loads(line)["external"] for line in Path("jobs.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("operands", list(permutations(["--job-dir", "*.py"])))
def test_legacy_pathspecs_after_separator(scheduler, array, operands):
    image()
    payload = {"executable": "git", "argv": ["ls-files", "--", *operands]}
    result = submit(array, payload)
    assert result["success"], result
    assert records() == [payload]
    assert "ls-files -- " in scheduler.scripts[0]


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("container", [False, True])
def test_declared_paths_and_argv_reach_the_same_task(scheduler, array, container, tmp_path):
    if container:
        image()
    writer = tmp_path / "writer"
    writer.write_text('#!/bin/bash\nprintf "%s\\0" "$@" > argv\n')
    writer.chmod(0o700)
    source = tmp_path / "水 '$X *\nfile"
    source.write_text("input")
    folder = tmp_path / "second"
    folder.mkdir()
    argv = ["--job-dir", "absent", "--input-file", "/tmp/unrelated", "--no-profile", "x",
            "--profile", "--", "*.py", "", "a b", "水\n", '"', "'", "$V", "$(touch mark)"]
    data = {"executable": str(writer), "argv": argv}
    declarations = [[], [str(source)], [str(folder)], [str(folder), str(source)]]
    tasks = [{"external": dict(data, paths=paths)} for paths in declarations]
    if array:
        result = submit_array_job(tasks)
        assert result["success"], result
    else:
        for task in tasks:
            result = submit_job(**task)
            assert result["success"], result
    assert records() == [task["external"] for task in tasks]
    assert not any(Path(p).exists() for p in ("bind", "argv", "absent", "mark"))
    stub = """capture_image() {
        [[ $1 = exec && $2 = --bind && $4 = image.sif ]] || exit 44
        printf '%s' "$3" > bind
        shift 4
        exec -- "$@"
    }
"""
    for i, paths in enumerate(declarations):
        script = scheduler.scripts[0 if array else i]
        assert "#SBATCH --gpus" not in script
        subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", stub + script],
                       env={"SLURM_JOB_ID": "17", "SLURM_ARRAY_TASK_ID": str(i), "PATH": "/dev/null"},
                       check=True, timeout=5)
        assert Path("argv").read_bytes() == ("\0".join(argv) + "\0").encode()
        if container:
            # Singularity reads one CSV record. A raw newline truncates the input.
            with Path("bind").open(newline="") as handle:
                assert list(csv.reader(handle, strict=True)) == [sorted([str(tmp_path), *paths])]
        else:
            assert not Path("bind").exists()
    assert not Path("mark").exists()


@pytest.mark.parametrize("array", [False, True])
def test_order_does_not_select_binds(scheduler, array):
    image()
    for order in permutations(["--job-dir", "--input-file", "--no-profile", "absent"]):
        p = {"executable": "new-app", "argv": [*order, "--", "--profile", "*.py"], "paths": []}
        result = submit(array, p)
        assert result["success"], result
    assert len(scheduler.scripts) == 24
    assert not Path("absent").exists()


@pytest.mark.parametrize("paths", [
    None, False, "in", {}, [1], [""], ["\0"], ["\ud800"], ["missing"],
    ["in", "./in"], ["in", "in"], ["a" * 512], ["link"], ["link/../in"],
])
@pytest.mark.parametrize("array", [False, True])
def test_bad_declarations_leave_no_submission(scheduler, array, paths):
    Path("in").touch()
    Path("dir/sub").mkdir(parents=True)
    Path("dir/in").touch()
    Path("link").symlink_to("dir/sub")
    p = {"executable": "worker", "argv": [], "paths": paths}
    r = submit(array, p)
    assert not r["success"] and r["code"] == "script_arguments_invalid", r
    assert "paths" in r["next_action"] and "python" not in r["next_action"]
    assert not scheduler.scripts and not Path("missing").exists() and not list(Path.cwd().glob("*.sbatch"))


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("container", [False, True])
def test_visibility_is_checked_even_for_positional_inputs(scheduler, monkeypatch, array, container):
    if container:
        image()
    Path("local").touch()
    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                        lambda p, **kw: "local" if Path(p).name == "local" else None)
    r = submit(array, {"executable": "solver", "argv": ["local"], "paths": ["local"]})
    assert r["code"] == "submission_path_not_shared" and "paths[0]" in r["next_action"]
    if array:
        assert "tasks[0]" in r["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("exe,argv", [
    ("mdclaw", []), ("python", ["-m", "mdclaw._cli"]), ("srun", ["mdclaw"]), ("bash", ["-c", "$X"]),
])
def test_paths_do_not_change_execution_authority(scheduler, exe, argv):
    for array in (False, True):
        result = submit(array, {"executable": exe, "argv": argv, "paths": []}, gpus=2)
        assert not result["success"] and result["code"] == "script_arguments_invalid"
        assert "python" not in result["next_action"]
    assert not scheduler.scripts


DAG = dict(job_dir="job", node_id="prod_001", command="mdclaw run_production")
APP = dict(external={"executable": "solver", "argv": []})


@pytest.mark.parametrize("pattern", ["".join(p) for n in (2, 3, 4)
                                    for p in product("DE", repeat=n) if len(set(p)) == 2])
def test_mixed_recovery_preserves_every_original_slot(scheduler, pattern):
    tasks = [DAG if kind == "D" else APP for kind in pattern]
    before = json.dumps(tasks)
    for submitter in (submit_array_job, submit_mps_job):
        result = submitter(tasks, dependency="afterok:32")
        code = "script_arguments_invalid" if submitter is submit_array_job else "mps_task_requires_cuda_platform"
        assert not result["success"] and result["code"] == code
        for kind, key in [("D", "dag_indices"), ("E", "external_indices")]:
            assert result["context"][key] == [i for i, c in enumerate(pattern) if c == kind]
        action = result["next_action"]
        for word in ("submit_array_job", "job_dir", "node_id", "command", "dependencies", "index"):
            assert word in action
        assert "python" not in action and "executable" not in action
        if submitter is submit_mps_job:
            assert "submit_mps_job" in action and "batch_node_ids" in action
    assert json.dumps(tasks) == before
    assert not scheduler.scripts and not list(Path.cwd().glob("*.sbatch"))


def test_format_and_authority_errors_are_not_array_mixtures(scheduler):
    for tasks in [[APP, {}], [APP, None], [dict(external={})], [dict(APP, typo=1)]]:
        r = submit_array_job(tasks)
        assert "tasks[" in r["context"]["field"] and "dag_indices" not in r["context"]
        assert "python" not in r["next_action"]
    for r in [submit_array_job([dict(APP, **DAG)]), submit_array_job([dict(APP, batch_node_ids=["n"])]),
              submit_job(**APP, job_dir="job", node_id="prod_001")]:
        assert r["code"] == "script_arguments_invalid" and "dag_indices" not in r["context"]
        assert "DAG" in r["next_action"] and "python" not in r["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("invalid", [{}, None, {"node_id": "prod_001"}])
def test_incomplete_task_has_an_indexed_format_error(scheduler, reverse, invalid):
    for submitter in (submit_array_job, submit_mps_job):
        r = submitter([invalid, APP] if reverse else [APP, invalid])
        assert r["code"] == "script_arguments_invalid"
        assert r["context"]["issue"] == "invalid_task"
        assert f"tasks[{0 if reverse else 1}]" in r["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("reverse", [False, True])
def test_composition_precedes_filesystem_checks(scheduler, reverse):
    Path("loop").symlink_to("loop")
    dag = dict(DAG, job_dir="loop")
    for ext in (APP, {"external": dict(APP["external"], paths=["unreachable"])}):
        tasks = [ext, dag] if reverse else [dag, ext]
        result = submit_array_job(tasks)
        assert result["context"]["issue"] == "mixed_array"
        assert "dependencies" in result["next_action"]
    assert not scheduler.scripts


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("same", [False, True])
def test_declared_path_cannot_override_cluster_bind(scheduler, array, same, tmp_path):
    data, alt = tmp_path / "data", tmp_path / "other"
    data.mkdir()
    alt.mkdir()
    entry = f"{data if same else alt}:{data}:ro"
    Path(".mdclaw_cluster.json").write_text(json.dumps({
        "container": {"image": "image.sif", "runtime": "capture_image", "bind_paths": [entry]}
    }))
    r = submit(array, {"executable": "app", "argv": [], "paths": [str(data)]})
    if same:
        assert r["success"], r
        assert entry in scheduler.scripts[0]
        assert scheduler.scripts[0].count(str(data)) == 2
    else:
        assert r["code"] == "invalid_parameter_value"
        assert "bind_paths" in r["next_action"]
        assert not scheduler.scripts


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("prefix", [["--", "run.py"], ["-W", "--", "-m", "app"], ["run.py"]])
def test_legacy_options_start_after_the_program_selector(scheduler, monkeypatch, prefix, array):
    image()
    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                        lambda p, **kw: "local" if str(p) == "/tmp/in$X.pdb" else None)
    for args, code in [(["--input-file", "/tmp/in$X.pdb"], "submission_path_not_shared"),
                       (["--target-dir", "absent"], "container_bind_missing")]:
        p = {"executable": "python", "argv": prefix + args}
        assert submit(array, p)["code"] == code
    assert not scheduler.scripts
    positional = {"executable": "python", "argv": prefix + ["--", "--target-dir", "absent"]}
    assert submit(array, positional)["success"]


@pytest.mark.parametrize("array", [False, True])
def test_read_only_parent_also_covers_the_working_directory(scheduler, array, tmp_path):
    data = tmp_path / "input"
    data.touch()
    entry = f"{tmp_path}:{tmp_path}:ro"
    Path(".mdclaw_cluster.json").write_text(json.dumps({
        "container": {"image": "image.sif", "runtime": "capture_image", "bind_paths": [entry]}
    }))
    result = submit(array, {"executable": "app", "argv": ["input"], "paths": ["input"]})
    assert result["success"], result
    assert f"--bind {entry} image.sif" in scheduler.scripts[0]


@pytest.mark.parametrize("array", [False, True])
def test_cli_keeps_explicit_and_empty_declarations(scheduler, array, capsys, tmp_path):
    from tests.test_slurm_external_cli import _invoke

    image()
    name = "水 $X *"
    Path(name).touch()
    payload = {"executable": "app", "argv": ["--target-dir", "absent", name]}
    for paths in [[], [name]]:
        obj = dict(payload, paths=paths)
        field = {"tasks": [{"external": obj}]} if array else {"external": obj}
        tool = "submit_array_job" if array else "submit_job"
        result = _invoke(capsys, tool, "--json-input", json.dumps(field))
        assert result["success"], result
        assert records()[-1] == dict(payload, paths=[str(tmp_path / p) for p in paths])
        assert (str(tmp_path / name) in scheduler.scripts[-1]) == bool(paths)
    assert not Path("absent").exists()


@pytest.mark.parametrize("array", [False, True])
def test_mount_coverage_uses_the_source_on_disk(scheduler, array, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "input"
    source.touch()
    actual = tmp_path / "other" / "sub"
    actual.mkdir(parents=True)
    (data / "link").symlink_to(actual)
    entry = f"{data}/link/..:{data}:ro"
    Path(".mdclaw_cluster.json").write_text(json.dumps({
        "container": {"image": "image.sif", "runtime": "capture_image", "bind_paths": [entry]}
    }))
    r = submit(array, {"executable": "app", "argv": [str(source)], "paths": [str(source)]})
    assert r["code"] == "invalid_parameter_value" and "bind_paths" in r["next_action"]
    assert not scheduler.scripts
