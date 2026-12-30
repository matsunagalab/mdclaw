"""Regression cases at the boundaries between prep, solv and topology builders."""

import json
import shutil
from pathlib import Path

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.structure import crystal_waters as cw
from mdclaw.structure.metal_coordination import record_metal_coordination
from tests.test_crystal_waters import _job, _water
from tests.test_phosphorylation import _write_ser_pdb


def _atom(serial, resnum, x, y=0, *, res="HOH", alt=" ", occ=1, b=15):
    name, chain, element = ("O", "W", "O") if res == "HOH" else (res, "M", res[:2])
    return (f"HETATM{serial:5d} {name:<4}{alt}{res:>3} {chain}{resnum:4d}    "
            f"{x:8.3f}{y:8.3f}{0:8.3f}{occ:6.2f}{b:6.2f}          {element:>2}\n")


def _box(tmp_path):
    job, prep = _job(tmp_path, _atom(1, 1, 0, res="CA"), x=2.4, source="argument")
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    box = Path(job, "nodes", solv, "artifacts", "solvated.pdb")
    box.parent.mkdir(parents=True, exist_ok=True)
    wet = Path(job, "nodes", prep, "artifacts/merged.pdb").read_text().split("END")[0]
    box.write_text(wet + _water(2, 8) + "END\n")
    block = {"count": 1, "recorded_by_prep": 1, "residue_indices": [1]}
    metadata = {"water_model": "tip3p", "crystal_waters": block}
    complete_node(job, solv, artifacts={"solvated_pdb": "artifacts/solvated.pdb"}, metadata=metadata)
    (box.parent / "solvation_metadata.json").write_text(json.dumps({
        "output_file": str(box), **metadata, "statistics": {"bulk_waters": 1, "crystal_waters": 1}}))
    return job, solv, box


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("implicit", ["OBC2", "inferred", None])
def test_dry_openmm_refuses_solvated_input_before_build(tmp_path, direct, implicit):
    from mdclaw.openmm_system.build import build_openmm_system

    job, solv, box = _box(tmp_path)
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    args = (dict(pdb_file=str(box), output_dir=str(tmp_path / "topo")) if direct
            else dict(job_dir=job, node_id=topo))
    xml = ["amber14/tip3p.xml"] + (["implicit/obc2.xml"] if implicit else [])
    result = build_openmm_system(**args, nonbonded_method="NoCutoff", forcefield_xml=xml,
                                 implicit_solvent="OBC2" if implicit == "OBC2" else None,
                                 pablo_auto_download=False)
    assert result.get("code") == "crystal_waters_route_unsupported", result.get("errors")
    assert "--keep-waters none" in result["next_action"]
    if not direct:
        assert read_node(job, topo)["status"] == "pending"


def _free_energy(tool, box):
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.fep.build import build_hybrid_system

    if tool == "hybrid":
        return build_hybrid_system(pdb_file=str(box), water_model="tip3p", mutation="A:A1A")
    return build_decoupled_system(pdb_file=str(box), water_model="tip3p")


@pytest.mark.parametrize("tool", ["hybrid", "decoupled"])
def test_moved_solvation_bundle_still_blocks_free_energy(tmp_path, tool):
    _, _, box = _box(tmp_path)
    moved = shutil.copytree(box.parent, tmp_path / "moved") / box.name
    result = _free_energy(tool, moved)
    assert result.get("code") == "crystal_waters_tool_unsupported", result.get("errors")
    assert "--keep-waters none" in result["next_action"]
    assert cw.topology_water_count(moved, None, None) == 1


@pytest.mark.parametrize("renamed", [True, False])
def test_new_solvation_record_identifies_the_output_by_content(tmp_path, renamed):
    from mdclaw.solvation.water import _record_waters

    job, _, box = _box(tmp_path)
    prep = Path(job, "nodes", "prep_001", "artifacts", "merged.pdb")
    result = {"output_file": str(box)}
    _record_waters(result, prep, box, {("W", "1", "")})
    (box.parent / "solvation_metadata.json").write_text(json.dumps(result))
    if renamed:
        other = box.rename(box.with_name("renamed.pdb"))
        assert cw.topology_water_count(other, None, None) == 1
    else:
        box.write_text(box.read_text().replace("2.400", "4.500"))
        assert _free_energy("hybrid", box)["code"] == "crystal_water_record_invalid"


def test_amber_box_conflict_preserves_pending_topology(tmp_path):
    from mdclaw.amber.build_system import build_amber_system

    job, solv, box = _box(tmp_path)
    (box.parent / "box_dimensions.json").write_text(json.dumps({"box_a": 24, "box_b": 24, "box_c": 24}))
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    result = build_amber_system(job_dir=job, node_id=topo, implicit_solvent="OBC2")
    assert result.get("code") == "implicit_solvent_explicit_box_conflict"
    assert read_node(job, topo)["status"] == "pending"
    assert result["next_action"]


