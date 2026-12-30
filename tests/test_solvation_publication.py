"""A dry route needs a valid plan, and a published water box needs a valid record."""

import json
from pathlib import Path

import pytest

from mdclaw._common import sha256_file
from mdclaw._node import create_node, read_node
from mdclaw.solvation import water
from mdclaw.structure.crystal_waters import topology_water_count
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.plans import get_study_plan
from tests.test_crystal_water_inputs import _fep_study
from tests.test_fallback_water_identity import _prepared
from tests.test_solvation_preflight import _fake_memgen


@pytest.mark.parametrize("fault", ["empty", "missing_jobs", "bad_decision", "bad_goal"])
def test_invalid_plan_body_cannot_select_water_defaults(tmp_path, fault):
    study, job = _fep_study(tmp_path)
    path = study / "study_plan.json"
    original = path.read_text()
    record = json.loads(original)
    plan = record["plan"]
    if fault == "empty":
        plan.clear()
    elif fault == "missing_jobs":
        del plan["jobs"]
    elif fault == "bad_decision":
        plan["decision"] = []
    else:
        plan["md_goal"] = " "
    path.write_text(json.dumps(record))
    node = create_node(str(job), "prep")["node_id"]
    options = dict(job_dir=str(job), node_id=node, process_proteins=False)
    result = prepare_complex(**options)
    assert result.get("code") == "study_plan_invalid", result.get("keep_waters")
    assert "pending" in result["next_action"]
    assert read_node(str(job), node)["status"] == "pending"
    assert not list((job / "nodes" / node).rglob("merged.pdb"))
    read = get_study_plan(str(study))
    assert not read["success"] and read["errors"] and read["plan"] is None
    path.write_text(original)
    retry = prepare_complex(**options)
    assert retry["success"] and retry["keep_waters"] == "none"
    assert retry["crystal_waters"]["kept_count"] == 0


def test_valid_custom_plan_does_not_require_workflow_steps(tmp_path):
    study, job = _fep_study(tmp_path)
    path = study / "study_plan.json"
    record = json.loads(path.read_text())
    record["plan"].pop("workflow_steps")
    path.write_text(json.dumps(record))
    assert get_study_plan(str(study))["success"]
    node = create_node(str(job), "prep")["node_id"]
    result = prepare_complex(job_dir=str(job), node_id=node, process_proteins=False)
    assert result["success"] and result["keep_waters"] == "metal-site"
    assert result["crystal_waters"]["kept_count"] == 1


@pytest.mark.parametrize("node_mode", [False, True])
@pytest.mark.parametrize("fault", ["metadata", "box", "identity", "publication", None])
def test_packmol_publishes_only_a_complete_box(tmp_path, monkeypatch, node_mode, fault):
    path = _prepared(tmp_path, "WAT")
    _fake_memgen(monkeypatch)
    job = str(tmp_path / "job")
    if node_mode:
        node = create_node(job, "solv", parent_node_ids=["prep_001"])["node_id"]
        options = dict(job_dir=job, node_id=node)
    else:
        options = dict(pdb_file=str(path), output_dir=str(tmp_path))

    def fail_write(*args, **kwargs):
        raise OSError("simulated record write failure")

    if fault == "metadata":
        monkeypatch.setattr(water, "_write_solvation_metadata", fail_write)
    elif fault == "box":
        monkeypatch.setattr(water, "_write_box_dimensions_json", lambda *args: None)
        monkeypatch.setattr("mdclaw.solvation._base._write_box_dimensions_json", lambda *args: None)
    elif fault == "identity":
        monkeypatch.setattr(water, "_restore_packmol_solute_identity",
                            lambda *a, **kw: {"solute_identity_preserved": False})
    elif fault == "publication":
        replace = Path.replace

        def fail_final_rename(self, target):
            if Path(target).name == "wet.pdb":
                raise OSError("simulated final rename failure")
            return replace(self, target)

        monkeypatch.setattr(Path, "replace", fail_final_rename)

    result = water.solvate_structure(**options, water_model="tip3p", output_name="wet")
    out = Path(result["output_dir"])
    pdb = out / "wet.pdb"
    audit = out / "solvation_metadata.json"
    box = out / "box_dimensions.json"
    if fault:
        assert not result["success"] and result["errors"]
        assert not result.get("output_file") and not result.get("box_dimensions_file")
        assert not list(out.rglob("wet.pdb"))
        assert not audit.exists() and not box.exists()
        if node_mode:
            assert read_node(job, node)["status"] == "failed"
        return
    assert result["success"], result["errors"]
    assert Path(result["output_file"]) == pdb and Path(result["box_dimensions_file"]) == box
    record = json.loads(audit.read_text())
    assert record["output_file"] == str(pdb) and record["output_pdb_sha256"] == sha256_file(pdb)
    assert json.loads(box.read_text()) == record["box_dimensions"]
    assert record["parameters"]["water_model"] == "tip3p"
    assert topology_water_count(pdb, None, None) == 1
    if node_mode:
        assert read_node(job, node)["status"] == "completed"


def test_packmol_keeps_raw_failure_diagnostics_separate(tmp_path, monkeypatch):
    path = _prepared(tmp_path, "WAT")
    _fake_memgen(monkeypatch)
    pack = water.packmol_memgen_wrapper.run

    def forced(args, **kwargs):
        outcome = pack(args, **kwargs)
        Path(args[args.index("-o") + 1] + "_FORCED").write_text("diagnostics")
        outcome.stdout = "Ended without perfect packing"
        return outcome

    monkeypatch.setattr(water.packmol_memgen_wrapper, "run", forced)
    result = water.solvate_structure(pdb_file=str(path), output_dir=str(tmp_path), water_model="tip3p")
    assert result["code"] == "packmol_packing_quality_failed"
    assert Path(result["forced_output_file"]).read_text() == "diagnostics"
    assert not result.get("output_file") and not result.get("packmol_primary_output_file")
    assert not (Path(result["output_dir"]) / "solvated.pdb").exists()


def test_box_and_metadata_cannot_be_published_in_different_directories(tmp_path, monkeypatch):
    path = _prepared(tmp_path, "WAT")
    _fake_memgen(monkeypatch)
    result = water.solvate_structure(pdb_file=str(path), output_dir=str(tmp_path), water_model="tip3p",
                                      output_name="../outside")
    assert not result["success"] and result["next_action"]
    assert not (tmp_path / "outside.pdb").exists()


def test_publication_preserves_preexisting_artifacts(tmp_path, monkeypatch):
    path = _prepared(tmp_path, "WAT")
    job = str(tmp_path / "job")
    node = create_node(job, "solv", parent_node_ids=["prep_001"])["node_id"]
    directory = Path(job, "nodes", node, "artifacts")
    directory.mkdir(exist_ok=True)
    for name in ["solvated.pdb", "solvation_metadata.json", "box_dimensions.json"]:
        (directory / name).write_text("original")
    _fake_memgen(monkeypatch)
    result = water.solvate_structure(job_dir=job, node_id=node, water_model="tip3p")
    assert not result["success"] and not result.get("output_file")
    for name in ["solvated.pdb", "solvation_metadata.json", "box_dimensions.json"]:
        assert (directory / name).read_text() == "original"
    assert path.is_file()
