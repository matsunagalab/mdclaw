"""Water identity must agree across the portable box, DAG and assigned parameters."""

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mdclaw._common import sha256_file
from mdclaw._node import complete_node, create_node, read_node
from mdclaw.amber.build_system import build_amber_system
from mdclaw.openmm_system.build import build_openmm_system
from tests.test_crystal_water_builds import _CELL
from tests.test_crystal_waters import _job, _water
from tests.test_water_xml_identity import _openmm


def _box(directory, model):
    directory.mkdir(exist_ok=True, parents=True)
    pdb = directory / "solvated.pdb"
    pdb.write_text(_CELL + _water(1, 0) + _water(2, 5) + "END\n")
    dims = dict(box_a=32, box_b=32, box_c=32)
    (directory / "box_dimensions.json").write_text(json.dumps(dims))
    if model:
        (directory / "solvation_metadata.json").write_text(json.dumps({
            "output_file": str(pdb), "output_pdb_sha256": sha256_file(pdb),
            "parameters": {"water_model": model}, "box_dimensions": dims,
            "crystal_waters": {"count": 1, "residue_indices": [0]},
        }))
    return pdb


def _dag(tmp_path, *, bundle="tip3p", parent="tip3p", fixed=None):
    job, prep = _job(tmp_path, "", x=0, source="argument")
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    _box(Path(job, "nodes", solv, "artifacts"), bundle)
    complete_node(job, solv, artifacts={"solvated_pdb": "artifacts/solvated.pdb",
                                       "box_dimensions": "artifacts/box_dimensions.json"},
                  metadata={"water_model": parent, "crystal_waters": {"count": 1, "residue_indices": [0]}})
    topo = create_node(job, "topo", parent_node_ids=[solv],
                       conditions={"water_model": fixed} if fixed else {})["node_id"]
    return job, topo


def _charges(result):
    assert result["success"], result.get("errors")
    particles = ElementTree.parse(result["system_xml"]).findall(
        "./Forces/Force[@type='NonbondedForce']/Particles/Particle")
    return [float(atom.get("q")) for atom in particles]


@pytest.mark.parametrize("expected,loaded", [("tip3p", "spce"), ("opc", "tip4pew"), ("opc", "tip4p2005")])
@pytest.mark.parametrize("kind", ["included", "renamed"])
def test_non_hoh_water_model_mismatch_despite_equal_site_count(tmp_path, kind, expected, loaded):
    import openmm.app

    job, topo = _dag(tmp_path, bundle=expected, parent=expected)
    xml = tmp_path / "lab.xml"
    source = f"charmm36/{loaded}.xml"
    if kind == "included":
        xml.write_text(f'<ForceField><Include file="{source}"/></ForceField>')
    else:
        xml.write_bytes((Path(openmm.app.__file__).parent / "data" / source).read_bytes())
    result = build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=[str(xml)],
                                 minimize=False, pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert expected in result["next_action"] and loaded in result["next_action"]
    assert read_node(job, topo)["status"] == "pending" and not result.get("system_xml")


@pytest.mark.parametrize("model,charges", [("spce", [-.8476, .4238, .4238]),
                                           ("tip4pew", [0, .52422, .52422, -1.04844])])
@pytest.mark.parametrize("bundle", [False, True])
def test_assigned_charmm_template_identifies_water(tmp_path, model, charges, bundle):
    pdb = _box(tmp_path, model if bundle else None)
    xml = tmp_path / "lab.xml"
    xml.write_text(f'<ForceField><Include file="charmm36/{model}.xml"/></ForceField>')
    result = _openmm(pdb, str(xml))
    assert _charges(result) == pytest.approx(charges * 2)
    assert result["parameters"]["water_model"] == model


@pytest.mark.parametrize("prefix", ["lab-", "tip3p-"])
def test_custom_charges_do_not_inherit_an_unverified_water_label(tmp_path, prefix):
    import openmm.app

    pdb = _box(tmp_path, "tip3p")
    xml = tmp_path / "lab.xml"
    text = (Path(openmm.app.__file__).parent / "data/tip3p.xml").read_text()
    xml.write_text(text.replace("tip3p-", prefix).replace("-0.834", "-0.8").replace("0.417", "0.4"))
    result = _openmm(pdb, str(xml))
    assert _charges(result) == pytest.approx([-.8, .4, .4] * 2)
    assert result["parameters"]["water_model"] is None
    assert any("water model" in warning.lower() for warning in result["warnings"])


