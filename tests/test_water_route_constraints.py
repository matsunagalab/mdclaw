"""A retry is useful only if the node can accept a valid correction."""

import json
import shlex
from pathlib import Path

import pytest

from mdclaw._envelope import dag_context
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.fep.abfe import build_decoupled_system
from mdclaw.fep.build import build_hybrid_system
from mdclaw.node.failure import trace_failure
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_crystal_water_contracts import _atom, _box
from tests.test_crystal_water_inputs import _fep_study
from tests.test_crystal_waters import _water


def _check_recovery(job, node, result, *, branch):
    assert read_node(job, node)["status"] == "pending"
    trace = trace_failure(job, node)
    advice = dag_context(job, node, {})["next"]
    assert trace["can_retry_same_node"] is not branch
    assert advice["action"] == ("branch" if branch else "run")
    if branch:
        assert result["retry_same_node"] is False
        assert all("no new node" not in hint.lower() for hint in result.get("hints", []))
        assert trace["next_commands"] == [advice["create_command"]] == [result["next_command"]]
        original = read_node(job, node)
        assert shlex.split(result["next_command"])[-4:] == [
            "--node-type", original["node_type"], "--parent-node-ids", *original["parent_node_ids"]]


@pytest.mark.parametrize("fixed,requested", [("all", None), ("metal-site", "none"), ("none", "all")])
def test_fep_prep_recovery_uses_the_allowed_modes(tmp_path, fixed, requested):
    _, path = _fep_study(tmp_path)
    job = str(path)
    node = create_node(job, "prep", conditions={"keep_waters": fixed})["node_id"]
    result = prepare_complex(job_dir=job, node_id=node, keep_waters=requested)
    _check_recovery(job, node, result, branch=fixed != "none")
    assert "--keep-waters none" in result["next_action"]
    if fixed == "none":
        retried = prepare_complex(job_dir=job, node_id=node, keep_waters="none")
        assert retried["success"] and read_node(job, node)["status"] == "completed"


@pytest.mark.parametrize("fixed,requested,corrected", [
    ({"keep_waters": "all", "solvent_type": "explicit"}, "implicit", ("explicit", "all")),
    ({"solvent_type": "explicit"}, "implicit", ("explicit", "all")),
    ({"keep_waters": "all"}, "vacuum", ("explicit", "all")),
    ({"keep_waters": "metal-site"}, "implicit", ("explicit", "metal-site")),
    ({"keep_waters": "ALL", "solvent_type": "EXPLICIT"}, "implicit", ("explicit", "all")),
    ({"solvent_type": "implicit"}, "explicit", ("implicit", "none")),
    ({"keep_waters": "all", "solvent_type": "implicit"}, "explicit", None),
    ({"keep_waters": "metal-site", "solvent_type": "vacuum"}, "implicit", None),
])
def test_prep_recovery_considers_both_solvent_and_retention(tmp_path, fixed, requested, corrected):
    src = tmp_path / "source.pdb"
    src.write_text(_atom(1, 101, 0, res="ZN") + _atom(2, 201, 2.4) + "END\n")
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Test explicit solvation")
    job = boot["job_dir"]
    complete_node(job, boot["source_node_id"], artifacts={"structure_file": str(src)})
    node = create_node(job, "prep", conditions=fixed)["node_id"]
    result = prepare_complex(job_dir=job, node_id=node, solvent_type=requested, keep_waters="all")
    assert result.get("code") == "crystal_waters_route_unsupported"
    _check_recovery(job, node, result, branch=corrected is None)
    if corrected is None:
        assert "--keep-waters none" in result["next_action"]
    else:
        solvent, mode = corrected
        assert f"--solvent-type {solvent}" in result["next_action"]
        assert f"--keep-waters {mode}" in result["next_action"]
        retry = prepare_complex(job_dir=job, node_id=node, solvent_type=solvent, keep_waters=mode)
        assert retry["success"] and retry["keep_waters"] == mode


def _bulk_parent(tmp_path, model="tip3p"):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    complete_node(job, prep, artifacts={})
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    artifacts = Path(job, "nodes", solv, "artifacts")
    artifacts.mkdir(exist_ok=True)
    (artifacts / "solvated.pdb").write_text(_water(1, 10) + "END\n")
    (artifacts / "box_dimensions.json").write_text(json.dumps(dict(box_a=35, box_b=35, box_c=35)))
    complete_node(job, solv, artifacts={"solvated_pdb": "artifacts/solvated.pdb",
                                        "box_dimensions": "artifacts/box_dimensions.json"},
                  metadata={"water_model": model, "crystal_waters": {"count": 0}} if model else {})
    return job, solv


