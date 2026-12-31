"""Solvent choices must survive CLI re-entry, derived preps and index rebuilds."""

import json
from pathlib import Path

import pytest

from mdclaw._envelope import next_step
from mdclaw._node import complete_node, create_node, read_node, rebuild_progress_index
from mdclaw.structure.phosphorylation import phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study import add_study_job, bootstrap_md_workflow, init_study, record_study_plan
from tests.test_envelope import _tools
from tests.test_job_solvent_route import _job, _plan
from tests.test_md_run_guard import _cli
from tests.test_phosphorylation import _write_ser_pdb


@pytest.mark.parametrize("study", [False, True])
def test_existing_solv_without_a_recorded_regime(tmp_path, study):
    root = str(tmp_path / "study")
    if study:
        plan = _plan("explicit")
        del plan["solvent_regime"]
        assert init_study(root)["success"]
        assert record_study_plan(root, plan)["success"]
        assert add_study_job(root, "main", "jobs/main", create_job_dir=True)["success"]
    job = str(tmp_path / "study/jobs/main")
    source = create_node(job, "source")["node_id"]
    complete_node(job, source, artifacts={})
    prep = create_node(job, "prep")["node_id"]
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    complete_node(job, prep, artifacts={})
    for current in (prep, solv):
        step = next_step(job, current, _tools())
        assert step["action"] == "run" and step["node_id"] == solv
        assert "solvate_structure" in step["run_command"]


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
@pytest.mark.parametrize("mode", [None, "none", "all"])
def test_explicit_conflict_is_recoverable_before_preparation(tmp_path, regime, mode):
    job, prep = _job(tmp_path, regime)
    options = dict(job_dir=job, node_id=prep, process_proteins=False)
    result = prepare_complex(**options, solvent_type="explicit", keep_waters=mode)
    assert result.get("code") == "crystal_waters_route_unsupported"
    assert f"--solvent-type {regime} --keep-waters none" in result["next_action"]
    assert read_node(job, prep)["status"] == "pending"
    retry = prepare_complex(**options, solvent_type=regime, keep_waters="none")
    assert retry["success"] and retry["solvent_type"] == regime
    assert bool(retry["retained_ion_files"]) == (regime == "vacuum")
    assert not retry["crystal_waters"]["kept_count"]
    step = next_step(job, prep, _tools())
    assert step["node_type"] == "topo"
    assert ("--implicit-solvent GBn2" in step["run_command"]) == (regime == "implicit")


def test_explicit_conflict_with_fixed_node_requires_a_branch(tmp_path):
    job, original = _job(tmp_path, "implicit")
    prep = create_node(job, "prep", parent_node_ids=read_node(job, original)["parent_node_ids"],
                       conditions={"solvent_type": "explicit"})["node_id"]
    result = prepare_complex(job_dir=job, node_id=prep, solvent_type="explicit", process_proteins=False)
    assert result.get("retry_same_node") is False
    assert "--solvent-type implicit --keep-waters none" in result["next_action"]
    assert next_step(job, prep, _tools())["action"] == "branch"


