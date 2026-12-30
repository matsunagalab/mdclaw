"""Crystal water identity across coordinate formats, moves and DAG branches."""

import json
import shlex
import shutil
from pathlib import Path

import gemmi
import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.structure import crystal_waters as cw
from mdclaw.structure.metal_coordination import compare_metal_sites
from mdclaw.structure.phosphorylation import phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_crystal_water_contracts import _atom, _free_energy, _site
from tests.test_crystal_waters import _job
from tests.test_phosphorylation import _write_ser_pdb


def _prep(src, out):
    result = prepare_complex(structure_file=str(src), output_dir=str(out), include_types=["ion"],
                             process_proteins=False, process_ligands=False)
    assert result["success"], result["errors"]
    return result


@pytest.mark.parametrize("ion", ["TM", "ER", "BE", "HF", "SN", "RA"])
def test_one_unambiguous_ion_spelling_for_selection_and_audit(tmp_path, ion):
    source = tmp_path / "metal.pdb"
    source.write_text(_atom(1, 101, 0, res=ion) + _atom(2, 1, 2.4) + "END\n")
    result = _prep(source, tmp_path / "out")
    assert result["crystal_waters"]["kept_count"] == 1
    sites = compare_metal_sites(result["merged_pdb"], result["merged_pdb"])["sites"]
    assert len(sites) == 1 and sites[0]["crystal_waters_in_shell"] == 1


@pytest.mark.parametrize("obstacle", ["clash", "duplicate", "excluded"])
def test_all_competes_across_metal_shell_after_rejection(tmp_path, obstacle):
    competing = {"clash": _atom(5, 3, 5.8, res="NA"), "duplicate": _atom(5, 3, 5.6, occ=.8),
                 "excluded": _atom(5, 3, 7, res="NA")}
    paths = _site(tmp_path, _atom(2, 1, 4.7, alt="A", occ=.6) + _atom(3, 1, 2.9, alt="B", occ=.4)
                  + _atom(4, 2, 2.3, occ=.1) + competing[obstacle])
    solute = tmp_path / "solute.pdb"
    solute.write_text(_atom(1, 101, 0, res="ZN") + (competing[obstacle] if obstacle == "clash" else ""))
    for path in paths:
        result = cw.select_crystal_waters(path, [solute], mode="all")
        assert [(w["resnum"], w["altloc"]) for w in result["kept"] if "metal" in w] == [(1, "B")]


def test_pdb_and_mmcif_round_identically_at_half_milliangstrom(tmp_path):
    pdb, cif = _site(tmp_path, _atom(2, 1, -3.2) + _atom(3, 2, 3.201))
    doc = gemmi.cif.read(str(cif))
    xs = doc.sole_block().find_values("_atom_site.Cartn_x")
    for i, x in enumerate(("33.2005", "30.0005", "36.4015")):
        xs[i] = x
    doc.write_file(str(cif))
    gemmi.make_structure_from_block(doc.sole_block()).write_pdb(str(pdb))
    kept = [_prep(p, tmp_path / p.suffix[1:])["crystal_waters"]["kept"] for p in (pdb, cif)]
    assert [w["resnum"] for w in kept[0]] == [1]
    assert kept[0] == kept[1]


@pytest.mark.parametrize("missing", ["?", "."])
@pytest.mark.parametrize("count", [1, 2])
def test_unnumbered_mmcif_waters_have_distinct_usable_identities(tmp_path, missing, count):
    _, cif = _site(tmp_path, _atom(2, 1, 2.5) + (_atom(3, 2, -2.5) if count == 2 else ""))
    doc = gemmi.cif.read(str(cif))
    ids = doc.sole_block().find_values("_atom_site.auth_seq_id")
    for i in range(1, count + 1):
        ids[i] = missing
    doc.write_file(str(cif))
    result = _prep(cif, tmp_path / "out")
    assert result["crystal_waters"]["kept_count"] == count
    record = cw.prepared_water_record(result["merged_pdb"], None, None, require_record=True)
    assert "refusal" not in record, record
    assert len({cw.describe_water(w) for w in record["kept"]}) == count
    assert len(cw.recorded_water_keys(record)) == count


