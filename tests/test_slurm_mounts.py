"""Public submissions and the container mount plan consumed by their writers."""
import csv
from itertools import permutations
import json
from pathlib import Path
import shlex

import pytest

from mdclaw import _node
from mdclaw.slurm import configure_container, submit_array_job, submit_job, submit_mps_job
from mdclaw.slurm.execution import MdclawCommand
from tests.test_execution_reservations import _local  # noqa: F401
from tests.test_submission_contract import allocation as allocation


def configure(entries=(), **kwargs):
    cfg = dict(image="fixture.sif", runtime="recorder", bind_paths=list(entries), **kwargs)
    Path(".mdclaw_cluster.json").write_text(json.dumps({"container": cfg}))


def application(kind, paths, **kwargs):
    if kind == "script":
        return submit_job("echo hello", **kwargs)
    payload = dict(executable="app", argv=["--input-file", "data"])
    if paths is not None:
        payload["paths"] = paths
    if kind == "array":
        return submit_array_job([{"external": payload}], **kwargs)
    return submit_job(external=payload, **kwargs)


def mounts(script):
    for line in script.splitlines():
        if " --bind " in line:
            words = shlex.split(line)
            yield words[words.index("--bind") + 1].split(",")


def conflict(result, dest, scheduler):
    assert not result["success"] and result["code"] == "invalid_parameter_value", result
    assert result["context"]["destination"] == str(dest)
    assert len(result["context"]["origins"]) >= 2
    assert "bind_paths" in result["next_action"]
    assert not scheduler.scripts and not list(Path.cwd().rglob("*.sbatch"))


@pytest.mark.parametrize("kind,role", [(k, r) for k in ("single", "array", "script")
                                       for r in ("cwd", "output", "overlay", "declared")
                                       if k != "script" or r != "declared"])
def test_every_required_location_is_protected(allocation, tmp_path, monkeypatch, kind, role):
    other = tmp_path / "docs"
    out = tmp_path / "tests"
    overlay = tmp_path / "src"
    data = tmp_path / "model"
    for path in (other, out, overlay, data):
        path.mkdir()
    dest = dict(cwd=tmp_path, output=out, overlay=overlay, declared=data)[role]
    monkeypatch.setattr("mdclaw.slurm.config.resolve_overlay_source_root", lambda: str(overlay))
    configure([f"{other}:{dest}:ro"], source_mode="overlay" if role == "overlay" else "image")
    result = application(kind, [str(data)] if role == "declared" else [], output_dir=str(out))
    conflict(result, dest, allocation[2])


@pytest.mark.parametrize("kind", ["single", "array", "mps"])
@pytest.mark.parametrize("generated", [False, True])
@pytest.mark.parametrize("role", ["job", "output", "log", "parent-ro", "job-ro"])
def test_workflow_mounts_fail_before_reservation(allocation, tmp_path, kind, generated, role):
    job, ids, scheduler = allocation
    node = ids[0]
    other = tmp_path / "other"
    data = tmp_path / "data"
    other.mkdir()
    data.mkdir()
    target = {"job": job, "output": data, "log": data, "parent-ro": tmp_path, "job-ro": job}[role]
    configure([f"{target if role.endswith('-ro') else other}:{target}:ro"])
    argv = ["mdclaw", "--job-dir", job, "--node-id", node]
    if role == "log":
        argv += ["--log-file", str(data / "log")]
    argv += ["run_production", "--platform", "CUDA"]
    if role == "output":
        argv += ["--output-dir", str(data)]
    command = MdclawCommand(argv) if generated else shlex.join(argv)
    before = _node.read_node(job, node)
    if kind == "single":
        result = submit_job(command, job_dir=job, node_id=node)
    else:
        submit = submit_array_job if kind == "array" else submit_mps_job
        result = submit([dict(job_dir=job, node_id=node, command=command)])
    conflict(result, target, scheduler)
    assert _node.read_node(job, node) == before


