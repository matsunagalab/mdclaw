"""Actual OpenMM samples, restarts and their portable identity."""

import json
import shutil
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.analysis import FepAnalysisError, collect_windows
from mdclaw.fep.run import run_fep
from tests.test_fep import TestVacuumPipeline as _Vacuum

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def sampled_leg(tmp_path_factory):
    base = tmp_path_factory.mktemp("sampled")
    topo = _Vacuum._hybrid_triple(base)
    (topo / "hybrid_manifest.json").write_text(json.dumps({"hmr": False}))
    args = dict(system_xml_file=str(topo / "system.xml"), topology_pdb_file=str(topo / "topology.pdb"),
                fep_protocol_file=str(topo / "fep_protocol.json"), platform="Reference",
                sampling_time_ns=0.00005, sample_interval_ps=0.005, pressure_bar=0,
                equilibration_time_ns=0, timestep_fs=2, random_seed=3)
    first = run_fep(**args, output_dir=str(base))
    assert first["success"], first
    return args, Path(first["fep_windows"])


@pytest.fixture
def moved(sampled_leg, tmp_path):
    args, path = sampled_leg
    shutil.copytree(path.parent.parent, tmp_path / "copy")
    return args, tmp_path / "copy" / path.parent.name / path.name


def _as_legacy(path):
    """Emulate the original schema-2 writer before content bindings."""
    data = json.loads(path.read_text())
    data.pop("leg_identity")
    for record in data["windows"].values():
        archive = path.parent / record["energies_file"]
        with np.load(archive) as energies:
            arrays = {name: energies[name] for name in ("u_kn", "volume_nm3", "lambda_index", "time_ps", "potential_kj_mol")}
        np.savez(archive, **arrays)
        for seg in record["segments"]:
            seg.pop("energies_sha256", None)
            seg.pop("state_sha256", None)
    return data


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("damage", ["foreign", "state", "hot", "no_temperature", "lambda", "short_volume", None])
def test_each_window_must_match_its_samples_and_state(moved, tmp_path, legacy, damage):
    args, path = moved
    data = _as_legacy(path) if legacy else json.loads(path.read_text())
    record = data["windows"]["0"]
    if damage == "state":
        shutil.copyfile(path.parent / data["windows"]["2"]["state_file"], path.parent / record["state_file"])
    if damage in ("foreign", "short_volume"):
        file = path.parent / record["energies_file"]
        with np.load(file) as energies:
            arrays = dict(energies)
        if damage == "foreign":
            # Internally consistent archive from a trajectory with different potential energies.
            arrays["potential_kj_mol"] += 1
            arrays["u_kn"] += 1 / (0.008314462618 * 300)
        else:
            arrays["volume_nm3"] = np.zeros(1)
        np.savez(file, **arrays)
    if damage == "hot":
        data["temperature_kelvin"] = 600
    if damage == "no_temperature":
        del data["temperature_kelvin"]
    if damage == "lambda":
        record["parameters"] = data["windows"]["2"]["parameters"]
    path.write_text(json.dumps(data))
    out = tmp_path / "out"
    result = run_fep(**args, restart_windows_file=str(path), lambda_indices="0", output_dir=str(out))
    if damage:
        assert result.get("code") == "fep_windows_incompatible", result
        assert not out.exists()
        with pytest.raises(FepAnalysisError):
            collect_windows([str(path)])
    else:
        assert result["success"], result
        assert len(collect_windows([result["fep_windows"]])["windows"][0]) == 2