def _fep_study(tmp_path):
    source = tmp_path / "source.pdb"
    source.write_text(_atom(1, 101, 0, res="ZN") + _atom(2, 201, 2.4) + "END\n")
    study = tmp_path / "study"
    boot = bootstrap_md_workflow(str(study), "Test a portable FEP plan", sampling_stage="fep")
    job = Path(boot["job_dir"])
    complete_node(str(job), boot["source_node_id"], artifacts={"structure_file": str(source)})
    return study, job


@pytest.mark.parametrize("mode", [None, "all"])
@pytest.mark.parametrize("change", ["move", "missing_pointer"])
def test_fep_plan_resolved_from_canonical_job_location(tmp_path, change, mode):
    study, job = _fep_study(tmp_path)
    if change == "move":
        job = study.rename(tmp_path / "moved") / job.relative_to(study)
    else:
        path = job / "progress.json"
        progress = json.loads(path.read_text())
        del progress["params"]["study_dir"]
        path.write_text(json.dumps(progress))
    node = create_node(str(job), "prep")["node_id"]
    r = prepare_complex(job_dir=str(job), node_id=node, keep_waters=mode, include_types=["ion"],
                        process_proteins=False, process_ligands=False)
    if mode:
        assert r.get("code") == "crystal_waters_route_unsupported" and read_node(str(job), node)["status"] == "pending"
    else:
        assert r["success"] and r["keep_waters"] == "none" and r["crystal_waters"]["kept_count"] == 0


@pytest.mark.parametrize("invalid", [[1], {"plan": [1]}])
def test_malformed_study_plan_refuses_before_defaulting_to_wet_prep(tmp_path, invalid):
    study, job = _fep_study(tmp_path)
    (study / "study_plan.json").write_text(json.dumps(invalid))
    node = create_node(str(job), "prep")["node_id"]
    r = prepare_complex(job_dir=str(job), node_id=node, include_types=["ion"], process_proteins=False)
    assert r.get("code") == "study_plan_invalid" and r["next_action"]
    assert read_node(str(job), node)["status"] == "pending"


def test_fixed_water_condition_recommends_a_new_branch(tmp_path):
    _, job = _fep_study(tmp_path)
    node = create_node(str(job), "prep", conditions={"keep_waters": "all"})["node_id"]
    result = prepare_complex(job_dir=str(job), node_id=node, keep_waters="all")
    assert result["code"] == "crystal_waters_route_unsupported"
    assert "create_node" in result["next_action"] and "--keep-waters none" in result["next_action"]
    assert "same node" not in " ".join(result.get("hints", []))
    assert read_node(str(job), node)["status"] == "pending"


@pytest.mark.parametrize("surface", ["next", "trace_failure"])
def test_fixed_water_condition_recovery_survives_reentry(tmp_path, surface):
    from mdclaw._envelope import dag_context
    from mdclaw.node.failure import trace_failure

    path = tmp_path / "with spaces"
    path.mkdir()
    _, job = _fep_study(path)
    node = create_node(str(job), "prep", conditions={"keep_waters": "all"})["node_id"]
    result = prepare_complex(job_dir=str(job), node_id=node, keep_waters="all")
    assert result["code"] == "crystal_waters_route_unsupported"
    if surface == "next":
        step = dag_context(str(job), node, {})["next"]
        assert step["action"] == "branch", step
        command = step["create_command"]
    else:
        trace = trace_failure(str(job), node)
        assert not trace["can_retry_same_node"]
        assert [o["action"] for o in trace["recovery_options"]] == ["create_node"]
        command, = trace["next_commands"]
    assert shlex.split(command) == ["mdclaw", "create_node", "--job-dir", str(job),
                                   "--node-type", "prep", "--parent-node-ids", "source_001"]
    assert read_node(str(job), node)["status"] == "pending"


