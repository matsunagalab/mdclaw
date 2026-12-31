"""Temperature evidence and additive MBAR contributions across phase boundaries."""

import json
import math
from itertools import permutations
from pathlib import Path

import pytest

from mdclaw.fep.abfe import _protocol, abfe_windows, estimate_binding_dg
from mdclaw.fep.analysis import analyze_fep, check_legs_compatible, estimate_ddg
from mdclaw.fep.protocol import PHASE_BOUNDS, windows_from_schedule
from tests.test_abfe import _leg_file, _restraint
from tests.test_fep import _harmonic_windows


def _mutation_leg(path, energy, **fields):
    path.write_text(json.dumps(dict(mutation={"label": "A:L99A"}, dG_kj_mol=energy, dG_error_kj_mol=1., **fields)))
    return str(path)


@pytest.mark.parametrize("cycle", ["folding", "binding"])
@pytest.mark.parametrize("left,right", [
    ({"temperature_kelvin": 300}, {"kT_kj_mol": 2.9100619163}),
    ({"temperature_kelvin": 300}, {}),
    ({"temperature_kelvin": 300}, {"temperature_kelvin": 350}),
    ({"kT_kj_mol": 2.4943387854}, {"kT_kj_mol": 2.4943387854}),
    ({"schema_version": 1, "fep_windows_files": ["index.json"]}, {"schema_version": 1}),
    ({"estimator": "MBAR"}, {}),
    ({"n_samples_total": 200}, {}),
])
def test_incomplete_temperature_evidence_never_creates_a_cycle(tmp_path, cycle, left, right):
    paths = [_mutation_leg(tmp_path / str(i), i, **data) for i, data in enumerate((left, right))]
    original = [Path(path).read_bytes() for path in paths]
    out = tmp_path / "result.json"
    for pair in permutations(paths):
        result = estimate_ddg(*pair, cycle=cycle, output_file=str(out))
        assert result.get("code") == "fep_legs_incompatible", result
        assert "temperature_kelvin" in result["message"] and "analyze_fep" in result["next_action"]
        assert not out.exists()
    assert [Path(path).read_bytes() for path in paths] == original


@pytest.mark.parametrize("binding", [False, True])
@pytest.mark.parametrize("kt", [True, None, 0., math.nan, math.inf, "2.49", 2.9100619163])
def test_invalid_or_inconsistent_thermal_energy_refused_before_output(tmp_path, binding, kt):
    if binding:
        compare = estimate_binding_dg
        paths = [_leg_file(tmp_path, "c", "complex", 6, boresch=_restraint().to_json()),
                 _leg_file(tmp_path, "s", "solvent", 5)]
    else:
        compare = estimate_ddg
        paths = [_mutation_leg(tmp_path / str(i), i, temperature_kelvin=300.) for i in range(2)]
    out = tmp_path / "result.json"
    for name in paths:
        path = Path(name)
        old = path.read_bytes()
        path.write_text(json.dumps({**json.loads(old), "kT_kj_mol": kt}))
        result = compare(*paths, output_file=str(out))
        assert result.get("code") == "fep_result_invalid" and result["next_action"], result
        assert "kT" in result["message"] and not out.exists()
        path.write_bytes(old)


@pytest.mark.parametrize("metadata", [{}, {"schema_version": 1}])
def test_partial_manifest_checks_and_legacy_results_are_distinct(tmp_path, metadata):
    for left, right in permutations(({}, {"temperature_kelvin": 300})):
        mismatches, warnings = check_legs_compatible(left, right)
        assert not mismatches and not any("temperature" in w for w in warnings)
    paths = [_mutation_leg(tmp_path / str(i), i, **metadata) for i in range(2)]
    result = estimate_ddg(*paths, output_file=str(tmp_path / "result.json"))
    assert result["success"], result
    assert any("temperature_kelvin" in w and "legacy" in w.lower() for w in result["warnings"])
    assert json.loads(Path(result["ddg_file"]).read_text())["warnings"] == result["warnings"]


def test_direct_leg_check_also_validates_thermal_evidence():
    left = dict(dG_kj_mol=1., temperature_kelvin=300)
    right = dict(left, kT_kj_mol=2.9100619163)
    for pair in permutations((left, right)):
        assert any("kT" in mismatch for mismatch in check_legs_compatible(*pair)[0])


