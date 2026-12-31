"""Pooling, time and uncertainty must survive copying or replaying a leg."""

import json
import math
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.abfe import estimate_binding_dg
from mdclaw.fep.analysis import FepAnalysisError, collect_windows, estimate_ddg
from mdclaw.fep.run import run_fep
from tests.test_abfe import _leg_file, _restraint
from tests import test_fep_sample_provenance as provenance

sampled_leg = provenance.sampled_leg
moved = provenance.moved


@pytest.mark.slow
def test_archived_copies_count_once_and_distinct_replicas_still_pool(moved, sampled_leg, tmp_path):
    args, copy = moved
    _, original = sampled_leg
    other = run_fep(**{**args, "random_seed": 13}, output_dir=str(tmp_path / "replica"))
    assert other["success"], other
    pooled = collect_windows([str(original), str(copy), other["fep_windows"]])
    assert [len(window) for window in pooled["windows"].values()] == [2, 2, 2]
    assert any("counted once" in w for w in pooled["warnings"])


@pytest.mark.slow
@pytest.mark.parametrize("scope,field", [
    ("segment", "sampling_time_ns"), ("segment", "equilibration_time_ns"),
    ("record", "sample_interval_ps"), ("record", "sampling_time_ns"), ("record", "total_sampling_time_ns"),
])
def test_index_timing_is_verified_against_bound_times(moved, scope, field):
    _, index = moved
    data = json.loads(index.read_text())
    record = data["windows"]["0"]
    (record if scope == "record" else record["segments"][0])[field] = 10.
    index.write_text(json.dumps(data))
    with pytest.raises(FepAnalysisError):
        collect_windows([str(index)])


@pytest.mark.slow
@pytest.mark.parametrize("evidence", ["complete", "no_times", "nonuniform"])
def test_legacy_sampling_duration_is_recovered_only_when_verifiable(moved, tmp_path, evidence):
    args, index = moved
    data = provenance._as_legacy(index)
    record = data["windows"]["0"]
    record.update(sample_interval_ps=0.005, sampling_time_ns=0.00005, total_sampling_time_ns=0.00005)
    record["segments"][0]["sampling_time_ns"] = 0.00005
    index.write_text(json.dumps(data))
    path = index.parent / record["energies_file"]
    if evidence != "complete":
        with np.load(path) as archive:
            values = dict(archive)
        if evidence == "no_times":
            values.pop("time_ps")
        else:
            values["time_ps"][2] += 0.001
        np.savez(path, **values)
    before = index.read_bytes()
    child = run_fep(**args, lambda_indices="0", restart_windows_file=str(index), output_dir=str(tmp_path / "new"))
    if evidence == "nonuniform":
        assert child.get("code") == "fep_windows_incompatible"
        return
    assert child["success"], child
    total = json.loads(Path(child["fep_windows"]).read_text())["windows"]["0"]["total_sampling_time_ns"]
    if evidence == "complete":
        assert total == pytest.approx(0.00008)
    else:
        assert total is None
    assert index.read_bytes() == before
    collect_windows([child["fep_windows"]])


@pytest.mark.parametrize("binding", [True, False])
@pytest.mark.parametrize("evidence", ["kcal", "missing", "contradiction", "legacy", "invalid"])
def test_missing_error_is_never_zero_by_default(tmp_path, binding, evidence):
    if binding:
        left = _leg_file(tmp_path, "complex", "complex", 6, boresch=_restraint().to_json())
        right = _leg_file(tmp_path, "solvent", "solvent", 5)
    else:
        left, right = [str(tmp_path / name) for name in ("folded", "unfolded")]
        for path in (left, right):
            Path(path).write_text(json.dumps({"dG_kj_mol": 5, "dG_error_kj_mol": 0.5}))
    path = Path(left)
    data = json.loads(path.read_text())
    data.pop("dG_error_kj_mol")
    if evidence != "legacy":
        data["schema_version"] = 1
    if evidence in ("kcal", "contradiction", "invalid"):
        data["dG_error_kcal_mol"] = 1.0 if evidence != "invalid" else -1.0
    if evidence == "contradiction":
        data["dG_error_kj_mol"] = 0.5
    path.write_text(json.dumps(data))
    compare = estimate_binding_dg if binding else estimate_ddg
    out = tmp_path / "cycle.json"
    result = compare(left, right, output_file=str(out))
    if evidence in ("missing", "contradiction", "invalid"):
        assert result.get("code") == "fep_result_invalid" and not out.exists(), result
    else:
        assert result["success"], result
        prefix = "dG_bind" if binding else "ddG"
        error = result[f"{prefix}_error_kj_mol"]
        if evidence == "legacy":
            assert error is None and result[f"{prefix}_error_kcal_mol"] is None
            assert any("uncertainty" in w for w in result["warnings"])
        else:
            assert error == pytest.approx(math.hypot(4.184, 0.5))