@pytest.mark.parametrize("change", [None, "unknown", "unsafe", "misreported", "modern"])
def test_old_hmr_default_uses_mass_and_timestep_evidence_only(moved, change):
    _, path = moved
    data = json.loads(path.read_text()) if change == "modern" else _as_legacy(path)
    data["hmr"] = True
    if change == "unknown":
        data.pop("topology_pdb_file")
    if change == "unsafe":
        data["windows"]["0"]["timestep_fs"] = 4.0
    if change == "misreported":
        data["windows"]["0"]["steps"] //= 2
    original = json.dumps(data)
    path.write_text(original)
    if change:
        with pytest.raises(FepAnalysisError):
            collect_windows([str(path)])
    else:
        collected = collect_windows([str(path)])
        assert collected["identity"]["hmr"] is False
        assert any("HMR" in w for w in collected["warnings"])
    assert path.read_text() == original


def test_nonintegral_interval_reports_executed_duration_and_chain_total(moved, tmp_path):
    from openmm import XmlSerializer, unit

    args, path = moved
    ext = run_fep(**args, restart_windows_file=str(path), lambda_indices="0", output_dir=str(tmp_path / "out"))
    assert ext["success"], ext
    idx = json.loads(Path(ext["fep_windows"]).read_text())
    record = idx["windows"]["0"]
    state = XmlSerializer.deserialize(Path(ext["windows"][0]["state_file"]).read_text())
    actual_ns = state.getTime().value_in_unit(unit.nanosecond)
    assert record["steps"] == 20
    assert record["sampling_time_ns"] == pytest.approx(actual_ns)
    assert record["sample_interval_ps"] == pytest.approx(0.004)
    assert record["requested_sample_interval_ps"] == pytest.approx(0.005)
    assert record["total_sampling_time_ns"] == pytest.approx(2 * actual_ns)
    assert any("interval" in w for w in ext["warnings"])


def test_nonlatest_legacy_archive_uses_its_own_window_record(moved, tmp_path):
    args, path = moved
    path.write_text(json.dumps(_as_legacy(path)))
    ext = run_fep(**args, lambda_indices="0", restart_windows_file=str(path), output_dir=str(tmp_path / "ext"))
    assert ext["success"], ext
    file = path.parent / "window_00" / "energies.npz"
    with np.load(file) as energies:
        arrays = dict(energies)
    arrays["potential_kj_mol"] += 1
    arrays["u_kn"] += 1 / (0.008314462618 * 300)
    np.savez(file, **arrays)
    with pytest.raises(FepAnalysisError):
        collect_windows([ext["fep_windows"]])


@pytest.mark.parametrize("damage", ["state", "npz", "restraint", "unbound"])
def test_new_binding_checks_content_even_for_same_lambda_and_mean(moved, damage):
    _, path = moved
    data = json.loads(path.read_text())
    record = data["windows"]["0"]
    if damage == "state":
        state = path.parent / record["state_file"]
        state.write_text(state.read_text() + "\n")
    elif damage == "npz":
        archive = path.parent / record["energies_file"]
        with np.load(archive) as energies:
            values = dict(energies)
        values["u_kn"][1, 0] += 1.0
        np.savez(archive, **values)
    elif damage == "restraint":
        data["restraint"] = {"selection": "heavy", "force_constant": 1., "targets_sha256": "different"}
    else:
        for key in ("energies_sha256", "state_sha256"):
            record["segments"][0].pop(key, None)
    path.write_text(json.dumps(data))
    with pytest.raises(FepAnalysisError):
        collect_windows([str(path)])


@pytest.mark.parametrize("change", ["temperature", "schedule"])
def test_extension_never_relabels_the_parent_to_a_nearby_setting(moved, tmp_path, change):
    args, path = moved
    settings = dict(args)
    if change == "temperature":
        settings["temperature_kelvin"] = 300.0000001
    else:
        protocol = json.loads(Path(args["fep_protocol_file"]).read_text())
        protocol["windows"][1]["lambda"] += 1e-10
        target = tmp_path / "near.json"
        target.write_text(json.dumps(protocol))
        settings["fep_protocol_file"] = str(target)
    out = tmp_path / "child"
    result = run_fep(**settings, restart_windows_file=str(path), lambda_indices="0", output_dir=str(out))
    assert result.get("code") == "fep_windows_incompatible", result
    assert not out.exists()
