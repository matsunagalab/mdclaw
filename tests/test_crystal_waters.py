"""Crystal water selection, identity, route guards and first-shell changes."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.structure import crystal_waters as cw
from mdclaw.structure.metal_coordination import compare_metal_sites, record_metal_coordination
from mdclaw.structure.pdb_utils import restore_solute_identity_by_prefix
from tests.test_phosphorylation import _atom_line, _write_ser_pdb


def _water(i, x, y=0):
    return "".join(_atom_line(100 + 3*i + j, name, "WAT", "W", i, x+dx, y+dy, 0, name[0])
                   for j, (name, dx, dy) in enumerate([("O", 0, 0), ("H1", .586, .757), ("H2", .586, -.757)])
                   ).replace("ATOM  ", "HETATM")


def _job(tmp_path, solute, *, x=20, source="default", extra=None):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    base = Path(job) / "nodes" / prep / "artifacts"
    base.mkdir(exist_ok=True, parents=True)
    (base / "merged.pdb").write_text(solute.split("END")[0] + _water(1, x) + "END\n")
    water = dict(merged_chain="W", merged_resnum=1, resname="HOH", author_chain="B", resnum=100,
                 icode="", oxygen_xyz_angstrom=[x, 0, 0])
    record = dict(kept=[water], kept_count=1, dropped=[], dropped_count=0, mode_source=source)
    (base / cw.CRYSTAL_WATERS_FILE).write_text(json.dumps(record))
    complete_node(job, prep, artifacts={"merged_pdb": "artifacts/merged.pdb",
                                         "crystal_waters": "artifacts/crystal_waters.json", **(extra or {})},
                  metadata={"crystal_waters": record})
    return job, prep


@pytest.mark.parametrize("ion", ["MG", "ZN", "CA", "ND", "NA"])
def test_selection_uses_retained_multivalent_ions_and_hydrogenates(tmp_path, ion):
    deposit, solute = tmp_path / "wet.pdb", tmp_path / "selected.pdb"
    solute.write_text(_atom_line(1, ion, ion, "X", 1, 0, 0, 0, ion))
    deposit.write_text(solute.read_text() + _water(2, 3.2) + _water(3, -3.201))
    selected = cw.select_crystal_waters(deposit, [solute], mode="metal-site")
    assert [w["resnum"] for w in selected["kept"]] == ([] if ion == "NA" else [2])
    if ion != "NA":
        water = selected["kept"][0]
        h = np.asarray(water["hydrogens"]) - water["xyz"]
        assert np.allclose(np.linalg.norm(h, axis=1), .957, atol=.001)
        assert (h[:, 0] > 0).all()
    assert len(cw.select_crystal_waters(deposit, [solute], mode="all")["kept"]) == 2
    assert not cw.select_crystal_waters(deposit, [solute], mode="none")["kept"]


def test_only_the_recorded_translated_water_can_be_restored(tmp_path):
    pdb = tmp_path / "prepared.pdb"
    pdb.write_text(_atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C") + _water(1, 4))
    keys = {("W", "1", "")}
    assert restore_solute_identity_by_prefix(pdb.read_text(), pdb) is None
    assert restore_solute_identity_by_prefix(pdb.read_text(), pdb, kept_waters=keys)
    moved = pdb.read_text().replace("4.000", "7.000")
    assert restore_solute_identity_by_prefix(moved, pdb, kept_waters=keys) is None


def test_carboxylate_swap_and_bulk_replacement(tmp_path):
    def donors(a, b, c):
        return (_atom_line(1, "CA", "CA", "M", 1, 0, 0, 0, "CA")
                + _atom_line(2, "OD1", "ASP", "A", 2, a, 0, 0, "O")
                + _atom_line(3, "OD2", "ASP", "A", 2, b, 0, 0, "O")
                + _atom_line(4, "O", "GLY", "A", 3, 0, c, 0, "O"))
    job, prep = _job(tmp_path, donors(2.4, 4, 3.3), x=-2.5)
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    ref = Path(job) / "nodes" / prep / "artifacts/merged.pdb"
    cur = tmp_path / "current.pdb"
    cur.write_text(donors(4, 2.4, 3.3) + _water(1, -2.5))
    assert not compare_metal_sites(ref, cur)["sites"][0]["changed"]
    cur.write_text(donors(4, 3.21, 3.19) + _water(1, -6) + _water(2, -2.5))
    result = {"success": True}
    record_metal_coordination(result, str(cur), job_dir=job, node_id=topo)
    site = result["metal_coordination"]["sites"][0]
    assert site["donor_residues_gained"] == ["GLY A:3"]
    assert site["donor_residues_lost"] == ["ASP A:2"]
    assert site["waters_lost"] == 1 and site["waters"]["current"] == 1
    assert result["success"] and result["warning_records"][0]["code"] == "metal_site_coordination_changed"
    assert compare_metal_sites(ref, cur, waters_expected=False)["sites"][0]["waters_lost"] == 0


@pytest.mark.parametrize("regime,sampling", [("implicit", "prod"), ("vacuum", "prod"),
                                             ("membrane", "prod"), ("explicit", "fep")])
def test_planned_dry_routes_default_to_none_and_refuse_explicit_water(tmp_path, regime, sampling):
    from mdclaw.study.workflow import bootstrap_md_workflow
    from mdclaw.structure.prepare_complex import prepare_complex

    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Test dry preparation",
                                 solvent_regime=regime, sampling_stage=sampling)
    job = boot["job_dir"]
    assert cw.resolve_keep_waters(None, solvent_type="explicit", job_dir=job)["mode"] == "none"
    _write_ser_pdb(tmp_path / "x.pdb")
    complete_node(job, "source_001", artifacts={"structure_file": str(tmp_path / "x.pdb")})
    node = create_node(job, "prep")["node_id"]
    for mode, code in (("all", "crystal_waters_route_unsupported"), ("bad", "invalid_parameter_value")):
        result = prepare_complex(job_dir=job, node_id=node, keep_waters=mode)
        assert result["code"] == code and "--keep-waters" in result["next_action"]
        assert read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("solvated", [False, True])
def test_free_energy_refusal_precedes_execution(tmp_path, solvated):
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.fep.build import build_hybrid_system

    job, parent = _job(tmp_path, _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C"))
    if solvated:
        solv = create_node(job, "solv", parent_node_ids=[parent])["node_id"]
        complete_node(job, solv, artifacts={"solvated_pdb": "../prep_001/artifacts/merged.pdb"},
                      metadata={"water_model": "opc", "crystal_waters": {"count": 1}})
        parent = solv
    node = create_node(job, "topo", parent_node_ids=[parent])["node_id"]
    for tool, kwargs in [(build_hybrid_system, {"mutation": "A:A1G"}), (build_decoupled_system, {})]:
        result = tool(job_dir=job, node_id=node, **kwargs)
        assert result["code"] == "crystal_waters_tool_unsupported", result
        assert "--keep-waters none" in result["next_action"]
        assert read_node(job, node)["status"] == "pending"


def test_dry_topology_and_membrane_refuse_explicit_retention(tmp_path):
    from mdclaw.amber.build_system import build_amber_system
    from mdclaw.openmm_system.build import build_openmm_system
    from mdclaw.solvation.membrane import embed_in_membrane

    job, prep = _job(tmp_path, _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C"), source="argument")
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    for tool, args in [(build_openmm_system, dict(nonbonded_method="NoCutoff")), (build_amber_system, {})]:
        result = tool(job_dir=job, node_id=topo, **args)
        assert result["code"] == "crystal_waters_route_unsupported"
        assert read_node(job, topo)["status"] == "pending"
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    result = embed_in_membrane(job_dir=job, node_id=solv, water_model="opc")
    assert "--drop-crystal-waters" in result["next_action"]
    assert read_node(job, solv)["status"] == "pending"


def test_child_prep_preserves_water_and_drops_only_clashes(tmp_path):
    from mdclaw.structure.phosphorylation import phosphorylate_residues

    src = tmp_path / "ser.pdb"
    _write_ser_pdb(src)
    job, prep = _job(tmp_path, src.read_text())
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = phosphorylate_residues(job_dir=job, node_id=node, sites_str="A:65:SEP")
    assert result["success"], result
    assert read_node(job, node)["metadata"]["crystal_waters"]["kept_count"] == 1
    output = Path(result["output_path"])
    assert cw.water_residue_indices(output) == [1]
    child = tmp_path / "edited.pdb"
    child.write_text(_atom_line(1, "CB", "ALA", "A", 1, 20, 1, 0, "C") + _water(1, 20))
    edited = {}
    cw.derive_water_record(edited, cw.prepared_water_record(output, None, None), child, tmp_path, node_id=None)
    assert not cw.water_residue_indices(child)
    assert edited["warnings"] and edited["crystal_waters"]["dropped"][0]["reason"] == "clashes_with_prepared_solute"


@pytest.mark.parametrize("builder", ["amber", "openmm"])
@pytest.mark.parametrize("implicit", [None, "OBC2"])
def test_nonperiodic_build_removes_default_water_from_copy(tmp_path, builder, implicit):
    from mdclaw.amber.build_system import build_amber_system
    from mdclaw.openmm_system.build import build_openmm_system
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    job, prep = _job(tmp_path, _hydrogenated_dipeptide(tmp_path).read_text())
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    if builder == "amber":
        result = build_amber_system(job_dir=job, node_id=topo, implicit_solvent=implicit)
    else:
        xml = ["amber/protein.ff14SB.xml"] + (["implicit/obc2.xml"] if implicit else [])
        result = build_openmm_system(job_dir=job, node_id=topo, nonbonded_method="NoCutoff",
                                     forcefield_xml=xml)
    assert result["success"], result.get("errors")
    assert read_node(job, topo)["metadata"]["crystal_waters"] == {"count": 0, "dropped": 1}
    assert not cw.water_residue_indices(result["topology_pdb"])
    assert cw.water_residue_indices(Path(job) / "nodes" / prep / "artifacts/merged.pdb")


def test_mutant_carries_the_water_artifact(tmp_path, monkeypatch):
    from mdclaw import sidechain_packer
    from mdclaw.structure.mutation import create_mutated_structure
    from tests.test_sidechain_packer import FakeHPacker, _protein_pdb

    monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: (FakeHPacker, "test-version"))
    job, prep = _job(tmp_path, _protein_pdb())
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = create_mutated_structure(job_dir=job, node_id=node, mutations=["A:L99A"])
    assert result["success"], result
    assert result["crystal_waters"]["kept_count"] == 1
    assert read_node(job, node)["artifacts"]["crystal_waters"] == "artifacts/crystal_waters.json"
    assert len(cw.water_residue_indices(result["output_path"])) == 1


@pytest.mark.parametrize("fragment", ["ligand", "tripeptide"])
def test_extraction_reports_dropped_parent_waters(tmp_path, monkeypatch, fragment):
    from mdclaw.fep import tripeptide
    from mdclaw.fep.abfe import extract_ligand
    from tests.test_abfe import _COMPLEX_PDB, _RECORDS
    from tests.test_fep import _write_pentapeptide

    if fragment == "ligand":
        sdf = tmp_path / "gol.sdf"
        sdf.write_text("gol")
        job, prep = _job(tmp_path, _COMPLEX_PDB, extra={
            "ligand_chemistry": [{**_RECORDS[1], "sdf_file": str(sdf)}]})
        tool, args = extract_ligand, {"ligand": "GOL"}
    else:
        job, prep = _job(tmp_path, _write_pentapeptide(tmp_path / "pent.pdb").read_text())
        monkeypatch.setattr(tripeptide, "_clean_fragment", lambda path, **kw: {"output_file": str(path)})
        tool, args = tripeptide.extract_tripeptide, {"mutation": "A:L12A"}
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = tool(job_dir=job, node_id=node, **args)
    assert result["success"], result
    assert result["warnings"] and not cw.water_residue_indices(result["merged_pdb"])
    assert read_node(job, node)["metadata"]["crystal_waters"]["dropped_in_step"] == 1
    solv = create_node(job, "solv", parent_node_ids=[node])["node_id"]
    assert not cw.recorded_water_keys(cw.prepared_water_record(result["merged_pdb"], job, solv))


def test_modxna_carries_water_through_the_rename(tmp_path):
    from mdclaw.structure.modxna import prepare_modified_nucleic
    from tests.test_modxna_support import _fake_modxna_dir, _MODIFIED_NUCLEIC_PDB

    mapping = tmp_path / "mapping.json"
    mapping.write_text("[]")
    job, prep = _job(tmp_path, _MODIFIED_NUCLEIC_PDB, x=80, extra={"residue_mapping": str(mapping)})
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = prepare_modified_nucleic(
        modifications=[{"chain": "A", "resnum": 2, "source_resname": "5CM", "coordinate_frame": "merged"}],
        modxna_dir=str(_fake_modxna_dir(tmp_path)), job_dir=job, node_id=node)
    assert result["success"], result
    assert result["crystal_waters"]["kept_count"] == 1
    assert len(cw.water_residue_indices(result["merged_pdb"])) == 1


def test_all_ignores_unselected_altloc_but_respects_excluded_chain(tmp_path):
    solute, deposit = tmp_path / "selected.pdb", tmp_path / "structure.pdb"
    selected = _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C")
    unused = _atom_line(2, "CB", "ALA", "A", 1, 2, 0, 0, "C").replace(" ALA", "BALA")
    other = _atom_line(3, "CA", "ALA", "B", 1, 20, 0, 0, "C")
    solute.write_text(selected)
    deposit.write_text(selected + unused + other + _water(1, 5) + _water(2, 16))
    result = cw.select_crystal_waters(deposit, [solute], mode="all")
    assert [w["resnum"] for w in result["kept"]] == [1]
    assert result["dropped"][0]["reason"] == "belongs_to_unselected_component"


def test_seam_cleanup_preserves_recorded_water_when_bulk_reuses_its_id(tmp_path):
    from mdclaw.solvation._base import _drop_periodic_seam_overlaps

    path = tmp_path / "box.pdb"
    path.write_text(_water(1, 0) + _water(2, 5) + _water(1, 9.8))
    report = _drop_periodic_seam_overlaps(
        path, dict(box_a=10, box_b=10, box_c=10), protected=frozenset({0}))
    assert report["dropped_waters"] == 1
    assert path.read_text() == _water(1, 0) + _water(2, 5)


@pytest.mark.parametrize("model", ["tip3p", "tip4pew"])
def test_fallback_keeps_crystal_water_as_three_prepared_atoms(tmp_path, model):
    from mdclaw.solvation.water import _solvate_with_openmm
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    pdb = _hydrogenated_dipeptide(tmp_path)
    pdb.write_text(pdb.read_text().split("END")[0] + _water(1, 10) + "END\n")
    result = _solvate_with_openmm(
        pdb, dict(success=False, errors=[], warnings=[]), str(tmp_path), "out",
        8, True, False, "Na+", "Cl-", 0, model, kept_waters={("W", "1", "")})
    assert result["success"], result
    assert result["crystal_waters"]["residue_indices"] == [2]
    assert result["statistics"]["bulk_waters"] > 0
    assert cw.topology_water_count(Path(result["output_file"]), None, None) == 1


@pytest.mark.parametrize("shift", [0, 30])
def test_inclusive_cutoff_also_applies_to_hydrogen_orientation(tmp_path, shift):
    p = tmp_path / "wet.pdb"
    p.write_text(_atom_line(1, "ZN", "ZN", "M", 1, shift, 0, 0, "ZN")
                 + _atom_line(2, "O", "ALA", "A", 1, shift + 5.7, 0, 0, "O")
                 + _water(1, shift + 3.2))
    water = cw.select_crystal_waters(p, [p], mode="metal-site")["kept"][0]
    assert all(h[0] > water["xyz"][0] for h in water["hydrogens"])


def test_all_excludes_waters_of_an_omitted_ion(tmp_path):
    solute, deposit = tmp_path / "selected.pdb", tmp_path / "deposit.pdb"
    solute.write_text(_atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C"))
    zinc = _atom_line(2, "ZN", "ZN", "B", 55, 35, 0, 0, "ZN").replace("ATOM  ", "HETATM")
    deposit.write_text(solute.read_text() + zinc + _water(1, 37.2))
    result = cw.select_crystal_waters(deposit, [solute], mode="all")
    assert result["dropped"][0]["reason"] == "belongs_to_unselected_component"


def test_ter_separates_reused_water_ids(tmp_path):
    path = tmp_path / "water.pdb"
    path.write_text(_water(1, 2) + "TER\n" + _water(1, 4))
    assert cw.water_residue_indices(path) == [0, 1]


@pytest.mark.parametrize("fault", ["missing", "malformed", "wrong_id"])
def test_water_record_errors_do_not_start_nodes(tmp_path, fault):
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.solvation.membrane import embed_in_membrane
    from mdclaw.solvation.water import solvate_structure

    job, prep = _job(tmp_path, _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C"))
    path = Path(job, "nodes", prep, "artifacts", cw.CRYSTAL_WATERS_FILE)
    if fault == "wrong_id":
        path.write_text(path.read_text().replace('"W"', '"X"'))
    elif fault == "missing":
        path.rename(path.with_suffix(".bak"))
    else:
        path.write_text("{")
    for tool, kind in [(solvate_structure, "solv"), (embed_in_membrane, "solv"), (build_decoupled_system, "topo")]:
        node = create_node(job, kind, parent_node_ids=[prep])["node_id"]
        result = tool(job_dir=job, node_id=node, water_model="opc")
        assert result["code"] == "crystal_water_record_invalid" and result["next_action"]
        assert read_node(job, node)["status"] == "pending"


def test_nonperiodic_custom_xml_preserves_unrelated_waters(tmp_path):
    from mdclaw.openmm_system.build import build_openmm_system
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    pdb = _hydrogenated_dipeptide(tmp_path)
    pdb.write_text(pdb.read_text().split("END")[0] + _water(1, 15) + "END\n")
    result = build_openmm_system(pdb_file=str(pdb), output_dir=str(tmp_path / "topo"),
                                 nonbonded_method="NoCutoff", forcefield_xml=["amber/protein.ff14SB.xml", "tip3p.xml"])
    assert result["success"], result["errors"]
    assert len(cw.water_residue_indices(result["topology_pdb"])) == 1


def test_receipt_includes_water_and_drop_counts():
    from mdclaw._receipt import build_receipt

    for stage, tool, record in (("prep", "prepare_complex", {"kept_count": 2, "dropped_count": 1}),
                                ("solv", "solvate_structure", {"count": 2, "residue_indices": [7, 8]}),
                                ("solv", "embed_in_membrane", {"count": 0, "dropped": 2})):
        receipt = build_receipt(tool_name=tool, node_type=stage, result={"crystal_waters": record})
        assert receipt["facts"]["crystal_waters"] == record
        assert "crystal waters kept" in receipt["summary"]


def test_direct_variants_have_separate_records(tmp_path):
    job, prep = _job(tmp_path, _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C"))
    original = Path(job, "nodes", prep, "artifacts", "merged.pdb")
    for x in [0, 20]:
        pdb = tmp_path / f"variant_{x}.pdb"
        pdb.write_text(_atom_line(1, "CB", "ALA", "A", 1, x, 0, 0, "C") + _water(1, 20))
        cw.derive_water_record({}, cw.prepared_water_record(original, None, None), pdb, tmp_path, node_id=None)
    assert cw.topology_water_count(tmp_path / "variant_0.pdb", None, None) == 1
    assert cw.topology_water_count(tmp_path / "variant_20.pdb", None, None) == 0


def test_recording_failure_cannot_succeed(tmp_path, monkeypatch):
    from mdclaw.solvation import water
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    def failed(*args):
        raise OSError("failed water audit")

    monkeypatch.setattr(water, "_record_waters", failed)
    pdb = _hydrogenated_dipeptide(tmp_path)
    pdb.write_text(pdb.read_text().split("END")[0] + _water(1, 10) + "END\n")
    result = water._solvate_with_openmm(
        pdb, dict(success=False, errors=[], warnings=[]), str(tmp_path), "out",
        8, True, False, "Na+", "Cl-", 0, "tip3p", kept_waters={("W", "1", "")})
    assert not result["success"] and "failed water audit" in result["errors"][0]


@pytest.mark.parametrize("builder", ["hybrid", "decoupled"])
def test_bulk_water_passes_free_energy_preflight_with_empty_prep_record(tmp_path, builder):
    """Legacy solv nodes omitted the count when all deposited waters were excluded."""
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.fep.build import build_hybrid_system

    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    solute = _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C")
    base = Path(job, "nodes", prep, "artifacts")
    base.mkdir(parents=True, exist_ok=True)
    (base / "merged.pdb").write_text(solute)
    (base / cw.CRYSTAL_WATERS_FILE).write_text(json.dumps({
        "kept": [], "kept_count": 0, "dropped": [], "dropped_count": 0,
        "mode": "none", "mode_source": "default for fep", "not_selected_count": 1,
    }))
    complete_node(job, prep, artifacts={"merged_pdb": "artifacts/merged.pdb",
                                       "crystal_waters": "artifacts/crystal_waters.json"})
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    box = Path(job, "nodes", solv, "artifacts/solvated.pdb")
    box.parent.mkdir(parents=True, exist_ok=True)
    box.write_text(solute + _water(1, 15))
    complete_node(job, solv, artifacts={"solvated_pdb": "artifacts/solvated.pdb"},
                  metadata={"water_model": "opc", "crystal_waters": None})
    node = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    # Stop at the next guard, before launching either end-state build.
    if builder == "hybrid":
        result = build_hybrid_system(job_dir=job, node_id=node, mutation="A:A1A")
        assert result["code"] == "fep_mutation_spec_invalid", result
    else:
        result = build_decoupled_system(job_dir=job, node_id=node)
        assert result["code"] == "abfe_ligand_not_found", result
    assert read_node(job, node)["status"] == "pending"
    assert cw.topology_water_count(box, job, node) == 0


@pytest.mark.parametrize("second_mode", [None, "none"])
def test_direct_prep_keeps_each_merged_water_record(tmp_path, second_mode):
    from mdclaw.structure.prepare_complex import prepare_complex

    source = tmp_path / "ion.pdb"
    source.write_text("HETATM    1 ZN    ZN A   1      11.000  12.000  13.000  1.00 20.00          ZN\n"
                      "HETATM    2  O   HOH B   2      11.000  12.000  15.400  1.00 20.00           O\nEND\n")
    kwargs = dict(structure_file=str(source), output_dir=str(tmp_path / "out"),
                  include_types=["ion"], process_proteins=False, process_ligands=False)
    first = prepare_complex(**kwargs, keep_waters="metal-site")
    second = prepare_complex(**kwargs, keep_waters=second_mode)
    assert first["success"] and second["success"]
    assert first["crystal_waters_file"] != second["crystal_waters_file"]
    record = cw.prepared_water_record(first["merged_pdb"], None, None, require_record=True)
    assert record["kept_count"] == 1
    assert cw.dry_topology_refusal(record)["code"] == "crystal_waters_route_unsupported"
    later = cw.prepared_water_record(second["merged_pdb"], None, None, require_record=True)
    assert later["kept_count"] == (0 if second_mode == "none" else 1)
    assert cw.dry_topology_refusal(later) is None


@pytest.mark.parametrize("fault", ["missing_dropped", "wrong_type", "missing_author", "bad_metal", "no_mode_source"])
def test_incomplete_record_leaves_derived_prep_pending(tmp_path, fault):
    from mdclaw.structure.phosphorylation import phosphorylate_residues

    src = tmp_path / "ser.pdb"
    _write_ser_pdb(src)
    job, prep = _job(tmp_path, src.read_text())
    path = Path(job, "nodes", prep, "artifacts", cw.CRYSTAL_WATERS_FILE)
    record = json.loads(path.read_text())
    if fault == "missing_dropped":
        del record["dropped"]
    elif fault == "wrong_type":
        record["dropped"] = {}
    elif fault == "missing_author":
        del record["kept"][0]["author_chain"]
    elif fault == "bad_metal":
        record["kept"][0]["metal"] = {"resname": "MG"}
    else:
        del record["mode_source"]
    path.write_text(json.dumps(record))
    node = create_node(job, "prep", parent_node_ids=[prep])["node_id"]
    result = phosphorylate_residues(job_dir=job, node_id=node, sites_str="A:65:SEP")
    assert result.get("code") == "crystal_water_record_invalid" and result["next_action"]
    assert read_node(job, node)["status"] == "pending"


@pytest.mark.parametrize("resname,proton", [("HIE", "HE2"), ("HIS", "HE2"), ("HID", "HD1"), ("HSE", None)])
def test_protonated_histidine_nitrogen_cannot_mask_a_lost_donor(tmp_path, resname, proton):
    free, blocked = ("NE2", "ND1") if proton == "HD1" else ("ND1", "NE2")

    def site(path, a, b):
        path.write_text(_atom_line(1, "ZN", "ZN", "M", 1, 0, 0, 0, "ZN")
                        + _atom_line(2, free, resname, "A", 3, a, 0, 0, "N")
                        + _atom_line(3, blocked, resname, "A", 3, b, 0, 0, "N")
                        + (_atom_line(4, proton, resname, "A", 3, b, 1, 0, "H") if proton else ""))
        return path

    ref = site(tmp_path / "before.pdb", 2.1, 4)
    current = site(tmp_path / "after.pdb", 4, 3.05)
    report = compare_metal_sites(ref, current)["sites"][0]
    assert report["changed"] and report["donor_residues_lost"] == [f"{resname} A:3"]
    assert not report["donors"]


def test_protein_amide_and_cationic_nitrogens_are_not_metal_donors(tmp_path):
    path = tmp_path / "site.pdb"
    atoms = [("ASN", "ND2"), ("GLN", "NE2"), ("LYS", "NZ"), ("ARG", "NH1"),
             ("TRP", "NE1"), ("HIP", "ND1"), ("LYN", "NZ"), ("LIG", "N1")]
    path.write_text(_atom_line(1, "ZN", "ZN", "M", 1, 0, 0, 0, "ZN")
                    + "".join(_atom_line(i, atom, res, "A", i, 2.5, 0, 0, "N")
                              for i, (res, atom) in enumerate(atoms, 2)))
    assert compare_metal_sites(path, path)["sites"][0]["donors"] == ["LYN A:8 NZ", "LIG A:9 N1"]


@pytest.mark.parametrize("model", ["tip3p", "tip4pew", "spce"])
@pytest.mark.parametrize("ion", ["MG", "ZN"])
def test_openmm_fallback_keeps_metal_and_site_water(tmp_path, model, ion):
    from mdclaw.solvation.water import _solvate_with_openmm
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    pdb = _hydrogenated_dipeptide(tmp_path)
    metal = _atom_line(50, ion, ion, "X", 3, 12.5, 0, 0, ion).replace("ATOM  ", "HETATM")
    pdb.write_text(pdb.read_text().split("END")[0] + metal + _water(1, 15) + "END\n")
    result = _solvate_with_openmm(
        pdb, dict(success=False, errors=[], warnings=[]), str(tmp_path), "box",
        8, True, True, "Na+", "Cl-", 0.15, model, kept_waters={("W", "1", "")})
    assert result["success"], result["errors"]
    assert result["crystal_waters"]["residue_indices"] == [3]
    assert result["statistics"]["bulk_waters"] > 0
    assert compare_metal_sites(pdb, result["output_file"])["sites"][0]["crystal_waters_in_shell"] == 1


def _water_position(serial, altloc, x, occupancy, b_iso):
    line = _atom_line(serial, "O", "HOH", "W", 42, x, 0, 0, "O").replace("ATOM  ", "HETATM")
    return line[:16] + altloc + line[17:54] + f"{occupancy:6.2f}{b_iso:6.2f}" + line[66:]


@pytest.mark.parametrize("x_a,occ_a,b_a", [(2.8, .3, 10), (2.8, .5, 40), (4.2, .6, 10),
                                         (1.0, .6, 10), (2.8, 0, 10)])
def test_water_altloc_uses_best_eligible_position(tmp_path, x_a, occ_a, b_a):
    path = tmp_path / "zinc.pdb"
    path.write_text(_atom_line(1, "ZN", "ZN", "M", 1, 0, 0, 0, "ZN")
                    + _water_position(2, "A", x_a, occ_a, b_a)
                    + _water_position(3, "B", 2.4, 1 - occ_a, 20))
    result = cw.select_crystal_waters(path, [path], mode="metal-site")
    assert result["found"] == 1
    assert [w["xyz"] for w in result["kept"]] == [(2.4, 0, 0)]
    assert result["kept"][0]["altloc"] == "B"


@pytest.mark.parametrize("mode", ["metal-site", "all"])
def test_zero_occupancy_water_is_reported_and_excluded(tmp_path, mode):
    path = tmp_path / "zinc.pdb"
    path.write_text(_atom_line(1, "ZN", "ZN", "M", 1, 0, 0, 0, "ZN")
                    + _water_position(2, " ", 2.4, 0, 10))
    result = cw.select_crystal_waters(path, [path], mode=mode)
    assert result["found"] == 1 and not result["kept"]
    assert result["dropped"][0]["reason"] == "zero_occupancy"
