"""Physical properties and preflight checks across water and topology builders."""

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mdclaw._common import sha256_file
from mdclaw._node import complete_node, create_node, read_node, update_job_summaries
from mdclaw.amber.build_system import build_amber_system
from mdclaw.openmm_system.build import build_openmm_system
from mdclaw.solvation import water
from tests.test_crystal_water_contracts import _atom, _box
from tests.test_crystal_waters import _job, _water

_CELL = "CRYST1   32.000   32.000   32.000  90.00  90.00  90.00 P 1           1\n"


def _water_box(tmp_path, *, cell=True):
    pdb = tmp_path / "box.pdb"
    bulk = _water(2, 10).replace("WAT", "HOH")
    pdb.write_text((_CELL if cell else "") + _atom(1, 101, 0, res="CA") + _water(1, 2.4) + bulk + "END\n")
    info = {"output_file": str(pdb), "output_pdb_sha256": sha256_file(pdb),
            "crystal_waters": {"count": 1, "residue_indices": [1]},
            "statistics": {"bulk_waters": 1}, "box_dimensions": dict(box_a=32, box_b=32, box_c=32)}
    (tmp_path / "solvation_metadata.json").write_text(json.dumps(info))
    (tmp_path / "box_dimensions.json").write_text(json.dumps(info["box_dimensions"]))
    return pdb


def _build(pdb, model):
    result = build_openmm_system(pdb_file=str(pdb), output_dir=str(pdb.parent / "topo"),
                                 forcefield_xml=[f"amber14/{model}.xml"], minimize=False,
                                 pablo_auto_download=False)
    assert result["success"], result["errors"]
    return ElementTree.parse(result["system_xml"])


@pytest.mark.slow
@pytest.mark.parametrize("model", ["tip3p", "tip4pew", "spce"])
def test_hmr_exempts_rigid_crystal_and_bulk_waters(tmp_path, model):
    xml = _build(_water_box(tmp_path), model)
    masses = [float(p.get("mass")) for p in xml.findall("./Particles/Particle")]
    bonds = {frozenset((int(c.get("p1")), int(c.get("p2")))) for c in xml.findall("./Constraints/Constraint")}
    for oxygen in (1, 5 if model == "tip4pew" else 4):
        assert masses[oxygen:oxygen + 3] == pytest.approx([16, 1.008, 1.008], abs=.002)
        assert frozenset((oxygen + 1, oxygen + 2)) in bonds


@pytest.mark.slow
def test_periodic_packmol_box_uses_solv_dimensions_without_cryst1(tmp_path):
    xml = _build(_water_box(tmp_path, cell=False), "opc")
    assert float(xml.find("./PeriodicBoxVectors/A").get("x")) == pytest.approx(3.2)


def _ion_job(tmp_path, ion):
    job = str(tmp_path / "job")
    prep = create_node(job, "prep")["node_id"]
    pdb = tmp_path / "ion.pdb"
    pdb.write_text(_atom(1, 101, 0, res=ion) + "END\n")
    complete_node(job, prep, artifacts={"merged_pdb": str(pdb)})
    return job, create_node(job, "solv", parent_node_ids=[prep])["node_id"]


@pytest.mark.parametrize("ion", ["CU1", "AG", "TL"])
@pytest.mark.parametrize("model", ["tip3p", "tip4pew", "spce"])
def test_fallback_rejects_unsupported_oxidation_state_before_solv(tmp_path, monkeypatch, ion, model):
    job, solv = _ion_job(tmp_path, ion)
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(job_dir=job, node_id=solv, water_model=model, saltcon=0, dist=9)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("ion_counts")
    assert ion in str(result["context"]) and result["next_action"]
    assert read_node(job, solv)["status"] == "pending"


@pytest.mark.slow
@pytest.mark.parametrize("ion, charge", [("Fe", 3), ("FE2", 2)])
def test_iron_charge_survives_fallback_and_amber_xml(tmp_path, monkeypatch, ion, charge):
    job, solv = _ion_job(tmp_path, ion)
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(job_dir=job, node_id=solv, water_model="tip3p", saltcon=0, dist=12)
    assert result["success"], result["errors"]
    assert result["ion_counts"]["anion_count"] == charge
    xml = _build(Path(result["output_file"]), "tip3p")
    atom = xml.find("./Forces/Force[@type='NonbondedForce']/Particles/Particle")
    assert float(atom.get("q")) == pytest.approx(charge)