def test_legacy_temperature_with_optional_rounded_kt_preserves_signed_difference(tmp_path):
    left = _mutation_leg(tmp_path / "a", 3., temperature_kelvin=300, kT_kj_mol=2.494339)
    right = _mutation_leg(tmp_path / "b", -1., temperature_kelvin=300.0000001)
    for pair, expected in [((left, right), 4.), ((right, left), -4.)]:
        result = estimate_ddg(*pair, output_file=str(tmp_path / f"{expected}.json"))
        assert result["ddG_kj_mol"] == expected
        assert not any("temperature" in w for w in result["warnings"])


@pytest.mark.parametrize("axis,bounds,mixed", [
    (None, PHASE_BOUNDS, [1, 5]),  # eight evenly spaced windows
    (None, PHASE_BOUNDS, []),      # nine evenly spaced windows
    ([0., .05, .18, .22, .57, .81, 1.], (.2, .8), [2, 4]),
    ([0., .1, .9, 1.], (.2, .8), [1]),  # one edge crosses two boundaries
    ([0., .5, 1.], (.2, .8), [0, 1]),   # every edge is mixed
    ([0., .25 - 1e-10, .25 + 1e-10, .75, 1.], PHASE_BOUNDS, [1]),
])
def test_every_mbar_edge_counted_once_even_when_parents_reversed(tmp_path, axis, bounds, mixed):
    pytest.importorskip("pymbar")
    n = len(axis) if axis else (8 if mixed else 9)
    files, path, _ = _harmonic_windows(tmp_path, n_states=n, split_nodes=True)
    protocol = json.loads(path.read_text())
    if axis:
        protocol.update(windows=windows_from_schedule(axis, phase_bounds=bounds), phase_bounds=bounds)
        path.write_text(json.dumps(protocol))
    lambdas = [w["lambda"] for w in protocol["windows"]]
    names = ("decharge_old_kj_mol", "sterics_swap_kj_mol", "recharge_new_kj_mol")
    first = None
    for parents in permutations(map(str, files)):
        result = analyze_fep(list(parents), output_dir=str(tmp_path), discard_fraction=0, subsample=False)
        assert result["success"], result
        report = json.loads(Path(result["fep_result"]).read_text())
        phases = result["phases"]
        assert phases == report["phases"]
        if first is not None:
            assert phases == first
        first = phases
        cumulative = report["cumulative_dG_kj_mol"]
        assert math.fsum(v for v in phases.values() if v is not None) == pytest.approx(report["dG_kj_mol"])
        if mixed:
            expected = math.fsum(cumulative[i + 1] - cumulative[i] for i in mixed)
            assert phases["mixed_kj_mol"] == pytest.approx(expected)
            assert any("mixed_kj_mol" in w and all(f"{i}-{i+1}" in w for i in mixed) for w in report["warnings"])
        else:
            assert set(phases) == set(names)
        for key, lo, hi in zip(names, (0., *bounds), (*bounds, 1.)):
            points = [v for x, v in zip(lambdas, cumulative) if lo <= x <= hi]
            if len(points) < 2:
                assert phases[key] is None
            else:
                assert phases[key] == pytest.approx(points[-1] - points[0])


@pytest.mark.parametrize("damage", [None, "overlap", "duplicate", "gap", "missing"])
def test_named_phases_must_partition_the_path(tmp_path, damage):
    pytest.importorskip("pymbar")
    schedules = {"elec_lambdas": [1., 0.], "sterics_lambdas": [1., 0.], "restraint_lambdas": [0., .5, 1.]}
    windows, phases = abfe_windows(*schedules.values())
    files, path, _ = _harmonic_windows(tmp_path, n_states=len(windows))
    protocol = _protocol({"residue_name": "LIG"}, "complex", windows, phases, .5, schedules)
    if damage == "overlap":
        phases[1]["lambda_lo"] = .25
    elif damage == "gap":
        phases[0]["lambda_hi"] = .25
    elif damage == "duplicate":
        phases[1]["name"] = phases[0]["name"]
    elif damage == "missing":
        protocol.pop("phases")
    path.write_text(json.dumps(protocol))
    result = analyze_fep(list(map(str, files)), output_dir=str(tmp_path), subsample=False)
    assert result["success"] and math.isfinite(result["dG_kj_mol"]), result
    if damage:
        assert not result["phases"]
        assert any("phase" in w.lower() and "unavailable" in w.lower() for w in result["warnings"])
    else:
        assert set(result["phases"]) == {"restrain_kj_mol", "decharge_kj_mol", "decouple_sterics_kj_mol"}
        assert math.fsum(result["phases"].values()) == pytest.approx(result["dG_kj_mol"])