@pytest.mark.parametrize("tool", ["hybrid", "decoupled"])
def test_copied_dag_variant_keeps_its_own_record_without_node_json(tmp_path, tool):
    ser = tmp_path / "ser.pdb"
    _write_ser_pdb(ser)
    job, prep = _job(tmp_path, ser.read_text(), source="argument")
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    r = phosphorylate_residues(job_dir=job, node_id=node, sites_str="A:65:SEP")
    assert r["success"], r["errors"]
    pdb = Path(r["output_path"])
    moved = shutil.copytree(pdb.parent, tmp_path / "copied") / pdb.name
    assert _free_energy(tool, moved)["code"] == "crystal_waters_tool_unsupported"
    assert cw.topology_water_count(moved, None, None) == 1


def test_reusing_legacy_prep_directory_does_not_attach_the_old_record(tmp_path):
    src = tmp_path / "site.pdb"
    out = tmp_path / "out"
    src.write_text(_atom(1, 101, 0, res="CA") + _atom(2, 201, 2.4) + "END\n")
    first = _prep(src, out)
    Path(first["crystal_waters_file"]).rename(out / cw.CRYSTAL_WATERS_FILE)
    src.write_text(_atom(1, 101, 0, res="CA") + "END\n")
    dry = _prep(src, out)
    assert cw.topology_water_count(dry["merged_pdb"], None, None) == 0
    assert cw.topology_water_count(first["merged_pdb"], None, None) == 1


def test_dag_phosphorylation_requires_a_prep_even_with_explicit_path(tmp_path):
    ser = tmp_path / "ser.pdb"
    _write_ser_pdb(ser)
    job = str(tmp_path / "job")
    src = create_node(job, "source")["node_id"]
    complete_node(job, src, artifacts={"structure_file": str(ser)})
    node = create_node(job, "prep")["node_id"]
    r = phosphorylate_residues(job_dir=job, node_id=node, pdb_file=str(ser), sites_str="A:65:SEP")
    assert r.get("code") == "input_resolution_blocked" and r["next_action"]
    assert read_node(job, node)["status"] == "pending"


def test_ligand_extraction_rejects_conflicting_input_path(tmp_path):
    from mdclaw.fep.abfe import extract_ligand
    from tests.test_abfe import _COMPLEX_PDB, _RECORDS

    sdf = tmp_path / "gol.sdf"
    sdf.write_text("gol")
    other = tmp_path / "other.pdb"
    other.write_text(_COMPLEX_PDB)
    job, parent = _job(tmp_path, _COMPLEX_PDB, extra={"ligand_chemistry": [{**_RECORDS[1], "sdf_file": str(sdf)}]})
    node = create_node(job, "prep", parent_node_ids=[parent])["node_id"]
    r = extract_ligand(job_dir=job, node_id=node, pdb_file=str(other), ligand="GOL")
    assert r.get("code") == "input_resolution_blocked" and r["next_action"]
    assert read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("block", ["solute", "water"])
def test_chain_of_overlaps_reconsiders_the_outer_waters(tmp_path, block):
    # 1B overlaps 2, 2 overlaps 3. Only 1B and 3 can both be retained.
    # 1A would be preferred, but loses to a sodium or another water.
    extra = _atom(6, 4, 5.8, res="NA") if block == "solute" else _atom(6, 4, 5.7, occ=.9)
    paths = _site(tmp_path, _atom(2, 1, 4.7, alt="A", occ=.6) + _atom(3, 1, 2.9, alt="B", occ=.4)
                  + _atom(4, 2, 2, 1.6, occ=.3) + _atom(5, 3, .4, 2.6, occ=.2) + extra)
    for path in paths:
        r = cw.select_crystal_waters(path, [paths[0]], mode="all")
        assert [(w["resnum"], w["altloc"]) for w in r["kept"] if "metal" in w] == [(1, "B"), (3, "")]
        assert [w["resnum"] for w in r["dropped"]] == [2]
