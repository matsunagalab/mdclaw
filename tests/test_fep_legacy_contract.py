"""Cross-generation sampling clocks, protocol endpoints and cycle inputs."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.abfe import _parse_lambdas, _protocol, abfe_windows, estimate_binding_dg
from mdclaw.fep.analysis import FepAnalysisError, analyze_fep, collect_windows, estimate_ddg
from mdclaw.fep.boresch import standard_state_restraint_free_energy
from mdclaw.fep.identity import FepRunError, leg_identity
from mdclaw.fep.protocol import windows_from_schedule
from mdclaw.fep.run import run_fep
from mdclaw.fep.samples import _resolve_clock, sampling_total
from tests import test_fep_sample_provenance as provenance
from tests.test_abfe import _leg_file, _restraint
from tests.test_fep import _harmonic_windows

sampled_leg = provenance.sampled_leg
moved = provenance.moved


@pytest.mark.parametrize("requested", [0.000034, 0.000035])
@pytest.mark.parametrize("interval,steps,times", [
    (0.002, 18, [0.036]), (0.004, 19, [0.038]),
    (0.002, 19, [0.036, 0.038]), (0.004, 21, [0.038, 0.042]),
])
def test_schema2_clock_round_trip(requested, interval, steps, times):
    # Timing fields from 9e7249e0. Both requests executed 17 discarded steps.
    segment = dict(equilibration_time_ns=requested, n_samples=len(times),
                   sampling_time_ns=len(times) * interval / 1000)
    window = dict(segment, timestep_fs=2., steps=steps, sample_interval_ps=interval)
    for _ in range(2):  # reread as an inherited segment after extension
        _resolve_clock(segment, window.copy(), np.array(times), "legacy")
        assert segment["equilibration_time_ns"] == pytest.approx(0.000034)
        assert sampling_total([segment, {"sampling_time_ns": 0.000008}]) == pytest.approx(
            (0.008 + len(times) * interval) / 1000)


@pytest.mark.parametrize("change", [
    {"steps": 20}, {"timestep_fs": 1.}, {"sample_interval_ps": 0.002},
    {"equilibration_time_ns": 0.000032}, {"n_samples": 2},
])
def test_single_legacy_sample_rejects_contradictory_evidence(change):
    segment = dict(equilibration_time_ns=0.000034, n_samples=1, sampling_time_ns=0.000004)
    window = dict(segment, timestep_fs=2., steps=19, sample_interval_ps=0.004)
    with pytest.raises(FepRunError):
        _resolve_clock(segment, {**window, **change}, np.array([0.038]), "legacy")


@pytest.mark.parametrize("missing", ["steps", "timestep_fs", "sample_interval_ps"])
def test_incomplete_single_legacy_clock_keeps_total_unknown(missing):
    segment = dict(equilibration_time_ns=0.000034, n_samples=1, sampling_time_ns=0.000004)
    window = dict(segment, timestep_fs=2., steps=19, sample_interval_ps=0.004)
    del window[missing]
    _resolve_clock(segment, window, np.array([0.038]), "legacy")
    assert sampling_total([segment]) is None


@pytest.mark.slow
@pytest.mark.parametrize("field", ["equilibration_steps", "sample_interval_steps", "steps", "timestep_fs"])
def test_new_segments_retain_executed_step_counts(moved, field):
    _, path = moved
    data = json.loads(path.read_text())
    record = data["windows"]["0"]
    segment = record["segments"][0]
    for key, expected in dict(equilibration_steps=0, sample_interval_steps=2, steps=20, timestep_fs=2.).items():
        assert segment[key] == record[key] == expected
    segment[field] += 1
    path.write_text(json.dumps(data))
    with pytest.raises(FepAnalysisError):
        collect_windows([str(path)])


@pytest.mark.parametrize("damage", ["first", "last", "all", "both", "declaration", "scalar", "order", None])
def test_legacy_mutation_checks_endpoints_before_sampling_and_pooling(tmp_path, damage):
    paths, path, _ = _harmonic_windows(tmp_path)
    protocol = json.loads(path.read_text())
    windows = protocol["windows"]
    # Custom interior values are part of the historical protocol.
    windows[1]["parameters"]["fep_core"] = 0.11
    if damage == "first":
        windows[0]["parameters"] = protocol["state_b"]
    if damage in ("last", "both", "all"):
        for window in windows[1:] if damage == "all" else windows[-1:]:
            window["parameters"] = protocol["state_a"]
    if damage in ("declaration", "both"):
        protocol["state_b"] = protocol["state_a"]
    if damage == "scalar":
        windows[-1]["lambda"] = 0.99
    if damage == "order":
        windows[2]["lambda"] = windows[1]["lambda"]
    path.write_text(json.dumps(protocol))
    if not damage:
        assert collect_windows(paths)["protocol"]["windows"] == windows
        return
    for parent in (None, str(paths[0])):
        result = run_fep(system_xml_file=str(tmp_path / "unused.xml"), topology_pdb_file=str(tmp_path / "unused.pdb"),
                         fep_protocol_file=str(path), restart_windows_file=parent, platform="Reference",
                         output_dir=str(tmp_path / "out"))
        assert result.get("code") == "fep_protocol_invalid" and result["next_action"], result
    with pytest.raises(FepAnalysisError):
        collect_windows(paths)
    assert not (tmp_path / "out").exists()


def test_small_endpoint_offsets_cannot_be_amplified_by_phase_ramps():
    windows = windows_from_schedule([1e-10, 0.5, 1 - 1e-10], phase_bounds=[0.001, 0.999])
    assert windows == windows_from_schedule([0., 0.5, 1.], phase_bounds=[0.001, 0.999])


def test_legacy_abfe_reanalysis_never_invents_a_temperature(tmp_path):
    paths, path, _ = _harmonic_windows(tmp_path, n_states=3)
    schedule = {"elec_lambdas": [1, 0], "sterics_lambdas": [1, 0]}
    protocol = _protocol({"residue_name": "LIG"}, "solvent", *abfe_windows([1, 0], [1, 0]), 0.5, schedule)
    path.write_text(json.dumps(protocol))
    index = json.loads(paths[0].read_text())
    del index["temperature_kelvin"]
    paths[0].write_text(json.dumps(index))
    out = tmp_path / "out"
    result = analyze_fep(fep_windows_files=[str(paths[0])], output_dir=str(out))
    assert result.get("code") == "fep_windows_incompatible" and result["next_action"], result
    assert "temperature" in result["message"] and not out.exists()
    with pytest.raises(FepAnalysisError):
        collect_windows(paths)


def _binding_leg(tmp_path, leg, *, schedule=(1., 0.5, 0.), temperature=350., field="elec_lambdas", signed=True):
    schedules = {"elec_lambdas": [1., 0.], "sterics_lambdas": [1., 0.], field: list(schedule)}
    extra = {}
    if leg == "complex":
        extra["boresch"] = _restraint().to_json()
        schedules["restraint_lambdas"] = [0., 1.]
    path = Path(_leg_file(tmp_path, leg, leg, 6, schedules=schedules, **extra))
    payload = json.loads(path.read_text())
    ligand = json.loads(Path(payload["hybrid_manifest_file"]).read_text())["ligand"]
    windows, phases = abfe_windows(schedules["elec_lambdas"], schedules["sterics_lambdas"],
                                   schedules.get("restraint_lambdas"))
    protocol = _protocol(ligand, leg, windows, phases, 0.5, schedules)
    proto_path = tmp_path / f"{leg}_protocol.json"
    proto_path.write_text(json.dumps(protocol))
    payload["protocol_file"] = str(proto_path)
    # Invalid old declarations cannot be issued by the current writer.
    if signed:
        payload["leg_identity"] = leg_identity(payload, protocol)
    if temperature is None:
        del payload["temperature_kelvin"]
    else:
        payload["temperature_kelvin"] = temperature
    path.write_text(json.dumps(payload))
    return str(path)


@pytest.mark.parametrize("field", ["elec_lambdas", "sterics_lambdas"])
@pytest.mark.parametrize("left,right", [
    ("old", "new"), ("new", "old"), ("old", "old"), ("new", "new"),
    ("new", "middle"), ("outside", "outside"),
])
def test_compare_endpoints_without_rewriting_legacy_evidence(tmp_path, left, right, field):
    old = [0.9999999999999999, 0.5, 0.]
    variants = {"old": old, "new": _parse_lambdas(old, (), field, start=1., end=0.),
                "middle": [1., 0.50000000001, 0.], "outside": [0.99999, 0.5, 0.]}
    legs = [_binding_leg(tmp_path, leg, schedule=variants[key], field=field, signed=key != "outside")
            for leg, key in [("complex", left), ("solvent", right)]]
    originals = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    out = tmp_path / "binding.json"
    result = estimate_binding_dg(*legs, output_file=str(out))
    if right in ("middle", "outside"):
        assert result.get("code") in ("abfe_legs_invalid", "abfe_legs_incompatible") and not out.exists(), result
    else:
        assert result["success"], result
    assert all(path.read_bytes() == content for path, content in originals.items())


@pytest.mark.parametrize("left,right", [(350, None), (None, 350), (None, None), (300, 350), (350, 350)])
def test_abfe_needs_observed_matching_temperatures(tmp_path, left, right):
    out = tmp_path / "binding.json"
    result = estimate_binding_dg(_binding_leg(tmp_path, "complex", temperature=left),
                                 _binding_leg(tmp_path, "solvent", temperature=right), output_file=str(out))
    if left == right == 350:
        assert result["dG_bind_kj_mol"] == pytest.approx(standard_state_restraint_free_energy(_restraint(), 350))
    else:
        assert result.get("code") == "abfe_legs_incompatible" and not out.exists(), result
        assert "analyze_fep" in result["next_action"] and "temperature" in result["message"]


@pytest.mark.parametrize("binding", [True, False])
@pytest.mark.parametrize("kcal", ["absent", -1., 100., float("inf"), True])
def test_reconcile_signed_free_energy_before_cycle(tmp_path, binding, kcal):
    if binding:
        paths = [_binding_leg(tmp_path, leg) for leg in ("complex", "solvent")]
    else:
        paths = [str(tmp_path / name) for name in ("folded", "unfolded")]
        for path in paths:
            Path(path).write_text(json.dumps({"dG_kj_mol": 5, "dG_error_kj_mol": 0.5}))
    path = Path(paths[1])
    data = {**json.loads(path.read_text()), "dG_kj_mol": -4.184}
    if kcal != "absent":
        data["dG_kcal_mol"] = kcal
    path.write_text(json.dumps(data))
    out = tmp_path / "cycle.json"
    compare = estimate_binding_dg if binding else estimate_ddg
    result = compare(*paths, output_file=str(out))
    if kcal in ("absent", -1.):
        assert result["success"], result
    else:
        assert result.get("code") == "fep_result_invalid" and result["next_action"] and not out.exists(), result


@pytest.mark.parametrize("leg", ["complex", "solvent"])
def test_declared_phase_must_match_actual_windows(tmp_path, leg):
    paths = {kind: _binding_leg(tmp_path, kind) for kind in ("complex", "solvent")}
    path = Path(paths[leg])
    data = json.loads(path.read_text())
    data.pop("leg_identity")
    path.write_text(json.dumps(data))
    proto = Path(data["protocol_file"])
    protocol = json.loads(proto.read_text())
    protocol["windows"][-3]["parameters"]["fep_elec_old"] = 0.8
    proto.write_text(json.dumps(protocol))
    result = estimate_binding_dg(**paths, output_file=str(tmp_path / "out.json"))
    assert result.get("code") == "abfe_legs_invalid" and result["next_action"]


@pytest.mark.parametrize("field,value", [("protocol_file", 1), ("warnings", 12), ("kT_kj_mol", 2.49)])
def test_bad_result_evidence_returns_error(tmp_path, field, value):
    left, right = [_binding_leg(tmp_path, leg) for leg in ("complex", "solvent")]
    path = Path(left)
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data))
    result = estimate_binding_dg(left, right, output_file=str(tmp_path / "out.json"))
    assert result.get("code") == "fep_result_invalid" and result["next_action"]


@pytest.mark.parametrize("mode", ["conflict", "inherited", "missing_steps", "old_extension"])
def test_legacy_time_evidence_consistent_across_extensions(tmp_path, mode):
    from mdclaw.fep.samples import verify_segment

    original = dict(index=0, n_samples=1, timestep_fs=2., equilibration_time_ns=.000035,
                    sample_interval_ps=.004, sampling_time_ns=.000004, steps=19)
    top = dict(original)
    segment = dict(energies_file=str(tmp_path / "energies.npz"), n_samples=1,
                   equilibration_time_ns=.000035, sampling_time_ns=.000004)
    data = dict(schema_version=2, windows={0: top})
    if mode != "inherited":
        (tmp_path / "window.json").write_text(json.dumps(original))
    if mode == "missing_steps":
        del top["steps"]
    if mode in ("conflict", "old_extension"):
        # Same final time and step count, different splits. The R21 reader
        # rounded the 35 fs request to 36 fs instead of the executed 34 fs.
        eq = .000036 if mode == "old_extension" else .000032
        segment.update(equilibration_time_ns=eq, sampling_time_ns=.000038 - eq)
        top.update(segment, sample_interval_ps=(.000038 - eq) * 1000)

    def verify(latest):
        verify_segment(data, 0, segment, {"time_ps": np.array([.038])}, np.zeros((1, 1)), latest=latest)

    if mode == "conflict":
        with pytest.raises(FepRunError):
            verify(True)
    else:
        verify(True)
        assert segment.get("sampling_time_ns") == pytest.approx(.000004)
        verify(False)
        assert segment.get("sampling_time_ns") == pytest.approx(.000004)
