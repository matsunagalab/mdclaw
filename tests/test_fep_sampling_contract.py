"""The recorded physical leg must still describe each sample and comparison."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.abfe import ABFE_KIND, _protocol, abfe_windows, estimate_binding_dg
from mdclaw.fep.analysis import FepAnalysisError, collect_windows, estimate_ddg
from mdclaw.fep.protocol import build_protocol, windows_from_schedule
from mdclaw.fep.run import run_fep
from tests import test_abfe, test_fep

_RUN = dict(platform="Reference", sampling_time_ns=0.00002, sample_interval_ps=0.01,
            equilibration_time_ns=0, timestep_fs=1, hmr=False, random_seed=3)


def _write(path, data):
    path.write_text(json.dumps(data))
    return str(path)


def _state(system, positions, path, box=None):
    import openmm

    ctx = openmm.Context(system, openmm.VerletIntegrator(0.001), openmm.Platform.getPlatformByName("Reference"))
    ctx.setPositions(positions)
    if box is not None:
        ctx.setPeriodicBoxVectors(*box)
    path.write_text(openmm.XmlSerializer.serialize(ctx.getState(getPositions=True, getVelocities=True)))
    return str(path)


@pytest.fixture
def complex_job(tmp_path):
    openmm = pytest.importorskip("openmm")
    from openmm import app

    from mdclaw._node import create_node
    from mdclaw.fep.boresch import boresch_force
    from mdclaw.fep.decouple import COUPLED

    job, source, prep = test_abfe._job_with_complex_prep(tmp_path)

    def child(kind, parent):
        return create_node(str(job), kind, parent_node_ids=[parent])["node_id"]

    top, ligand_indices = test_abfe._complex_topology()
    positions = test_abfe._frames(0.01)[0]
    system = openmm.System()
    force = openmm.CustomExternalForce("fep_elec_old*x")
    for name, default in COUPLED.items():
        force.addGlobalParameter(name, default)
    for i in range(top.getNumAtoms()):
        system.addParticle(12.0)
        force.addParticle(i, [])
    system.addForce(force)
    eq_state = Path(_state(system, positions, tmp_path / "eq.xml"))
    solv = child("solv", prep)
    test_abfe._complete(job, solv)
    topo = child("topo", solv)
    test_abfe._complete(job, topo, {"amber_metadata": "artifacts/amber_metadata.json"},
                        files=[("artifacts/amber_metadata.json", json.dumps({"parameters": {}, "forcefield_provenance": {}}))])
    minimum = child("min", topo)
    test_abfe._complete(job, minimum, {"state": "artifacts/min.xml"}, files=[("artifacts/min.xml", eq_state.read_text())])
    eq = child("eq", minimum)
    test_abfe._complete(job, eq, {"state": "artifacts/eq.xml"}, files=[("artifacts/eq.xml", eq_state.read_text())])
    restrained = child("topo", eq)
    directory = job / "nodes" / restrained / "artifacts"
    directory.mkdir(exist_ok=True)
    restraint = test_abfe._restraint(ligand_atoms=tuple(ligand_indices[:3]))
    system.addForce(boresch_force(restraint, periodic=False))
    (directory / "system.xml").write_text(openmm.XmlSerializer.serialize(system))
    with (directory / "topology.pdb").open("w") as fh:
        app.PDBFile.writeFile(top, positions, fh)
    (directory / "state.xml").write_text(eq_state.read_text())
    ligand = {"residue_name": "LIG", "smiles": "CCCC"}
    schedules = {"elec_lambdas": [1, 0], "sterics_lambdas": [1, 0]}
    solvent = _protocol(ligand, "solvent", *abfe_windows([1, 0], [1, 0]), 0.5, schedules)
    other = _write(tmp_path / "solvent.json", solvent)
    schedules = {**schedules, "restraint_lambdas": [0, 1]}
    protocol = _protocol(ligand, "complex", *abfe_windows([1, 0], [1, 0], [0, 1]), 0.5, schedules)
    _write(directory / "fep_protocol.json", protocol)
    _write(directory / "hybrid_manifest.json", dict(kind=ABFE_KIND, leg="complex", ligand=ligand,
                                                   schedules=schedules, boresch=restraint.to_json()))
    _write(directory / "amber_metadata.json", {"parameters": {}, "forcefield_provenance": {}})
    artifacts = {p.name.replace(".", "_") if p.suffix != ".json" else p.stem: f"artifacts/{p.name}"
                 for p in directory.iterdir()}
    test_abfe._complete(job, restrained, artifacts, {"fep": {"kind": ABFE_KIND, "leg": "complex", "restraint": "boresch"}})
    return str(job), child("fep", restrained), directory, other


@pytest.mark.slow
@pytest.mark.parametrize("override", ["solvent", "copied", None])
def test_dag_uses_the_topology_protocol(tmp_path, complex_job, override):
    from mdclaw._node import read_node

    job, node, directory, other = complex_job
    if override == "copied":
        copied = json.loads((directory / "fep_protocol.json").read_text())
        copied["windows"][1]["parameters"]["fep_elec_old"] = 0.5
        other = _write(tmp_path / "other.json", copied)
    result = run_fep(**_RUN, job_dir=job, node_id=node, pressure_bar=0,
                     fep_protocol_file=other if override else None)
    if override:
        assert result.get("code") == "fep_hybrid_topology_required", result
        assert read_node(job, node)["status"] == "pending"
    else:
        assert result["success"], result
        assert [w["parameters"]["fep_restraint"] for w in result["windows"]] == [0, 1, 1, 1]


@pytest.mark.slow
@pytest.mark.parametrize("change", ["solvent", "no_manifest", "ligand", "endpoint", None])
def test_direct_system_protocol_contract(tmp_path, complex_job, change):
    job, node, directory, other = complex_job
    protocol = directory / "fep_protocol.json"
    data = json.loads(protocol.read_text())
    if change in ("solvent", "no_manifest"):
        protocol = other
        if change == "no_manifest":
            (directory / "hybrid_manifest.json").unlink()
    elif change:
        if change == "ligand":
            data["transformation"]["ligand"]["smiles"] = "O"
        else:
            data["windows"][0]["parameters"]["fep_restraint"] = 1
        _write(protocol, data)
    result = run_fep(**_RUN, system_xml_file=str(directory / "system.xml"), pressure_bar=0,
                     topology_pdb_file=str(directory / "topology.pdb"), fep_protocol_file=str(protocol),
                     output_dir=str(tmp_path / "out"))
    if change:
        assert result.get("code") in {"fep_hybrid_topology_required", "fep_protocol_invalid"}, result
        assert not (tmp_path / "out").exists()
    else:
        assert result["success"], result


@pytest.fixture
def periodic_leg(tmp_path):
    openmm = pytest.importorskip("openmm")
    from openmm import app

    topo = test_fep.TestVacuumPipeline._hybrid_triple(tmp_path)
    system_file = topo / "system.xml"
    system = openmm.XmlSerializer.deserialize(system_file.read_text())
    for force in system.getForces():
        if isinstance(force, (openmm.NonbondedForce, openmm.CustomNonbondedForce)):
            force.setNonbondedMethod(force.CutoffPeriodic)
    box = np.eye(3) * 3.0
    system.setDefaultPeriodicBoxVectors(*box)
    system_file.write_text(openmm.XmlSerializer.serialize(system))
    pdb = app.PDBFile(str(topo / "topology.pdb"))
    states = [_state(system, pdb.positions, tmp_path / f"state_{i}.xml", b)
              for i, b in enumerate([box, np.eye(3) * 3.1, box + [[0, 0, 0], [0.2, 0, 0], [0, 0, 0]]])]
    common = dict(**_RUN, system_xml_file=str(system_file), topology_pdb_file=str(topo / "topology.pdb"),
                  fep_protocol_file=str(topo / "fep_protocol.json"), state_xml_file=states[0],
                  output_dir=str(tmp_path / "out"))
    return common, states


@pytest.mark.slow
@pytest.mark.parametrize("operation", ["restart", "collect"])
@pytest.mark.parametrize("pressure,other", [(0, 0), (0, 1), (0, 2), (1, 1)])
def test_box_vectors_are_part_of_fixed_cell_ensemble(periodic_leg, operation, pressure, other):
    common, states = periodic_leg
    common["pressure_bar"] = pressure
    first = run_fep(**common, lambda_indices="0", restart_from=states[0])
    assert first["success"], first
    index = first["fep_windows"]
    second = run_fep(**common, lambda_indices="1-2", restart_from=states[other],
                     restart_windows_file=index if operation == "restart" else None)
    if not pressure and other:
        if operation == "restart":
            assert second.get("code") == "fep_windows_incompatible", second
        else:
            assert second["success"], second
            with pytest.raises(FepAnalysisError, match="box"):
                collect_windows([index, second["fep_windows"]])
    else:
        assert second["success"], second
        assert len(collect_windows([index, second["fep_windows"]])["windows"]) == 3


@pytest.mark.slow
def test_continuation_checks_the_actual_parent_restart_box(periodic_leg):
    common, states = periodic_leg
    first = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_from=states[0])
    assert first["success"], first
    Path(first["windows"][0]["state_file"]).write_bytes(Path(states[2]).read_bytes())
    result = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_from=states[0],
                     restart_windows_file=first["fep_windows"])
    assert result.get("code") == "fep_windows_incompatible", result


def _mutation_leg(path, pressure, correction="none", **kwargs):
    path.mkdir()
    protocol = build_protocol(mutation={"label": "A:S2K"}, windows=windows_from_schedule("0,0.5,1"))
    proto = _write(path / "fep_protocol.json", protocol)
    return _write(path / "result.json", dict(protocol_file=proto, mutation=protocol["mutation"], n_states=3,
                                             temperature_kelvin=300, pressure_bar=pressure, ensemble="NPT" if pressure else "NVT",
                                             dG_kj_mol=8, dG_error_kj_mol=0.3, charge_correction={"method": correction}, **kwargs))


@pytest.mark.parametrize("left,right", [(None, 1.0), (1.0, None), (0, None), (1, 1), (1, 2)])
def test_ddg_compares_ensembles(tmp_path, left, right):
    result = estimate_ddg(_mutation_leg(tmp_path / "a", left), _mutation_leg(tmp_path / "b", right),
                          output_file=str(tmp_path / "ddg.json"))
    if (left or None) == (right or None):
        assert result["success"], result
    else:
        assert result.get("code") == "fep_legs_incompatible", result
        assert not (tmp_path / "ddg.json").exists()


def test_abfe_compares_ensembles(tmp_path):
    complex_leg = test_abfe._leg_file(tmp_path, "complex", "complex", 6.0, boresch=test_abfe._restraint().to_json())
    solvent_leg = test_abfe._leg_file(tmp_path, "solvent", "solvent", 5.0)
    for leg, p in [(complex_leg, None), (solvent_leg, 1.0)]:
        _write(Path(leg), {**json.loads(Path(leg).read_text()), "pressure_bar": p, "ensemble": "NPT" if p else "NVT"})
    result = estimate_binding_dg(complex=complex_leg, solvent=solvent_leg, output_file=str(tmp_path / "dg.json"))
    assert result.get("code") == "abfe_legs_incompatible", result


@pytest.mark.parametrize("sidecar", ["explicit", "adjacent", "both"])
@pytest.mark.parametrize("change", ["charge_correction", "dummy_signature", "mutation", None])
def test_ddg_reconciles_report_and_manifests(tmp_path, sidecar, change):
    files = []
    for name in ("a", "b"):
        directory = tmp_path / name
        manifest = {"charge_correction": "none", "dummy_signature": "sig", "mutation": {"label": "A:S2K"}}
        extra = {}
        if sidecar in ("explicit", "both"):
            extra["hybrid_manifest_file"] = str(directory / "explicit.json")
        correction = "coalchemical_ion" if name == "a" and change == "charge_correction" else "none"
        files.append(_mutation_leg(directory, None, correction, dummy_signature="sig", **extra))
        if sidecar == "both":
            _write(directory / "explicit.json", {**manifest, "charge_correction": correction})
        if name == "a":
            if change == "mutation":
                manifest["mutation"]["label"] = "A:S2L"
            if change == "dummy_signature":
                manifest["dummy_signature"] = "other"
        _write(directory / ("explicit.json" if sidecar == "explicit" else "hybrid_manifest.json"), manifest)
    result = estimate_ddg(*files, output_file=str(tmp_path / "ddg.json"))
    if change:
        assert result.get("code") == "fep_legs_incompatible", result
    else:
        assert result["success"], result


@pytest.mark.slow
@pytest.mark.parametrize("change", ["mutation", "charge_correction", "segment"])
def test_changed_inputs_cannot_relabel_samples(periodic_leg, change):
    common, states = periodic_leg
    manifest = Path(common["system_xml_file"]).with_name("hybrid_manifest.json")
    metadata = dict(mutation={"label": "A:L2A"}, charge_correction="none")
    if change == "mutation":
        _write(manifest, {**metadata, "mutation": {"label": "A:L2S"}})
        result = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_from=states[0])
        assert result.get("code") == "fep_hybrid_topology_required", result
        return
    _write(manifest, metadata)
    first = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_from=states[0])
    assert first["success"], first
    index = Path(first["fep_windows"])
    if change == "charge_correction":
        _write(manifest, {**metadata, "charge_correction": "coalchemical_ion"})
    else:
        second = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_from=states[2])
        assert second["success"], second
        data = json.loads(index.read_text())
        data["windows"]["0"]["segments"].append({"energies_file": second["windows"][0]["energies_file"]})
        _write(index, data)
    with pytest.raises(FepAnalysisError) as exc:
        collect_windows([str(index)])
    assert exc.value.code == "fep_windows_incompatible"


@pytest.mark.parametrize("left,right,compatible", [
    ({"water_model": "tip3p"}, {}, False),
    ({"solvent_type": "vacuum"}, {}, False),
    ({"solvent_type": "vacuum"}, {"solvent_type": "explicit"}, False),
    ({"is_periodic": True}, {"is_periodic": False}, False),
    ({"water_model": "tip3p"}, {"water_model": "tip3p"}, True),
    ({"solvent_type": "vacuum"}, {"solvent_type": "vacuum"}, True),
])
def test_ddg_requires_matching_solvent_evidence(tmp_path, left, right, compatible):
    paths = [_mutation_leg(tmp_path / name, None, leg_identity=identity)
             for name, identity in (("a", left), ("b", right))]
    result = estimate_ddg(*paths, output_file=str(tmp_path / "ddg.json"))
    assert result["success"] is compatible, result
    if not compatible:
        assert result["code"] == "fep_legs_incompatible"
        assert not (tmp_path / "ddg.json").exists()


@pytest.mark.parametrize("leg", ["complex", "solvent"])
def test_binding_rejects_old_extra_restraint_reports(tmp_path, leg):
    paths = dict(complex=test_abfe._leg_file(tmp_path, "complex", "complex", 6, boresch=test_abfe._restraint().to_json()),
                 solvent=test_abfe._leg_file(tmp_path, "solvent", "solvent", 5))
    report = Path(paths[leg])
    _write(report, {**json.loads(report.read_text()), "restraint": {"selection": "heavy", "count": 20}})
    result = estimate_binding_dg(**paths, output_file=str(tmp_path / "dg.json"))
    assert result.get("code") == "abfe_legs_incompatible", result
    assert "restraint" in result["message"]
    assert not (tmp_path / "dg.json").exists()


@pytest.mark.slow
def test_abfe_rejects_positional_restraint_before_sampling(complex_job):
    from mdclaw._node import read_node

    job, node, _, _ = complex_job
    result = run_fep(**_RUN, job_dir=job, node_id=node, pressure_bar=0, restraint_atoms="heavy")
    assert result.get("code") == "invalid_parameter_value", result
    assert "restraint" in result["next_action"]
    assert read_node(job, node)["status"] == "pending"
    assert not (Path(job) / "nodes" / node / "artifacts" / "fep_windows.json").exists()


@pytest.mark.slow
@pytest.mark.parametrize("hmr", [True, False])
@pytest.mark.parametrize("dag", [True, False])
def test_hmr_defaults_follow_system_and_build_at_every_start(tmp_path, complex_job, hmr, dag):
    import openmm

    from mdclaw._node import create_node, read_node

    job, node, directory, _ = complex_job
    system_file = directory / "system.xml"
    system = openmm.XmlSerializer.deserialize(system_file.read_text())
    system.setParticleMass(system.getNumParticles() - 1, 4.0 if hmr else 1.008)
    system_file.write_text(openmm.XmlSerializer.serialize(system))
    manifest = directory / "hybrid_manifest.json"
    _write(manifest, {**json.loads(manifest.read_text()), "hmr": hmr})
    run = {k: v for k, v in _RUN.items() if k not in ("hmr", "timestep_fs")}
    kwargs = dict(job_dir=job, node_id=node) if dag else dict(
        system_xml_file=str(system_file), topology_pdb_file=str(directory / "topology.pdb"),
        fep_protocol_file=str(directory / "fep_protocol.json"), output_dir=str(tmp_path / "out"))
    for attempt in range(2):
        result = run_fep(**run, **kwargs, pressure_bar=0, lambda_indices="0")
        assert result["success"], result
        index = json.loads(Path(result["fep_windows"]).read_text())
        assert index["hmr"] == index["leg_identity"]["hmr"] == hmr
        assert result["timestep_fs"] == index["timestep_fs"] == (4 if hmr else 2)
        if dag:
            assert read_node(job, kwargs["node_id"])["metadata"]["hmr"] is hmr
        if not attempt:
            if dag:
                kwargs["node_id"] = create_node(job, "fep", parent_node_ids=[node])["node_id"]
            else:
                kwargs["restart_windows_file"] = result["fep_windows"]


@pytest.mark.slow
@pytest.mark.parametrize("conflict", ["manifest", "request", None])
def test_hmr_verified_against_solute_masses(tmp_path, conflict):
    topo = test_fep.TestVacuumPipeline._hybrid_triple(tmp_path)
    if conflict:
        _write(topo / "hybrid_manifest.json", {"hmr": conflict == "manifest"})
    run = {k: v for k, v in _RUN.items() if k not in ("hmr", "timestep_fs")}
    result = run_fep(**run, system_xml_file=str(topo / "system.xml"), topology_pdb_file=str(topo / "topology.pdb"),
                     fep_protocol_file=str(topo / "fep_protocol.json"), output_dir=str(tmp_path / "out"),
                     pressure_bar=0, lambda_indices="0", hmr=True if conflict == "request" else None)
    if conflict:
        assert result.get("code") == "modern_system_hmr_mismatch", result
        assert not (tmp_path / "out").exists()
    else:
        assert result["success"] and result["hmr"] is False and result["timestep_fs"] == 2
        identity = collect_windows([result["fep_windows"]])["identity"]
        assert identity["is_periodic"] is False and identity["hmr"] is False


@pytest.mark.slow
@pytest.mark.parametrize("periodic,missing", [(False, False), (True, False), (False, True)])
def test_legacy_nvt_extension_can_still_be_collected(tmp_path, periodic_leg, periodic, missing):
    common, states = periodic_leg
    if not periodic:
        import openmm

        system_file = Path(common["system_xml_file"])
        system = openmm.XmlSerializer.deserialize(system_file.read_text())
        for force in system.getForces():
            if isinstance(force, (openmm.NonbondedForce, openmm.CustomNonbondedForce)):
                force.setNonbondedMethod(force.NoCutoff)
        system_file.write_text(openmm.XmlSerializer.serialize(system))
    first = run_fep(**common, pressure_bar=0, lambda_indices="0")
    assert first["success"], first
    index = Path(first["fep_windows"])
    data = json.loads(index.read_text())
    data.pop("fixed_box_nm", None)
    identity = data.pop("leg_identity", None)
    if missing:
        # A stored digest proves the index names the same System but
        # cannot describe its periodicity without the original XML.
        data["leg_identity"] = {"system_sha256": identity["system_sha256"]}
        data.pop("system_xml_file")
    record = data["windows"]["0"]
    record.pop("fixed_box_nm", None)
    # The old writer predated both the archive and restart content digests.
    for item in (record, *record["segments"]):
        item.pop("energies_sha256", None)
        item.pop("state_sha256", None)
    path = index.parent / record["energies_file"]
    with np.load(path) as archive:
        samples = archive["u_kn"]
    # Old runs recorded the OpenMM State's vectors even for nonperiodic
    # Systems. Both examples deliberately use the same 27 nm^3 volume.
    np.savez(path, u_kn=samples, volume_nm3=np.full(samples.shape[1], 27.0))
    _write(index, data)
    second = run_fep(**common, pressure_bar=0, lambda_indices="0", restart_windows_file=str(index))
    if missing:
        assert second.get("code") == "fep_windows_incompatible", second
    else:
        assert second["success"], second
        collected = collect_windows([str(index), second["fep_windows"]])
        assert len(collected["windows"][0]) == 2
        assert collected["identity"]["is_periodic"] is periodic