@pytest.mark.parametrize("resname", ["SOL", "TP3", "T4P", "TIP3", "SPC"])
def test_unrecorded_water_cannot_enter_solv_under_an_openmm_alias(tmp_path, monkeypatch, resname):
    job, solv = _ion_job(tmp_path, "CA")
    pdb = tmp_path / "ion.pdb"
    pdb.write_text(_atom(1, 101, 0, res="CA") + _water(1, 2.4).replace("WAT ", f"{resname:<4}") + "END\n")
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(job_dir=job, node_id=solv, water_model="tip3p", dist=9)
    assert result.get("code") == "crystal_water_record_invalid", result.get("errors")
    assert read_node(job, solv)["status"] == "pending"


@pytest.mark.slow
def test_undeclared_custom_gb_cannot_mix_with_a_solvated_box(tmp_path):
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    import openmm.app

    src = _hydrogenated_dipeptide(tmp_path)
    job, prep = _job(tmp_path, src.read_text().split("END")[0] + _atom(50, 101, 12.5, res="CA"),
                     x=15, source="argument")
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    pdb = tmp_path / "solvated.pdb"
    merged = Path(job, "nodes", prep, "artifacts/merged.pdb")
    pdb.write_text(_CELL + merged.read_text().split("END")[0] + _water(2, -7) + "END\n")
    complete_node(job, solv, artifacts={"solvated_pdb": str(pdb)},
                  metadata={"water_model": "tip3p", "crystal_waters": {"count": 1, "residue_indices": [3]}})
    xml = tmp_path / "lab.xml"
    xml.write_bytes((Path(openmm.app.__file__).parent / "data/implicit/obc2.xml").read_bytes())
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    r = build_openmm_system(job_dir=job, node_id=topo, pablo_auto_download=False, minimize=False,
                            forcefield_xml=["amber14-all.xml", "amber14/tip3p.xml", str(xml)],
                            nonbonded_method="CutoffPeriodic")
    assert r.get("code") == "crystal_waters_route_unsupported", r.get("errors")
    assert r["next_action"] and read_node(job, topo)["status"] == "pending"
    assert not list(Path(job, "nodes", topo, "artifacts").glob("*.system.xml"))


@pytest.mark.slow
def test_implicit_amber_prep_branch_ignores_sibling_solvent_cache(tmp_path):
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    job, solv, _ = _box(tmp_path)
    update_job_summaries(job, params={"solvation_type": "explicit", "water_model": "tip3p"})
    dry = create_node(job, "prep", parent_node_ids=[])["node_id"]
    complete_node(job, dry, artifacts={"merged_pdb": str(_hydrogenated_dipeptide(tmp_path))})
    topo = create_node(job, "topo", parent_node_ids=[dry])["node_id"]
    result = build_amber_system(job_dir=job, node_id=topo, implicit_solvent="OBC2", pablo_auto_download=False)
    assert result["success"], result["errors"]
    assert read_node(job, topo)["status"] == "completed"
    assert read_node(job, solv)["status"] == "completed"


@pytest.mark.parametrize("tool", ["hybrid", "decoupled"])
@pytest.mark.parametrize("record_present", [True, False])
def test_solv_zero_must_agree_with_other_records(tmp_path, tool, record_present):
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.fep.build import build_hybrid_system

    job, solv, pdb = _box(tmp_path)
    sidecar = pdb.parent / "solvation_metadata.json"
    if record_present:
        sidecar.write_text(json.dumps({**json.loads(sidecar.read_text()), "output_pdb_sha256": sha256_file(pdb)}))
    else:
        sidecar.rename(tmp_path / "saved.json")
    node = pdb.parent.parent / "node.json"
    data = json.loads(node.read_text())
    data["metadata"]["crystal_waters"] = {"count": 0}
    node.write_text(json.dumps(data))
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    if tool == "hybrid":
        r = build_hybrid_system(job_dir=job, node_id=topo, mutation="A:A1A")
    else:
        r = build_decoupled_system(job_dir=job, node_id=topo)
    assert r.get("code") == "crystal_water_record_invalid", r.get("errors")
    assert read_node(job, topo)["status"] == "pending"