@pytest.mark.parametrize("tool", ["hybrid", "decoupled"])
@pytest.mark.parametrize("block", [["bad"], {}, {"count": None}, {"count": False}, {"count": -1},
                                   {"count": 1, "residue_indices": [0]}, {"count": 0}])
def test_invalid_solvation_record_is_never_a_dry_input(tmp_path, tool, block):
    _, _, box = _box(tmp_path)
    path = box.parent / "solvation_metadata.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "crystal_waters": block}))
    result = _free_energy(tool, box)
    assert result.get("code") == "crystal_water_record_invalid", result.get("errors")
    assert result["next_action"]


@pytest.fixture(params=["phosphorylation", "mutation"])
def variant(tmp_path, request, monkeypatch):
    from mdclaw import sidechain_packer
    from mdclaw.structure.mutation import create_mutated_structure
    from mdclaw.structure.phosphorylation import phosphorylate_residues
    from tests.test_sidechain_packer import FakeHPacker, _protein_pdb

    dry = tmp_path / "dry.pdb"
    if request.param == "phosphorylation":
        _write_ser_pdb(dry)
        tool, options = phosphorylate_residues, {"sites_str": "A:65:SEP"}
    else:
        dry.write_text(_protein_pdb())
        monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: (FakeHPacker, "test-version"))
        tool, options = create_mutated_structure, {"mutations": ["A:L99A"]}
    job, prep = _job(tmp_path / "other", dry.read_text())
    return tool, options, dry, Path(job, "nodes", prep, "artifacts/merged.pdb")


def test_variant_reusing_output_directory_never_inherits_stale_record(tmp_path, variant):
    tool, options, dry, wet = variant
    outputs = []
    for source, count in [(wet, 1), (dry, 0)]:
        result = tool(pdb_file=str(source), output_dir=str(tmp_path / "out"), **options)
        assert result["success"], result
        out = Path(result["output_path"])
        outputs.append(out)
        assert len(cw.water_residue_indices(out)) == count
        record = cw.prepared_water_record(out, None, None, require_record=True)
        assert "refusal" not in record, record
        assert len(record.get("kept", [])) == count
    assert outputs[0] != outputs[1]
    assert cw.topology_water_count(outputs[0], None, None) == 1


def test_variant_rejects_pdb_outside_its_parent_prep(tmp_path, variant):
    tool, options, dry, wet = variant
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    complete_node(job, prep, artifacts={"merged_pdb": str(dry)})
    child = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = tool(job_dir=job, node_id=child, pdb_file=str(wet), **options)
    assert result.get("code") == "input_resolution_blocked", result.get("errors")
    assert "--pdb-file" in result["next_action"]
    assert read_node(job, child)["status"] == "pending"
    retry = tool(job_dir=job, node_id=child, **options)
    assert retry["success"], retry


def _site(tmp_path, atoms):
    import gemmi

    pdb = tmp_path / "site.pdb"
    pdb.write_text(_atom(1, 101, 0, res="ZN") + atoms + "END\n")
    structure = gemmi.read_pdb(str(pdb))
    structure.setup_entities()
    cif = pdb.with_suffix(".cif")
    structure.make_mmcif_document().write_file(str(cif))
    return pdb, cif


@pytest.mark.parametrize("mode", ["metal-site", "all"])
@pytest.mark.parametrize("occ,b", [(.1, 55), (.4, 30)])
def test_altloc_fallback_competes_on_its_own_occupancy_and_b_factor(tmp_path, mode, occ, b):
    # A loses to water 3. B competes with water 2, independently of A's quality.
    pdb, cif = _site(tmp_path, _atom(2, 1, 2.4, alt="A", occ=.45, b=40)
                     + _atom(3, 1, 1.5, 1.85, alt="B", occ=occ, b=b)
                     + _atom(4, 2, .6, 2.30, occ=.40) + _atom(5, 3, 2.4, -.5, occ=.50))
    for path in (pdb, cif):
        result = cw.select_crystal_waters(path, [pdb], mode=mode)
        assert sorted(w["resnum"] for w in result["kept"]) == [2, 3]
        assert [(w["resnum"], w["reason"]) for w in result["dropped"]] == [
            (1, "alternative_position_of_a_kept_water")]


def test_mmcif_submillangstrom_translation_at_inclusive_cutoff(tmp_path):
    import gemmi

    pdb, cif = _site(tmp_path, _atom(2, 1, 3.2) + _atom(3, 2, -3.201))
    doc = gemmi.cif.read(str(cif))
    xs = doc.sole_block().find_values("_atom_site.Cartn_x")
    for i, x in enumerate(xs):
        xs[i] = str(float(x) + .0004)
    doc.write_file(str(cif))
    for path in (pdb, cif):
        result = cw.select_crystal_waters(path, [pdb], mode="metal-site")
        assert [(w["resnum"], w["xyz"]) for w in result["kept"]] == [(1, (3.2, 0, 0))]
        assert result["not_selected"] == 1