@pytest.mark.parametrize("persistent", [False, True])
def test_implicit_topology_requires_a_readable_parent(tmp_path, monkeypatch, persistent):
    job, prep = _job(tmp_path, "implicit")
    assert prepare_complex(job_dir=job, node_id=prep, process_proteins=False)["success"]
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    parent = Path(job, "nodes", prep, "node.json")
    original = Path.read_text
    faults = []

    def read(path, *args, **kwargs):
        if path == parent and (persistent or not faults):
            faults.append(path)
            raise FileNotFoundError(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    step = next_step(job, topo, _tools())
    assert faults
    if persistent:
        assert step["action"] == "repair" and step["code"] == "node_json_invalid"
        assert prep in step["note"] and "run_command" not in step
    else:
        assert "--forcefield ff14SB --implicit-solvent GBn2" in step["run_command"]


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
def test_phosphorylation_and_derived_preps_follow_branch_solvent(tmp_path, regime):
    job, prep = _job(tmp_path, "explicit")
    ser = tmp_path / "ser.pdb"
    _write_ser_pdb(ser)
    complete_node(job, prep, artifacts={"merged_pdb": str(ser)}, metadata={"prep_solvent_type": regime})
    child = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    ptm = phosphorylate_residues(job_dir=job, node_id=child, sites_str="A:65:SEP")
    assert ptm["success"], ptm["errors"]
    derived = create_node(job, "prep", parent_node_ids=[child])["node_id"]
    complete_node(job, derived, artifacts={"merged_pdb": ptm["output_path"]})
    topo = create_node(job, "topo", parent_node_ids=[derived])["node_id"]
    for current in (child, derived, topo):
        step = next_step(job, current, _tools())
        assert step["node_type"] == "topo"
        assert ("--implicit-solvent GBn2" in step["run_command"]) == (regime == "implicit")


@pytest.mark.parametrize("fault", ["stat", "read", "persistent", "corrupt"])
def test_rebuild_cannot_discard_a_named_plan(tmp_path, monkeypatch, fault):
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Check GB", plan_id="gb", solvent_regime="implicit")
    job = boot["job_dir"]
    index = Path(job, "progress.json")
    before = index.read_bytes()
    params = json.loads(before)["params"]
    assert params["study_plan_id"] == "gb"
    method = "stat" if fault == "stat" else "read_text"
    original = getattr(Path, method)
    faults = []

    def lookup(path, *args, **kwargs):
        if path == index and (not faults or fault in ("persistent", "corrupt")):
            faults.append(path)
            if fault == "corrupt":
                return "{"
            raise FileNotFoundError(2, "missing", str(path))
        return original(path, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(Path, method, lookup)
        result = rebuild_progress_index(job)
    if fault in ("persistent", "corrupt"):
        assert not result["success"] and result["code"] == "progress_unreadable"
        assert result["next_action"] and index.read_bytes() == before
    else:
        assert result["success"]
        assert json.loads(index.read_text())["params"] == params


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
@pytest.mark.parametrize("existing", [False, True])
def test_terminal_prep_uses_the_same_next_step(tmp_path, capsys, regime, existing):
    job, prep = _job(tmp_path, regime)
    assert prepare_complex(job_dir=job, node_id=prep, process_proteins=False)["success"]
    if existing:
        create_node(job, "topo", parent_node_ids=[prep])
    code, output = _cli(["--job-dir", job, "--node-id", prep, "prepare_complex"], capsys)
    assert code and output["code"] == "node_terminal"
    step = output["next"]
    assert step["node_type"] == "topo"
    command = step["run_command" if existing else "create_command"]
    assert command in output["next_action"] and "--node-type solv" not in output["next_action"]


@pytest.mark.parametrize("fault", ["missing", "corrupt", "parent_type"])
def test_bad_index_cannot_produce_a_vacuum_command(tmp_path, fault):
    job, prep = _job(tmp_path, "implicit")
    assert prepare_complex(job_dir=job, node_id=prep, process_proteins=False)["success"]
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    index = Path(job, "progress.json")
    if fault == "missing":
        index.unlink()
    elif fault == "corrupt":
        index.write_text("{")
    else:
        progress = json.loads(index.read_text())
        del progress["nodes"][prep]["type"]
        index.write_text(json.dumps(progress))
    step = next_step(job, topo, _tools())
    if fault == "parent_type" and "run_command" in step:
        assert "--implicit-solvent GBn2" in step["run_command"]
    else:
        assert step["action"] == "repair" and "run_command" not in step


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
def test_legacy_explicit_preparation_under_a_dry_plan_does_not_suggest_topology(tmp_path, regime):
    job, prep = _job(tmp_path, regime)
    complete_node(job, prep, artifacts={}, metadata={"prep_solvent_type": "explicit"})
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    for current in (prep, topo):
        step = next_step(job, current, _tools())
        assert step["action"] == "repair" and "run_command" not in step
        assert regime in step["note"]


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
def test_successful_dry_preparation_handoff_matches_next(tmp_path, capsys, regime):
    job, prep = _job(tmp_path, "explicit")
    code, result = _cli(["--job-dir", job, "--node-id", prep, "prepare_complex",
                         "--solvent-type", regime, "--no-process-proteins"], capsys)
    assert not code, result.get("errors")
    branch = result["dag_handoff"]["default_forward_branch"]
    assert branch["node_type"] == result["next"]["node_type"] == "topo"
    assert branch["create_command"] == result["next"]["create_command"]


def test_missing_named_index_rebuild_does_not_offer_a_second_source(tmp_path, capsys):
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Check GB", plan_id="gb", solvent_regime="implicit")
    job = boot["job_dir"]
    index = Path(job, "progress.json")
    index.unlink()
    code, result = _cli(["rebuild_progress_index", "--job-dir", job], capsys)
    assert code and result["code"] == "progress_unreadable"
    assert not index.exists() and result["next"]["action"] == "repair"
    assert "run_command" not in result["next"]


@pytest.mark.parametrize("damage", ["bad_type", "bad_id", "bad_solvent"])
def test_invalid_prep_record_cannot_drop_the_gb_model(tmp_path, damage):
    job, prep = _job(tmp_path, "explicit")
    assert prepare_complex(job_dir=job, node_id=prep, solvent_type="implicit", process_proteins=False)["success"]
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    parent = Path(job, "nodes", prep, "node.json")
    data = json.loads(parent.read_text())
    if damage == "bad_type":
        data["node_type"] = "solv"
    elif damage == "bad_id":
        data["node_id"] = "prep_900"
    else:
        data["metadata"]["prep_solvent_type"] = None
    parent.write_text(json.dumps(data))
    step = next_step(job, topo, _tools())
    assert step["action"] == "repair" and "run_command" not in step


@pytest.mark.parametrize("damage", ["orphan", "bypass", "rebuilt_orphan", "metadata"])
def test_broken_parent_links_block_implicit_advice(tmp_path, damage):
    job, prep = _job(tmp_path, "explicit")
    complete_node(job, prep, artifacts={}, metadata={"prep_solvent_type": "implicit"})
    child = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    complete_node(job, child, artifacts={}, metadata={})
    topo = create_node(job, "topo", parent_node_ids=[child])["node_id"]
    assert "--implicit-solvent GBn2" in next_step(job, topo, _tools())["run_command"]
    path = Path(job, "nodes", topo if damage == "metadata" else child, "node.json")
    data = json.loads(path.read_text())
    if damage == "metadata":
        data["metadata"] = ["invalid"]
    else:
        data["parent_node_ids"] = ["source_001"] if damage == "bypass" else []
    path.write_text(json.dumps(data))
    if damage == "rebuilt_orphan":
        assert rebuild_progress_index(job)["success"]
    step = next_step(job, topo, _tools())
    assert step["action"] == "repair" and "run_command" not in step