@pytest.mark.parametrize("builder,options", [
    (build_hybrid_system, {"mutation": "A:A1G"}),
    (build_decoupled_system, {}),
])
@pytest.mark.parametrize("fixed,requested", [("opc", "opc"), ("opc", None), ("tip3p", "opc"), (None, "opc")])
def test_alchemical_model_recovery_checks_parent_and_conditions(tmp_path, builder, options, fixed, requested):
    job, solv = _bulk_parent(tmp_path)
    conditions = {"water_model": fixed} if fixed else {}
    node = create_node(job, "topo", parent_node_ids=[solv], conditions=conditions)["node_id"]
    result = builder(job_dir=job, node_id=node, water_model=requested, **options)
    assert result.get("code") == "solvation_topology_water_model_mismatch"
    _check_recovery(job, node, result, branch=fixed == "opc")
    assert "tip3p" in result["next_action"] and "build_amber_system" not in result["next_action"]
    if fixed != "opc":
        assert builder.__name__ in result["next_action"]


@pytest.mark.parametrize("builder,options", [
    (build_hybrid_system, {"mutation": "A:A1G"}),
    (build_decoupled_system, {}),
])
@pytest.mark.parametrize("fixed,requested", [("opc", None), (None, "opc"), ("tip3p", "opc")])
def test_alchemical_retained_parent_precedes_model_conflict(tmp_path, builder, options, fixed, requested):
    job = str(tmp_path / "job")
    src = create_node(job, "source")["node_id"]
    complete_node(job, src, artifacts={})
    job, solv, box = _box(tmp_path)
    conditions = {"water_model": fixed} if fixed else {}
    node = create_node(job, "topo", parent_node_ids=[solv], conditions=conditions)["node_id"]
    result = builder(job_dir=job, node_id=node, water_model=requested, **options)
    assert result.get("code") == "crystal_waters_tool_unsupported"
    assert "--keep-waters none" in result["next_action"]
    assert read_node(job, node)["status"] == "pending"
    trace = trace_failure(job, node)
    advice = dag_context(job, node, {})["next"]
    assert not trace["can_retry_same_node"] and advice["action"] == "branch"
    assert trace["next_commands"] == [advice["create_command"]] == [result["next_command"]]
    assert shlex.split(result["next_command"])[-4:] == ["--node-type", "prep", "--parent-node-ids", src]

    # An invalid record cannot establish that retention was the problem.
    (box.parent / "solvation_metadata.json").write_text("{")
    result = builder(job_dir=job, node_id=node, water_model=requested, **options)
    assert result.get("code") == "crystal_water_record_invalid"


@pytest.mark.parametrize("fixed", ["opc", "tip3p"])
def test_openmm_hybrid_checks_fixed_model_against_xml_without_a_solv_record(tmp_path, fixed):
    from mdclaw.fep.build import BuildStepError, _resolve_inputs

    job, solv = _bulk_parent(tmp_path, model=None)
    node = create_node(job, "topo", parent_node_ids=[solv], conditions={"water_model": fixed})["node_id"]
    kwargs = dict(job_dir=job, node_id=node, mutation="A:A1G", pdb_file=None, forcefield=None,
                  water_model=None, hmr=False, is_membrane=False, ligand_chemistry=None, disulfide_bonds=None,
                  box_dimensions=None, mutant_backend="pdbfixer", n_windows=5, lambda_schedule=None,
                  softcore_alpha=0.5, output_name="test", endstate_builder="openmm",
                  forcefield_xml=["amber14-all.xml", "amber14/tip3p.xml"])
    if fixed == "opc":
        with pytest.raises(BuildStepError) as err:
            _resolve_inputs(**kwargs)
        assert err.value.code == "node_execution_context_invalid"
        assert read_node(job, node)["status"] == "pending"
    else:
        assert _resolve_inputs(**kwargs).water_model == fixed


@pytest.mark.parametrize("solvent,expected", [("explicit", "metal-site"), ("implicit", "none")])
def test_water_defaults_do_not_require_a_materialized_node(tmp_path, solvent, expected):
    from mdclaw.structure.crystal_waters import resolve_keep_waters

    # The execution context guard owns missing-node errors. Inferring the
    # actual arguments for it must work before any conditions can be read.
    plan = resolve_keep_waters(None, solvent_type=solvent, job_dir=str(tmp_path), node_id="prep_001")
    assert plan["mode"] == expected
    assert not (tmp_path / "nodes").exists()


def _zinc_study(tmp_path, regime, **fixed):
    from tests.test_phosphorylation import _write_ser_pdb

    src = tmp_path / "source.pdb"
    _write_ser_pdb(src)
    src.write_text(src.read_text().replace("END\n", "TER\n") + _atom(8, 101, 12, res="ZN")
                   + _atom(9, 201, 14.4) + "END\n")
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Check solvent intent", solvent_regime=regime)
    job = boot["job_dir"]
    complete_node(job, boot["source_node_id"], artifacts={"structure_file": str(src)})
    node = create_node(job, "prep", conditions=fixed)["node_id"]
    return dict(job_dir=job, node_id=node, process_proteins=False)