@pytest.mark.parametrize("kind", ["single", "array"])
@pytest.mark.parametrize("pair", [("a", "b"), ("a", "a")])
def test_configuration_conflicts_are_order_independent(allocation, tmp_path, kind, pair):
    for p in set(pair):
        Path(p).mkdir()
    for entries in permutations([f"{pair[0]}:/shared:ro", f"{pair[1]}:/shared:rw"]):
        configure(entries)
        conflict(application(kind, []), "/shared", allocation[2])


def test_distinct_destinations_nested_mounts_and_aliases(allocation, tmp_path):
    directory = tmp_path / "data 水"
    directory.mkdir()
    other = tmp_path / "models"
    other.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(directory)
    entries = [f"{alias}:/data:ro", f"{directory}:/data:ro", "models:/data/nested:ro",
               f"{directory}:/second:ro"]
    for variant in permutations(entries):
        configure(variant)
        result = application("single", [])
        assert result["success"], result
        binds, = mounts(allocation[2].scripts[-1])
        assert binds == sorted([str(tmp_path), f"{directory}:/data:ro", f"{directory}:/second:ro",
                                f"{other}:/data/nested:ro"])


def test_destination_does_not_follow_host_links(allocation, tmp_path, monkeypatch):
    src = tmp_path / "data"
    src.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(src)
    # No mount of the host directory containing the link.
    monkeypatch.chdir(src)
    configure([f"{src}:{alias}/sub/../target:ro"])
    result = application("array", [])
    assert result["success"], result
    binds, = mounts(allocation[2].scripts[0])
    assert f"{src}:{alias}/target:ro" in binds


@pytest.mark.parametrize("value", ["a:relative", "a:/x:invalid", "a:/x:ro:rw", 7, ":/x", "a\x00"])
def test_bad_bind_contract(allocation, value):
    Path("a").mkdir()
    configure([value])
    result = application("array", [])
    assert result["code"] == "invalid_parameter_value" and "bind_paths" in result["next_action"]
    assert not allocation[2].scripts


@pytest.mark.parametrize("flag", ["--bind /tmp", "-B /tmp", "-B/tmp", "-eB/tmp", "--bind=/tmp",
                                  "--mount=type=bind,src=/a,dst=/b", "--mount type=bind,src=/a,dst=/b"])
def test_runtime_mount_overrides_are_not_a_second_input(allocation, flag):
    configure(extra_flags=flag)
    result = application("single", [])
    assert result["code"] == "container_extra_flags_invalid" and "bind_paths" in result["next_action"]
    assert not allocation[2].scripts
    assert configure_container(extra_flags=flag)["code"] == result["code"]
    assert application("array", [], environment="export X=ok")["success"]
    assert " --bind " not in allocation[2].scripts[-1]


def test_configured_mounts_need_shared_storage(allocation, tmp_path, monkeypatch):
    local = tmp_path / "local"
    local.mkdir()
    configure([f"{local}:/tools:ro"])
    monkeypatch.setattr("mdclaw.slurm.paths.unshared_reason",
                        lambda p, **kw: "local" if Path(p) == local else None)
    r = application("array", [])
    assert r["code"] == "submission_path_not_shared" and "bind_paths" in r["next_action"]
    assert not allocation[2].scripts


def test_per_task_file_visibility_and_parent_permissions(allocation, tmp_path):
    parent = tmp_path / "read"
    parent.mkdir()
    a = parent / "a"
    a.touch()
    b = tmp_path / "second" / "b"
    b.parent.mkdir()
    b.touch()
    configure([f"{parent}:{parent}:ro"])
    tasks = [dict(external=dict(executable="app", argv=[], paths=[str(f)])) for f in [a, b]]
    result = submit_array_job(tasks)
    assert result["success"], result
    first, second = mounts(allocation[2].scripts[0])
    expected = {str(tmp_path), f"{parent}:{parent}:ro"}
    assert set(first) == expected
    assert set(second) == expected | {str(b)}


def test_render_uses_validated_mapping_after_alias_change(allocation, tmp_path, monkeypatch):
    from mdclaw.slurm import submit
    a, b = tmp_path / "one", tmp_path / "two"
    a.mkdir()
    b.mkdir()
    link = tmp_path / "link"
    link.symlink_to(a)
    configure([f"{link}:/data:ro"])
    generate = submit._generate_sbatch_script

    def switch(**kwargs):
        link.unlink()
        link.symlink_to(b)
        return generate(**kwargs)

    monkeypatch.setattr(submit, "_generate_sbatch_script", switch)
    assert application("single", [])["success"]
    binds, = mounts(allocation[2].scripts[0])
    assert f"{a}:/data:ro" in binds and f"{b}:/data:ro" not in binds