def test_recognized_aliases_of_the_same_box_model_agree(tmp_path):
    job, topo = _dag(tmp_path, parent="spce", bundle="SPC/E")
    result = build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=["charmm36/spce.xml"],
                                 minimize=False, pablo_auto_download=False)
    assert _charges(result) == pytest.approx([-.8476, .4238, .4238] * 2)
    assert read_node(job, topo)["metadata"]["water_model"] == "spce"


@pytest.mark.parametrize("model", [None, "auto", "TIP3P"])
def test_direct_amber_honors_the_portable_box_and_pairs_the_protein_forcefield(tmp_path, model):
    result = build_amber_system(pdb_file=str(_box(tmp_path, "tip3p")), water_model=model,
                                output_dir=str(tmp_path / "out"), minimize_max_iterations=1,
                                pablo_auto_download=False)
    assert _charges(result) == pytest.approx([-.834, .417, .417] * 2)
    assert result["parameters"]["water_model"] == "tip3p"
    assert result["parameters"]["forcefield"] == "ff14SB"
    if model != "TIP3P":
        assert "bundle" in result["parameters"]["water_model_source"]


def test_direct_amber_retains_default_without_a_solvation_record(tmp_path):
    result = build_amber_system(pdb_file=str(_box(tmp_path, None)), output_dir=str(tmp_path / "out"),
                                minimize_max_iterations=1, pablo_auto_download=False)
    assert _charges(result) == pytest.approx([0, .679142, .679142, -1.358284] * 2)
    assert result["parameters"]["water_model"] == "opc"
    assert result["parameters"]["forcefield"] == "ff19SB"