@pytest.mark.slow
def test_membrane_bundle_is_already_solvated_for_gb(tmp_path):
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    pdb = tmp_path / "membrane.pdb"
    pdb.write_text(_CELL + _hydrogenated_dipeptide(tmp_path).read_text().split("END")[0]
                   + _water(1, 10) + _water(2, 15) + "END\n")
    info = {"success": True, "output_file": str(pdb), "crystal_waters": {"count": 0, "dropped": 1}}
    (tmp_path / "membrane_metadata.json").write_text(json.dumps(info))
    r = build_openmm_system(pdb_file=str(pdb), pablo_auto_download=False, minimize=False,
                            forcefield_xml=["amber14-all.xml", "amber14/tip3p.xml", "implicit/obc2.xml"],
                            nonbonded_method="NoCutoff", output_dir=str(tmp_path / "topo"))
    assert r.get("code") == "implicit_solvent_explicit_box_conflict", r.get("errors")


@pytest.mark.parametrize("ion", ["CU1", "AG", "TL", "ag", "tl"])
def test_xml_builder_cannot_assign_another_oxidation_state_to_an_existing_box(tmp_path, ion):
    job, solv = _ion_job(tmp_path, ion)
    pdb = tmp_path / "solvated.pdb"
    pdb.write_text(_CELL + _atom(1, 101, 0, res=ion) + _water(1, 5) + _atom(4, 4, 10, res="CL") + "END\n")
    complete_node(job, solv, artifacts={"solvated_pdb": str(pdb)},
                  metadata={"water_model": "tip3p", "crystal_waters": {"count": 0}})
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    r = build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=["amber14/tip3p.xml"],
                            pablo_auto_download=False, minimize=False)
    assert r.get("code") == "unsupported_ion_for_water_model", r.get("errors")
    assert read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("extra", ["EP", "EPW", "Q"])
def test_unrecorded_four_site_water_with_an_elementless_extra_point(tmp_path, extra):
    from tests.test_phosphorylation import _atom_line

    pdb = tmp_path / "external.pdb"
    ep = _atom_line(106, extra, "SOL", "W", 1, 8.625, 0, 0, "").replace("ATOM  ", "HETATM")
    pdb.write_text(_atom(1, 101, 0, res="CA") + _water(1, 8.5).replace("WAT ", "SOL ") + ep + "END\n")
    r = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip4pew", dist=9)
    assert r.get("code") == "crystal_water_record_invalid", r.get("errors")