def test_mount_order_follows_destination_ancestry(allocation, tmp_path):
    parent = tmp_path / "z"
    child = tmp_path / "a"
    parent.mkdir()
    child.mkdir()
    expected = [f"{parent}:/examples:ro", f"{child}:/examples/nested:ro"]
    for entries in permutations(expected):
        configure(entries)
        assert application("array", [])["success"]
        binds, = mounts(allocation[2].scripts[-1])
        assert [item for item in binds if ":/examples" in item] == expected


def test_no_child_mount_under_a_file(allocation, tmp_path):
    target = tmp_path / "file"
    target.touch()
    configure([f"{target}:/input:ro", f"{tmp_path}:/input/data:ro"])
    conflict(application("single", []), "/input", allocation[2])


@pytest.mark.parametrize("suffix", ["", "/child"])
def test_nested_target_type_follows_the_mounted_tree(allocation, tmp_path, suffix):
    data = tmp_path / "parent"
    data.mkdir()
    (data / "file").touch()
    configure([f"{data}:/stage", f"{tmp_path}:/stage/file{suffix}"])
    conflict(application("single", []), f"/stage/file{suffix}", allocation[2])


@pytest.mark.parametrize("flag", ["--env", "--env-file", "other.sif", "--unknown", "--env X=1 -B/x"])
def test_flags_cannot_consume_or_displace_the_plan(allocation, flag):
    configure(extra_flags=flag)
    result = application("single", [])
    assert result["code"] == "container_extra_flags_invalid" and not allocation[2].scripts


@pytest.mark.parametrize("value", ["a,b", "a:/bad\rname", "\ud800:/broken:ro"])
def test_unrepresentable_bind_is_a_structured_error(allocation, value):
    Path("a,b").touch()
    Path("a").touch()
    configure([value])
    result = application("array", [])
    assert result["code"] == "invalid_parameter_value" and not allocation[2].scripts


