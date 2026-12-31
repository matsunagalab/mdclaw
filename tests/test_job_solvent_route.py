"""The recorded solvent route must agree across prep, next and the run command."""

import json
from pathlib import Path
import shlex

import pytest

from mdclaw._envelope import next_step
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study import (
    add_study_job, bootstrap_md_workflow, get_study_plan, init_study, record_study_plan,
)
from tests.test_crystal_water_contracts import _atom
from tests.test_envelope import _tools
from tests.test_phosphorylation import _write_ser_pdb


def _plan(regime):
    return {"question": "Check Mg", "md_goal": "Check the route", "jobs": [{"job_id": "main"}],
            "analysis": [], "decision": {}, "solvent_regime": regime}


def _job(root, regime, kind="custom"):
    study = str(root / "study")
    if kind == "custom":
        assert init_study(study)["success"]
        assert record_study_plan(study, _plan(regime))["success"]
        assert add_study_job(study, "main", "jobs/main", create_job_dir=True)["success"]
        job = str(root / "study/jobs/main")
        source = create_node(job, "source")["node_id"]
    else:
        options = {"plan": _plan(regime)} if kind == "plan" else {"solvent_regime": regime}
        boot = bootstrap_md_workflow(study, "Check solvent route", **options)
        job, source = boot["job_dir"], boot["source_node_id"]
    src = root / "source.pdb"
    _write_ser_pdb(src)
    src.write_text(src.read_text().replace("END\n", "TER\n") + _atom(8, 101, 12, res="MG")
                   + _atom(9, 201, 14.4) + "END\n")
    complete_node(job, source, artifacts={"structure_file": str(src)})
    return job, create_node(job, "prep")["node_id"]


@pytest.mark.parametrize("name", ["study.json", "study_plan.json"])
@pytest.mark.parametrize("legacy", [False, True])
def test_route_survives_one_negative_lookup(tmp_path, monkeypatch, name, legacy):
    job, node = _job(tmp_path, "implicit")
    if legacy:
        index = Path(job, "progress.json")
        index.write_text(json.dumps({**json.loads(index.read_text()), "params": {}}))
    path = tmp_path / "study" / name
    real_stat = Path.stat
    missed = False

    def transient_stat(self, *args, **kwargs):
        nonlocal missed
        if self == path and not missed:
            missed = True
            raise FileNotFoundError(path)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", transient_stat)
    result = prepare_complex(job_dir=job, node_id=node, process_proteins=False)
    assert result["success"], result.get("errors")
    assert result["solvent_type"] == "implicit"
    assert not result["retained_ion_files"] and result["crystal_waters"]["kept_count"] == 0


@pytest.mark.parametrize("value", ["IMPLICIT", ["implicit"], None, 0])
def test_study_rejects_unrecognized_regimes(tmp_path, value):
    study = str(tmp_path / "study")
    assert init_study(study)["success"]
    result = record_study_plan(study, _plan(value))
    assert not result["success"] and "solvent_regime" in str(result["errors"])


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_linked_plan_damage_cannot_enable_retention(tmp_path, damage):
    job, node = _job(tmp_path, "implicit")
    path = tmp_path / "study/study_plan.json"
    if damage == "missing":
        path.rename(path.with_suffix(".save"))
    else:
        path.write_text(json.dumps({"plan": _plan(["implicit"])}))
    result = prepare_complex(job_dir=job, node_id=node, process_proteins=False)
    assert result.get("code") == "study_plan_invalid"
    assert result["next_action"] and read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("kind", ["custom", "bootstrap", "plan"])
@pytest.mark.parametrize("regime", ["implicit", "vacuum", "explicit", "membrane"])
def test_next_matches_the_prepared_solvent_route(tmp_path, kind, regime):
    job, node = _job(tmp_path, regime, kind)
    result = prepare_complex(job_dir=job, node_id=node, process_proteins=False)
    assert result["success"], result.get("errors")
    plan = get_study_plan(str(tmp_path / "study"))["plan"]["plan"]
    dry = regime in ("implicit", "vacuum")
    if "workflow_steps" in plan:
        assert any(s["node_type"] == "solv" for s in plan["workflow_steps"]) == (not dry)
    first = next_step(job, node, _tools())
    assert first["node_type"] == ("topo" if dry else "solv")
    child = create_node(job, first["node_type"], parent_node_ids=[node])["node_id"]
    for step in (first, next_step(job, child, _tools()), next_step(job, node, _tools())):
        command = shlex.split(step["run_command"])
        if dry:
            assert "build_amber_system" in command
            assert ("--implicit-solvent" in command) == (regime == "implicit")
        else:
            assert ("embed_in_membrane" if regime == "membrane" else "solvate_structure") in command


def test_dry_prep_precedes_a_stray_pending_solv(tmp_path):
    job, node = _job(tmp_path, "implicit")
    assert prepare_complex(job_dir=job, node_id=node, process_proteins=False)["success"]
    stray = create_node(job, "solv", parent_node_ids=[node])["node_id"]
    for current in (node, stray):
        step = next_step(job, current, _tools())
        assert step["node_type"] == "topo" and "--implicit-solvent GBn2" in step["run_command"]
    # Once an explicit box is actually built, its topology must not get GB flags.
    complete_node(job, stray, artifacts={"solvated_pdb": str(tmp_path / "source.pdb")})
    topo = create_node(job, "topo", parent_node_ids=[stray])["node_id"]
    for current in (stray, topo):
        assert "--implicit-solvent" not in next_step(job, current, _tools())["run_command"]


def test_direct_dry_prep_overrides_default_next(tmp_path):
    job, node = _job(tmp_path, "explicit")
    assert prepare_complex(job_dir=job, node_id=node, process_proteins=False, solvent_type="implicit")["success"]
    step = next_step(job, node, _tools())
    assert step["node_type"] == "topo" and "--implicit-solvent GBn2" in step["run_command"]