@pytest.mark.slow
def test_portable_box_validates_its_water_model_against_custom_xml(tmp_path):
    pdb = _water_box(tmp_path, cell=False)
    path = tmp_path / "solvation_metadata.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "parameters": {"water_model": "tip3p"}}))
    result = build_openmm_system(pdb_file=str(pdb), output_dir=str(tmp_path / "topo"),
                                 forcefield_xml=["amber14/opc.xml"], minimize=False, pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")


@pytest.mark.parametrize("fixed", [False, True])
def test_fallback_recovery_names_a_backend_that_supports_the_ions(tmp_path, monkeypatch, fixed):
    from mdclaw._envelope import dag_context

    job, solv = _ion_job(tmp_path, "CU1")
    if fixed:
        solv = create_node(job, "solv", parent_node_ids=["prep_001"],
                           conditions={"water_model": "tip3p"})["node_id"]
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(job_dir=job, node_id=solv, water_model="tip3p", saltcon=0, dist=9)
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert "packmol-memgen" in result["next_action"] and "--water-model opc" in result["next_action"]
    action = dag_context(job, solv, {})["next"]
    assert action["action"] == ("branch" if fixed else "run")
    if fixed:
        assert "--node-type solv" in action["create_command"]
        solv = create_node(job, "solv", parent_node_ids=["prep_001"])["node_id"]
    result = water.solvate_structure(job_dir=job, node_id=solv, water_model="opc", saltcon=0, dist=9)
    assert result["code"] == "openmm_fallback_unsupported_water_model"
    assert "packmol-memgen" in result["next_action"]
    assert read_node(job, solv)["status"] == "pending"


@pytest.mark.slow
@pytest.mark.parametrize("xml_kind", ["renamed", "included"])
@pytest.mark.parametrize("direct", [True, False])
def test_loaded_water_template_must_match_the_solvation_model(tmp_path, direct, xml_kind):
    import openmm.app

    job, solv, pdb = _box(tmp_path)
    pdb.write_text(_CELL + pdb.read_text())
    xml = tmp_path / "lab.xml"
    if xml_kind == "renamed":
        xml.write_bytes((Path(openmm.app.__file__).parent / "data/amber14/opc.xml").read_bytes())
    else:
        xml.write_text('<ForceField><Include file="amber14/opc.xml"/></ForceField>')
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    args = (dict(pdb_file=str(pdb), output_dir=str(tmp_path / "topo")) if direct
            else dict(job_dir=job, node_id=topo))
    result = build_openmm_system(**args, forcefield_xml=[str(xml)], minimize=False, pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert "tip3p" in result["next_action"] and "opc" in result["next_action"]
    assert read_node(job, topo)["status"] == "pending"


def test_periodic_validation_never_fails_a_topology_owned_by_another_process(tmp_path):
    import subprocess
    import sys

    from mdclaw.node.lifecycle import NodeAlreadyRunningError
    from mdclaw.node.owner import read_owner
    from tests.test_md_run_guard import _owned_by

    job, solv, _ = _box(tmp_path)
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        _owned_by(job, topo, owner)
        with pytest.raises(NodeAlreadyRunningError):
            build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=[])
        assert read_node(job, topo)["status"] == "running"
        assert read_owner(job, topo)["pid"] == owner.pid


@pytest.mark.slow
def test_periodic_topology_reserves_the_node_and_records_all_stages(tmp_path, monkeypatch):
    from mdclaw import _topology_pablo
    from mdclaw.node.owner import owner_is_this_process, read_owner

    job, solv, pdb = _box(tmp_path)
    pdb.write_text(_CELL + pdb.read_text())
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    load = _topology_pablo.load_topology
    owners = []

    def capture(*args, **kwargs):
        owners.append(owner_is_this_process(read_owner(job, topo)))
        return load(*args, **kwargs)

    monkeypatch.setattr(_topology_pablo, "load_topology", capture)
    result = build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=["amber14/tip3p.xml"],
                                 minimize=False, pablo_auto_download=False)
    assert result["success"], result.get("errors")
    assert owners == [True] and read_owner(job, topo) is None
    stages = read_node(job, topo)["metadata"]["topology_build_stage_history"]
    assert [s["stage"] for s in stages[:3]] == ["pablo_load", "modeller_prepare", "system_generator_create_system"]


@pytest.mark.parametrize("ion", ["ag", "tl"])
def test_ambiguous_ion_spelling_cannot_select_a_charge_by_element(tmp_path, monkeypatch, ion):
    job, solv = _ion_job(tmp_path, ion)
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    r = water.solvate_structure(job_dir=job, node_id=solv, water_model="tip3p", saltcon=0, dist=9)
    assert r.get("code") == "unsupported_ion_for_water_model"
    assert ion.upper() in r["next_action"] and ion.title() in r["next_action"]
    assert read_node(job, solv)["status"] == "pending"


def test_missing_periodic_box_does_not_seal_the_topology_before_a_build(tmp_path):
    job, solv, _ = _box(tmp_path)
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    result = build_amber_system(job_dir=job, node_id=topo, pablo_auto_download=False)
    assert result.get("code") == "explicit_solvent_box_dimensions_missing"
    assert read_node(job, topo)["status"] == "pending"
    assert "solv" in result["next_action"]


@pytest.mark.slow
def test_dry_prep_does_not_inherit_an_unrelated_adjacent_box(tmp_path):
    from tests.test_openmm_system_server import _hydrogenated_dipeptide

    job, _, _ = _box(tmp_path)
    prep = create_node(job, "prep", parent_node_ids=[])["node_id"]
    pdb = _hydrogenated_dipeptide(tmp_path)
    (pdb.parent / "box_dimensions.json").write_text(json.dumps(dict(box_a=30, box_b=30, box_c=30)))
    complete_node(job, prep, artifacts={"merged_pdb": str(pdb)})
    topo = create_node(job, "topo", parent_node_ids=[prep])["node_id"]
    r = build_amber_system(job_dir=job, node_id=topo, implicit_solvent="OBC2", pablo_auto_download=False)
    assert r["success"], r.get("errors")
    assert r["solvent_type"] == "implicit"