@pytest.mark.parametrize("regime", ["implicit", "vacuum"])
@pytest.mark.parametrize("fixed", [{}, {"solvent_type": "explicit"}, {"keep_waters": "metal_site"}])
def test_dry_study_recovery_matches_plan_and_node(tmp_path, regime, fixed):
    opts = _zinc_study(tmp_path, regime, **fixed)
    result = prepare_complex(**opts, keep_waters="all")
    assert result["code"] == "crystal_waters_route_unsupported"
    _check_recovery(opts["job_dir"], opts["node_id"], result, branch=bool(fixed))
    assert f"--solvent-type {regime} --keep-waters none" in result["next_action"]
    if not fixed:
        retry = prepare_complex(**opts, solvent_type=regime, keep_waters="none")
        assert retry["success"], retry.get("errors")
        if regime == "implicit":
            assert not retry["retained_ion_files"]


def test_implicit_study_default_excludes_explicit_ions(tmp_path):
    result = prepare_complex(**_zinc_study(tmp_path, "implicit"))
    assert result["success"], result.get("errors")
    assert result["solvent_type"] == "implicit" and result["keep_waters"] == "none"
    assert not result["retained_ion_files"]


@pytest.mark.parametrize("fixed", ["metal_site", ["METAL_SITE"]])
def test_keep_waters_spelling_agrees_across_retry_and_execution(tmp_path, fixed):
    opts = _zinc_study(tmp_path, "explicit", keep_waters=fixed)
    refusal = prepare_complex(**opts, solvent_type="implicit", keep_waters="metal_site")
    _check_recovery(opts["job_dir"], opts["node_id"], refusal, branch=False)
    assert "--solvent-type explicit --keep-waters metal-site" in refusal["next_action"]
    result = prepare_complex(**opts, keep_waters="metal_site")
    assert result["success"] and result["keep_waters"] == "metal-site"
    assert result["crystal_waters"]["kept_count"] == 1


@pytest.mark.parametrize("regime", ["implicit", "vacuum", "membrane", "explicit"])
@pytest.mark.parametrize("request_waters", [False, True])
def test_recorded_plan_without_bootstrap_resolves_prep_route(tmp_path, regime, request_waters):
    from mdclaw.study import add_study_job, init_study, record_study_plan
    from tests.test_phosphorylation import _write_ser_pdb

    study = str(tmp_path / "study")
    plan = {"question": "Test solvent choice", "md_goal": "Check Zn",
            "jobs": [{"job_id": "main"}], "analysis": [], "decision": {},
            "solvent_regime": regime}
    assert init_study(study)["success"]
    assert record_study_plan(study, plan)["success"]
    assert add_study_job(study, "main", "jobs/main", create_job_dir=True)["success"]
    job = str(Path(study) / "jobs/main")
    src = tmp_path / "source.pdb"
    _write_ser_pdb(src)
    src.write_text(src.read_text().replace("END\n", "TER\n") + _atom(8, 101, 12, res="ZN")
                   + _atom(9, 201, 14.4) + "END\n")
    source = create_node(job, "source")["node_id"]
    complete_node(job, source, artifacts={"structure_file": str(src)})
    node = create_node(job, "prep")["node_id"]
    result = prepare_complex(job_dir=job, node_id=node, process_proteins=False,
                             keep_waters="metal-site" if request_waters else None)
    if request_waters and regime != "explicit":
        assert result.get("code") == "crystal_waters_route_unsupported"
        _check_recovery(job, node, result, branch=False)
        assert "--keep-waters none" in result["next_action"]
        return
    assert result["success"], result.get("errors")
    assert result["crystal_waters"]["kept_count"] == (1 if regime == "explicit" else 0)
    assert result["solvent_type"] == ("explicit" if regime == "membrane" else regime)
    assert bool(result["retained_ion_files"]) == (regime != "implicit")


@pytest.mark.parametrize("alias,canonical", [
    ("none", "vacuum"), (["No-Solvent"], "vacuum"),
    ("implicit_solvent", "implicit"), ("EXPLICIT-WATER", "explicit"),
])
def test_prep_solvent_alias_round_trip(tmp_path, capsys, alias, canonical):
    import shlex

    from mdclaw._envelope import next_step
    from tests.test_envelope import _tools
    from tests.test_md_run_guard import _cli

    opts = _zinc_study(tmp_path, "explicit", solvent_type=alias, keep_waters="none")
    command = next_step(opts["job_dir"], opts["node_id"], _tools())["run_command"]
    code, result = _cli(shlex.split(command)[1:] + ["--no-process-proteins"], capsys)
    assert code == 0, (command, result)
    assert f"--solvent-type {canonical}" in command
    assert result["solvent_type"] == canonical
