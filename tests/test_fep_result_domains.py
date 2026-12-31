"""Only physical finite inputs can enter a free-energy cycle."""

import json
import math
from pathlib import Path

import pytest

from mdclaw.fep.abfe import _parse_lambdas, _protocol, abfe_windows, estimate_binding_dg
from mdclaw.fep.analysis import estimate_ddg
from mdclaw.fep.identity import FepRunError, leg_identity
from mdclaw.fep.protocol import ProtocolError
from tests.test_abfe import _leg_file, _restraint


@pytest.mark.parametrize("bad", [
    {"dG_kj_mol": math.nan}, {"dG_kj_mol": True}, {"dG_kj_mol": "2"},
    {"dG_error_kj_mol": None}, {"dG_error_kj_mol": -1}, {"dG_error_kj_mol": math.inf},
    {"temperature_kelvin": 0}, {"temperature_kelvin": math.nan},
])
@pytest.mark.parametrize("binding", [False, True])
def test_cycle_rejects_invalid_leg_before_output(tmp_path, bad, binding):
    left = _leg_file(tmp_path, "complex", "complex", 6, boresch=_restraint().to_json())
    right = _leg_file(tmp_path, "solvent", "solvent", 5)

    path = Path(right)
    path.write_text(json.dumps({**json.loads(path.read_text()), **bad}))
    out = tmp_path / "cycle.json"
    compare = estimate_binding_dg if binding else estimate_ddg
    result = compare(left, right, output_file=str(out))
    assert result.get("code") == "fep_result_invalid" and result["next_action"], result
    assert not out.exists()


@pytest.mark.parametrize("bad", [
    {"ligand_atoms": []}, {"ligand_atoms": [0, 3, 4]}, {"ligand_atoms": [3, 4, 5.5]},
    {"theta_a0_rad": 0}, {"theta_b0_rad": math.pi}, {"phi_b0_rad": math.nan},
    {"k_distance_kj_mol_nm2": 0}, {"k_angle_kj_mol_rad2": -1}, {"r0_nm": math.nan},
    {"r0_nm": 1e-300}, {"r0_nm": True},
])
def test_boresch_geometry_is_checked_before_the_correction(tmp_path, bad):
    left = _leg_file(tmp_path, "complex", "complex", 6, boresch={**_restraint().to_json(), **bad})
    right = _leg_file(tmp_path, "solvent", "solvent", 5)
    out = tmp_path / "cycle.json"
    result = estimate_binding_dg(left, right, output_file=str(out))
    assert result.get("code") == "abfe_legs_invalid" and result["next_action"], result
    assert not out.exists()


@pytest.mark.parametrize("start,end", [(0, 1), (1, 0)])
def test_abfe_canonical_endpoints_before_protocol_hashing(start, end):
    near = [math.nextafter(start, end), math.nextafter(end, start)]
    assert _parse_lambdas(near, (), "schedule", start=start, end=end) == [start, end]
    for bad in ([start, 0.999999], [start, math.nan], [start, 1.0000000001]):
        with pytest.raises(ProtocolError):
            _parse_lambdas(bad, (), "schedule", start=start, end=end)


@pytest.mark.parametrize("end,ok", [(1, True), (0.9999999999999999, True), (0.999999, False)])
def test_reader_accepts_old_abfe_roundoff_only(end, ok):
    windows, phases = abfe_windows([1, 0], [1, 0], [1e-11, end])
    protocol = _protocol({"residue_name": "LIG"}, "complex", windows, phases, 0.5, {})
    if ok:
        leg_identity({}, protocol)
        assert windows[-1]["parameters"]["fep_restraint"] == end
    else:
        with pytest.raises(FepRunError, match="endpoints"):
            leg_identity({}, protocol)