@pytest.mark.parametrize("model", ["opc", "spce"])
def test_amber_rejects_explicit_water_conflicting_with_bundle(tmp_path, model):
    result = build_amber_system(pdb_file=str(_box(tmp_path, "tip3p")), water_model=model,
                                output_dir=str(tmp_path / "out"), minimize_max_iterations=1,
                                pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert "tip3p" in result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("builder", [build_amber_system, build_openmm_system])
def test_bundle_must_agree_with_the_parent_solv_node(tmp_path, builder):
    job, topo = _dag(tmp_path, bundle="opc")
    kwargs = {"forcefield_xml": ["amber14/tip3p.xml"], "minimize": False} if builder is build_openmm_system else {}
    result = builder(job_dir=job, node_id=topo, pablo_auto_download=False, **kwargs)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert "bundle" in result["next_action"]
    assert read_node(job, topo)["status"] == "pending" and not result.get("system_xml")


def test_amber_omission_cannot_satisfy_a_fixed_model_conflicting_with_the_parent(tmp_path):
    job, topo = _dag(tmp_path, fixed="opc")
    result = build_amber_system(job_dir=job, node_id=topo, pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert result["retry_same_node"] is False and "--node-type topo" in result["next_command"]
    assert read_node(job, topo)["status"] == "pending"


def test_local_xml_basename_cannot_override_a_matching_template(tmp_path):
    pdb = _box(tmp_path, "spce")
    xml = tmp_path / "tip3p.xml"
    xml.write_text('<ForceField><Include file="charmm36/spce.xml"/></ForceField>')
    result = _openmm(pdb, str(xml))
    assert _charges(result) == pytest.approx([-.8476, .4238, .4238] * 2)
    assert result["parameters"]["water_model"] == "spce"


@pytest.mark.parametrize("mixed", [False, True])
def test_amber_cannot_silently_override_recorded_three_site_model(tmp_path, mixed):
    from tests.test_phosphorylation import _atom_line

    pdb = _box(tmp_path, "tip3p")
    text = pdb.read_text()
    for i, x in [(1, 0), (2, 5)]:
        ep = _atom_line(100 + 3*i + 3, "EP", "WAT", "W", i, x + .1, 0, 0, "").replace("ATOM  ", "HETATM")
        text = text.replace(_water(i, x), _water(i, x) + ep)
    if mixed:
        others = "".join(_water(i, i % 6 * 4, i // 6 * 4) for i in range(3, 51))
        text = text.replace("END\n", others + "END\n")
    pdb.write_text(text)
    bundle = tmp_path / "solvation_metadata.json"
    bundle.write_text(json.dumps({**json.loads(bundle.read_text()), "output_pdb_sha256": sha256_file(pdb)}))
    result = build_amber_system(pdb_file=str(pdb), water_model="tip3p", output_dir=str(tmp_path / "out"),
                                minimize_max_iterations=1, pablo_auto_download=False)
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert "bundle" in result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("model", ["tip3p", "charmm36/water"])
@pytest.mark.parametrize("field", ["epsilon", "sigma"])
def test_custom_lj_cannot_keep_the_template_model_name(tmp_path, model, field):
    import openmm.app

    pdb = _box(tmp_path, "tip3p")
    xml = tmp_path / "custom.xml"
    root = ElementTree.parse(Path(openmm.app.__file__).parent / "data" / (model + ".xml"))
    # CHARMM supplies its Lennard-Jones parameters in a separate generator.
    selector = ("LennardJonesForce/Atom[@type='OT']" if model.startswith("charmm")
                else "NonbondedForce/Atom[@type='tip3p-O']")
    oxygen = root.find(selector)
    oxygen.set(field, str(1.1 * float(oxygen.get(field))))
    root.write(xml)
    result = _openmm(pdb, str(xml))
    assert _charges(result) == pytest.approx([-.834, .417, .417] * 2)
    assert result["parameters"]["water_model"] is None
    assert any("water model" in warning.lower() for warning in result["warnings"])


def _periodic_inputs(tmp_path, *, tool="build_hybrid_system", recorded=True):
    from mdclaw.fep.build import _resolve_inputs

    pdb = _box(tmp_path, "tip3p" if recorded else None)
    if recorded:
        metadata = pdb.parent / "solvation_metadata.json"
        box = json.loads(metadata.read_text())
        box["crystal_waters"] = {"count": 0, "residue_indices": []}
        metadata.write_text(json.dumps(box))
    return _resolve_inputs(
        job_dir=None, node_id=None, mutation="A:A1G", pdb_file=str(pdb), forcefield=None,
        water_model=None, hmr=False, is_membrane=False, ligand_chemistry=None, disulfide_bonds=None,
        box_dimensions=None if recorded else dict(box_a=32, box_b=32, box_c=32), mutant_backend="pdbfixer",
        n_windows=5, lambda_schedule=None, softcore_alpha=0.5, output_name="test", tool=tool,
        endstate_builder="openmm" if tool == "build_hybrid_system" else "amber")


@pytest.mark.parametrize("tool", ["build_hybrid_system", "build_decoupled_system"])
def test_portable_alchemical_box_keeps_dimensions(tmp_path, tool):
    inputs = _periodic_inputs(tmp_path, tool=tool)
    assert inputs.water_model == "tip3p"
    assert inputs.box_dimensions == dict(box_a=32, box_b=32, box_c=32)


@pytest.mark.parametrize("models", [("spce", "spce"), ("tip3p", "spce"), ("tip3p", None)])
def test_periodic_endstates_must_verify_inherited_water(tmp_path, monkeypatch, models):
    from mdclaw.fep.build import BuildStepError, _build_endstates
    from mdclaw.openmm_system import build

    inputs = _periodic_inputs(tmp_path)
    inputs.box_dimensions = dict(box_a=32, box_b=32, box_c=32)
    assigned = iter(models)
    monkeypatch.setattr(build, "build_openmm_system",
                        lambda **kw: {"success": True, "parameters": {"water_model": next(assigned)}})
    with pytest.raises(BuildStepError) as error:
        _build_endstates(inputs, None, inputs.pdb_file, tmp_path, hmr=False,
                         endstate_builder="openmm", forcefield_xml=["lab.xml"])
    assert error.value.code == "solvation_topology_water_model_mismatch"


def test_unrecorded_periodic_endstates_use_the_assigned_model(tmp_path, monkeypatch):
    from mdclaw.fep.build import _build_endstates
    from mdclaw.openmm_system import build

    inputs = _periodic_inputs(tmp_path, recorded=False)
    monkeypatch.setattr(build, "build_openmm_system",
                        lambda **kw: {"success": True, "parameters": {"water_model": "spce"}})
    _build_endstates(inputs, None, inputs.pdb_file, tmp_path, hmr=False,
                     endstate_builder="openmm", forcefield_xml=["lab.xml"])
    assert inputs.water_model == "spce"


@pytest.mark.parametrize("builder", [build_amber_system, build_openmm_system])
@pytest.mark.parametrize("conflict", ["opc", ["tip3p"]])
def test_bundle_model_declarations_must_agree(tmp_path, builder, conflict):
    pdb = _box(tmp_path, "tip3p")
    path = pdb.parent / "solvation_metadata.json"
    info = json.loads(path.read_text())
    info["water_model"] = conflict
    path.write_text(json.dumps(info))
    kwargs = dict(forcefield_xml=["tip3p.xml"], minimize=False) if builder == build_openmm_system else {}
    result = builder(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), pablo_auto_download=False, **kwargs)
    assert result.get("code") == "crystal_water_record_invalid"


def test_charmm_variants_are_checked_against_their_own_distribution(tmp_path):
    import openmm.app

    source = Path(openmm.app.__file__).parent / "data/charmm36_2024/spce.xml"
    if not source.is_file():
        pytest.skip("OpenMM distribution does not include the 2024 CHARMM parameters")
    pdb = _box(tmp_path, "spce")
    xml = tmp_path / "lab.xml"
    xml.write_text('<ForceField><Include file="charmm36_2024/spce.xml"/></ForceField>')
    result = _openmm(pdb, str(xml))
    assert _charges(result) == pytest.approx([-.8476, .4238, .4238] * 2)
    assert result["parameters"]["water_model"] == "spce"


@pytest.mark.parametrize("builder", [build_amber_system, build_openmm_system])
@pytest.mark.parametrize("dag", [False, True])
@pytest.mark.parametrize("source", ["bundle", "sidecar", "CRYST1"])
def test_box_dimensions_must_agree_before_topology(tmp_path, builder, dag, source):
    if dag:
        job, topo = _dag(tmp_path)
        pdb = Path(job, "nodes", "solv_001", "artifacts", "solvated.pdb")
        args = dict(job_dir=job, node_id=topo)
    else:
        pdb = _box(tmp_path, "tip3p")
        args = dict(pdb_file=str(pdb), output_dir=str(tmp_path / "out"))
    bundle = pdb.parent / "solvation_metadata.json"
    data = json.loads(bundle.read_text())
    if source == "bundle":
        data["box_dimensions"]["box_b"] = 35
    elif source == "sidecar":
        (pdb.parent / "box_dimensions.json").write_text(json.dumps(dict(box_a=32, box_b=35, box_c=32)))
    else:
        pdb.write_text(pdb.read_text().replace("32.000", "35.000", 1))
        data["output_pdb_sha256"] = sha256_file(pdb)
    bundle.write_text(json.dumps(data))
    options = (dict(forcefield_xml=["amber14/tip3p.xml"], minimize=False) if builder is build_openmm_system
               else dict(minimize_max_iterations=1))
    result = builder(**args, **options, pablo_auto_download=False)
    assert result.get("code") == "explicit_solvent_box_dimensions_missing", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")
    if dag:
        assert read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("length", ["32", [32], True, None, 0, -1, float("inf"), float("nan")])
def test_invalid_portable_box_length_before_alchemical_build(tmp_path, length):
    from mdclaw.fep.build import build_hybrid_system

    pdb = _box(tmp_path, "tip3p")
    bundle = tmp_path / "solvation_metadata.json"
    data = json.loads(bundle.read_text())
    data["crystal_waters"] = {"count": 0, "residue_indices": []}
    data["box_dimensions"]["box_c"] = length
    bundle.write_text(json.dumps(data))
    result = build_hybrid_system(mutation="A:A1G", pdb_file=str(pdb), output_dir=str(tmp_path / "out"))
    assert result.get("code") == "explicit_solvent_box_dimensions_missing", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("builder", [build_amber_system, build_openmm_system])
@pytest.mark.parametrize("fallback", ["CRYST1", "sidecar", "rounded"])
def test_legacy_box_dimensions_and_cryst1_precision(tmp_path, builder, fallback):
    pdb = _box(tmp_path, "tip3p")
    bundle = tmp_path / "solvation_metadata.json"
    data = json.loads(bundle.read_text())
    if fallback == "rounded":
        data["box_dimensions"]["box_a"] = 32.00049
        (tmp_path / "box_dimensions.json").write_text(json.dumps(data["box_dimensions"]))
    else:
        del data["box_dimensions"]
        if fallback == "CRYST1":
            (tmp_path / "box_dimensions.json").unlink()
        else:
            pdb.write_text(pdb.read_text().removeprefix(_CELL))
            data["output_pdb_sha256"] = sha256_file(pdb)
    bundle.write_text(json.dumps(data))
    if builder is build_openmm_system:
        result = _openmm(pdb, "amber14/tip3p.xml")
    else:
        result = builder(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), minimize_max_iterations=1,
                         pablo_auto_download=False)
    assert result["success"], result.get("errors")
    vector = ElementTree.parse(result["system_xml"]).find("./PeriodicBoxVectors/A")
    expected_nm = 3.4 if builder is build_amber_system else 3.2
    assert float(vector.get("x")) == pytest.approx(expected_nm, abs=5e-5)


@pytest.mark.parametrize("tool", ["amber", "hybrid", "decoupled"])
@pytest.mark.parametrize("value", ["32", 34])
def test_box_dimensions_argument_cannot_override_bundle(tmp_path, tool, value):
    from mdclaw.fep.abfe import build_decoupled_system
    from mdclaw.fep.build import build_hybrid_system

    pdb = _box(tmp_path, "tip3p")
    bundle = tmp_path / "solvation_metadata.json"
    data = json.loads(bundle.read_text())
    data["crystal_waters"] = {"count": 0}
    bundle.write_text(json.dumps(data))
    args = dict(pdb_file=str(pdb), output_dir=str(tmp_path / "out"),
                box_dimensions=dict(box_a=32, box_b=32, box_c=value))
    if tool == "amber":
        result = build_amber_system(**args, pablo_auto_download=False, minimize_max_iterations=1)
    elif tool == "hybrid":
        result = build_hybrid_system(**args, mutation="A:A1G")
    else:
        result = build_decoupled_system(**args)
    assert result.get("code") == "explicit_solvent_box_dimensions_missing", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("location", ["metadata", "artifact"])
def test_solv_box_dimensions_are_checked_even_for_custom_artifact_names(tmp_path, location):
    job, topo = _dag(tmp_path)
    node = Path(job, "nodes", "solv_001", "node.json")
    data = json.loads(node.read_text())
    if location == "metadata":
        data["metadata"]["box_dimensions"] = dict(box_a=32, box_b=32, box_c=36)
    else:
        data["artifacts"]["box_dimensions"] = "artifacts/custom.json"
        (node.parent / "artifacts/custom.json").write_text("[32, 32, 32]")
    node.write_text(json.dumps(data))
    result = build_openmm_system(job_dir=job, node_id=topo, forcefield_xml=["amber14/tip3p.xml"],
                                 minimize=False, pablo_auto_download=False)
    assert result.get("code") == "explicit_solvent_box_dimensions_missing", result.get("errors")
    assert result["next_action"] and read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("explicit_conflict", [False, True])
def test_openmm_legacy_lengths_do_not_override_cryst1_angles(tmp_path, explicit_conflict):
    pdb = _box(tmp_path, "tip3p")
    pdb.write_text(_CELL[:47] + " 110.00" + pdb.read_text()[54:])
    bundle = tmp_path / "solvation_metadata.json"
    data = json.loads(bundle.read_text())
    data["output_pdb_sha256"] = sha256_file(pdb)
    if explicit_conflict:
        data["box_dimensions"]["gamma"] = 90
    bundle.write_text(json.dumps(data))
    result = _openmm(pdb, "amber14/tip3p.xml")
    if explicit_conflict:
        assert result.get("code") == "explicit_solvent_box_dimensions_missing"
        return
    assert result["success"], result["errors"]
    vector = ElementTree.parse(result["system_xml"]).find("./PeriodicBoxVectors/B")
    assert float(vector.get("x")) == pytest.approx(-1.094464, abs=1e-5)