def test_only_emitted_sources_need_bind_encoding(allocation, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    file = data / "a,b"
    file.touch()
    configure([f"{data}:{data}:ro"])
    assert application("array", [str(file)])["success"]
    assert "a,b" not in allocation[2].scripts[0]


def test_implicit_destination_preserves_name_outside_visible_tree(allocation, tmp_path, monkeypatch):
    source = tmp_path / "data"
    source.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(source)
    monkeypatch.chdir(source)
    configure(["../alias"])
    assert application("single", [])["success"]
    assert f"{source}:{alias}" in next(mounts(allocation[2].scripts[0]))


@pytest.mark.parametrize("submit", [submit_job, submit_array_job, submit_mps_job])
def test_dag_alias_cannot_redirect_the_validated_job(allocation, tmp_path, submit):
    job, ids, scheduler = allocation
    alias = tmp_path / "alias"
    alias.symlink_to(job)
    configure([f"{tmp_path}:{alias}:ro"])
    cmd = MdclawCommand(("mdclaw", "--job-dir", str(alias), "--node-id", ids[0],
                         "run_production", "--platform", "CUDA"))
    before = _node.read_node(job, ids[0])
    task = dict(job_dir=job, node_id=ids[0])
    result = submit(cmd, **task) if submit is submit_job else submit([dict(task, command=cmd)])
    conflict(result, alias, scheduler)
    assert _node.read_node(job, ids[0]) == before


def test_read_only_data_can_coexist_with_dag_writes(allocation):
    job, ids, scheduler = allocation
    reference = Path(job) / "reference"
    reference.mkdir()
    entry = f"{reference}:{reference}:ro"
    configure([entry])
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production --platform CUDA"
    result = submit_job(cmd, job_dir=job, node_id=ids[0])
    assert result["success"], result
    assert entry in next(mounts(scheduler.scripts[0]))


def test_external_options_do_not_require_writes(allocation, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    configure([f"{data}:{data}:ro"])
    result = submit_job("worker --output-dir data")
    assert result["success"], result


def test_worker_environment_cannot_add_unchecked_mounts(allocation):
    import os
    import subprocess

    configure()
    assert application("single", [])["success"]
    keys = [f"{runtime}_{option}" for runtime in ("APPTAINER", "SINGULARITY")
            for option in ("BIND", "BINDPATH", "MOUNT")]
    script = allocation[2].scripts[0]
    proc = subprocess.run(["bash", "-c", "recorder() { env; }\n" + script],
                          env={**os.environ, **dict.fromkeys(keys, "inherited")}, check=True,
                          text=True, capture_output=True)
    assert "inherited" not in proc.stdout


@pytest.mark.parametrize("reverse", [False, True])
def test_create_requirements_are_merged_before_checking(allocation, reverse):
    job, ids, scheduler = allocation
    configure()
    log = "--log-file d/s"
    args = f"--job-dir {job} --node-id {ids[0]} run_production --platform CPU --output-dir d"
    command = "mdclaw " + (f"{args} {log}" if reverse else f"{log} {args}")
    result = submit_job(command, job_dir=job, node_id=ids[0])
    assert result["success"], result
    assert Path("d").is_dir()
    assert next(mounts(scheduler.scripts[0])).count(str(Path("d").absolute())) == 1


def test_missing_bind_recovery_preserves_an_empty_list(allocation):
    configure(["missing"])
    result = application("single", [])
    assert result["code"] == "container_bind_missing"
    args = shlex.split(result["next_action"])
    assert json.loads(args[args.index("--json-input") + 1]) == {"bind_paths": []}


@pytest.mark.parametrize("variant", ["same", "trailing", "relative", "dot", "ro", "redirect"])
def test_mps_worker_rejects_overlapping_pipe_before_startup(allocation, tmp_path, variant):
    import subprocess

    job, ids, scheduler = allocation
    temp = tmp_path / "run"
    temp.mkdir()
    pipe = temp / "mdclaw-mps-123" / "pipe"
    entry = {"ro": f"{temp}:{temp}:ro", "redirect": f"{tmp_path}:{temp}"}.get(variant, f"{tmp_path}:{pipe}:ro")
    configure([entry], extra_flags="--compat")
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production --platform CUDA"
    result = submit_mps_job([dict(job_dir=job, node_id=ids[0], command=cmd)])
    assert result["success"], result
    root = {"trailing": f"{temp}/", "relative": "run", "dot": f"{temp}/."}.get(variant, str(temp))
    shell = "mkdir() { exit 77; }\n" + scheduler.scripts[0]
    proc = subprocess.run(["bash", "-c", shell], text=True, capture_output=True,
                          env=dict(TMPDIR=root, PATH="/usr/bin:/bin", SLURM_JOB_ID="123"))
    assert proc.returncode == 1 and "pipe" in proc.stderr
    assert not pipe.exists()
    assert '--env "CUDA_MPS_PIPE_DIRECTORY=' in shell and '--env "MDCLAW_MPS_SLOT=' in shell


@pytest.mark.parametrize("suffix", ["", "/target"])
def test_destination_inside_mounted_symlink_is_unreliable(allocation, tmp_path, suffix):
    src = tmp_path / "data"
    src.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(src)
    configure([f"{src}:{alias}{suffix}:ro"])
    conflict(application("array", []), str(alias) + suffix, allocation[2])


@pytest.mark.parametrize("name", ['line\nbreak', 'a"b'])
def test_bind_is_one_runtime_csv_record(allocation, tmp_path, name):
    import io

    path = tmp_path / name
    path.touch()
    configure([f"{path}:/stage:ro"])
    assert application("single", [])["success"]
    script = allocation[2].scripts[0].split("# Job command\n")[1]
    tokens = shlex.split(script)
    raw = tokens[tokens.index("--bind") + 1]
    assert list(csv.reader(io.StringIO(raw), strict=True)) == [[str(tmp_path), f"{path}:/stage:ro"]]


def test_image_cannot_supply_another_bind(allocation):
    image = "--bind=/tmp:/app"
    assert configure_container(image=image)["code"] == "invalid_parameter_value"
    Path(".mdclaw_cluster.json").write_text(json.dumps({"container": {"image": image}}))
    assert application("array", [])["code"] == "invalid_parameter_value"
    assert not allocation[2].scripts


@pytest.mark.parametrize("case", ["write", "redirect"])
def test_dag_effective_destination(allocation, tmp_path, case):
    job, ids, scheduler = allocation
    if case == "write":
        arg = job
        configure([f"{tmp_path}:{tmp_path}:ro", f"{job}:{job}:rw"])
    else:
        temp = tmp_path / "tmp"
        (temp / "child").mkdir(parents=True)
        other = tmp_path / "other"
        other.mkdir()
        (other / "child").symlink_to(tmp_path)
        arg = str(temp / "child" / ".." / ".." / "job")
        configure([f"{other}:{temp}:ro"])
    cmd = f"mdclaw --job-dir {arg} --node-id {ids[0]} run_production --platform CUDA"
    result = submit_job(cmd, job_dir=job, node_id=ids[0])
    if case == "write":
        assert result["success"], result
        assert next(mounts(scheduler.scripts[0])) == [f"{tmp_path}:{tmp_path}:ro", job]
    else:
        assert result["code"] == "invalid_parameter_value" and not scheduler.scripts


def test_implicit_absolute_destination_uses_the_same_normalization(allocation, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    data = tmp_path / "target"
    data.mkdir()
    configure(["/" + str(data), f"{other}:{data}:ro"])
    conflict(application("single", []), data, allocation[2])


@pytest.mark.parametrize("end", ["\n", " ", "\t", "\u3000"])
def test_runtime_field_trimming_cannot_change_file_identity(allocation, tmp_path, end):
    import io

    path = tmp_path / ("entry" + end)
    path.touch()
    configure()
    assert application("single", [str(path)])["success"]
    tokens = shlex.split(allocation[2].scripts[0].split("# Job command\n")[1])
    record, = csv.reader(io.StringIO(tokens[tokens.index("--bind") + 1]), strict=True)
    assert record == [str(tmp_path), f"{path}:{path}:rw"]


@pytest.mark.parametrize("submit", [submit_job, submit_array_job, submit_mps_job])
@pytest.mark.parametrize("file", ["progress.json", "nodes/prod_001/node.json"])
def test_atomic_dag_records_cannot_be_file_mounts(allocation, submit, file):
    job, ids, scheduler = allocation
    record = Path(job) / file
    before = record.read_bytes()
    configure([f"{record}:{record}:rw"])
    args = dict(job_dir=job, node_id=ids[0])
    cmd = f"mdclaw --job-dir {job} --node-id {ids[0]} run_production --platform CUDA"
    result = submit(cmd, **args) if submit is submit_job else submit([dict(args, command=cmd)])
    conflict(result, record, scheduler)
    assert record.read_bytes() == before


@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_scheduler_must_allow_atomic_registry_replacement(allocation, tmp_path, mode):
    from mdclaw.node.constants import SCHEMA_VERSION
    from mdclaw.node.round_registry import REGISTRY_NAME, publish

    job = tmp_path / "rounds"
    job.mkdir()
    scheme = dict(scheme_id="rep", start=dict(node_ids=["eq_001"], n_replicas=1), policy="replicas",
                  stage_tool="run_production", stage_args={}, seed=1)
    publish(job, dict(schema_version=SCHEMA_VERSION, nodes={}, params=dict(sampling_schemes={"rep": scheme})))
    record = job / REGISTRY_NAME
    before = record.read_bytes()
    config = dict(image="fixture.sif", runtime="recorder", bind_paths=[f"{record}:{record}:{mode}"])
    Path(".mdclaw_cluster.json").write_text(json.dumps({"container": config}))
    result = submit_job(f"mdclaw close_rounds --job-dir {job} --scheme-id rep")
    assert result["code"] == "invalid_parameter_value"
    assert result["context"]["destination"] == str(record)
    assert not allocation[2].scripts and record.read_bytes() == before