@pytest.mark.parametrize("mode", [None, "none"])
def test_custom_plan_with_numeric_step_count_is_not_a_route(tmp_path, mode):
    from mdclaw.study.workflow import bootstrap_md_workflow

    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Inspect a custom plan", plan={"workflow_steps": 8})
    assert boot["success"]
    choice = cw.resolve_keep_waters(mode, solvent_type="explicit", job_dir=boot["job_dir"])
    assert choice["mode"] == (mode or "metal-site")


@pytest.mark.parametrize("bridge", [True, False])
def test_new_metal_contact_counts_only_the_original_crystal_water(tmp_path, bridge):
    metals = _atom(1, 1, 0, res="MG") + _atom(2, 2, 0, 4.8, res="MG")
    job, prep = _job(tmp_path, metals, x=2.4)
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    cur = tmp_path / "current.pdb"
    water = _water(1, 0, 2.4) if bridge else _water(1, 2.4, 4.8)
    cur.write_text(metals + water + _water(2, -2.4, 4.8) + "END\n")
    result = {"success": True}
    record_metal_coordination(result, str(cur), job_dir=job, node_id=topo)
    first, second = result["metal_coordination"]["sites"]
    assert first["waters_lost"] == int(not bridge)
    assert second["waters"]["current"] == 2
    assert second["crystal_waters_in_shell"] == 1
    assert second["crystal_water_residue_indices_gained"] == [2]
    assert second["waters_gained"] == 1 and second["changed"]
    assert result["success"] and result["warning_records"][-1]["metal"] == second["metal"]


@pytest.mark.parametrize("model", ["tip3p", "tip4pew", "spce"])
@pytest.mark.parametrize("ion,charge", [("FE", 3), ("FE2", 2)])
@pytest.mark.parametrize("wet", [False, True])
def test_openmm_fallback_pins_ion_charge_across_modeller_steps(tmp_path, model, ion, charge, wet):
    from mdclaw.solvation.water import _solvate_with_openmm
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    pdb = _hydrogenated_dipeptide(tmp_path)
    pdb.write_text(pdb.read_text().split("END")[0] + _atom(50, 3, 12.5, res=ion)
                   + (_water(1, 15) if wet else "") + "END\n")
    result = _solvate_with_openmm(
        pdb, dict(success=False, errors=[], warnings=[]), str(tmp_path), "box",
        8, True, True, "Na+", "Cl-", 0, model, kept_waters={("W", "1", "")} if wet else set())
    assert result["success"], result["errors"]
    assert result["ion_counts"]["anion_count"] == charge
    assert result["ion_counts"]["cation_count"] == 0
    assert cw.topology_water_count(Path(result["output_file"]), None, None) == int(wet)


@pytest.mark.parametrize("filename", ["solvation_metadata.json", "membrane_metadata.json"])
@pytest.mark.parametrize("builder", ["amber", "openmm"])
def test_direct_topology_rejects_failed_solvation(tmp_path, filename, builder):
    from mdclaw.amber.build_system import build_amber_system
    from mdclaw.openmm_system.build import build_openmm_system

    pdb = tmp_path / "box.pdb"
    pdb.write_text("CRYST1   32.000   32.000   32.000  90.00  90.00  90.00 P 1           1\n"
                   + _water(1, 12) + "END\n")
    # The failed identity check leaves a readable PDB without a content digest.
    (tmp_path / filename).write_text(json.dumps({
        "output_file": str(pdb), "success": False, "code": "solute_identity_not_preserved",
        "water_model": "tip3p", "box_dimensions": dict(box_a=32, box_b=32, box_c=32)}))
    args = dict(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), pablo_auto_download=False)
    if builder == "amber":
        result = build_amber_system(**args, minimize_max_iterations=1)
    else:
        result = build_openmm_system(**args, forcefield_xml=["amber14/tip3p.xml"], minimize=False)
    assert result.get("code") == "crystal_water_record_invalid"
    assert not result["success"] and "solute_identity_not_preserved" in result["message"]
    assert not list(tmp_path.rglob("*system.xml"))


def test_solvation_status_is_checked_only_for_matching_records(tmp_path):
    pdb = tmp_path / "box.pdb"
    pdb.write_text(_water(1, 10) + "END\n")
    failed = tmp_path / "solvation_metadata.json"
    failed.write_text(json.dumps({"output_file": "other.pdb", "success": False}))
    (tmp_path / "membrane_metadata.json").write_text(json.dumps({"output_file": pdb.name}))
    assert cw.topology_water_record(pdb, None, None)["solvated"]
