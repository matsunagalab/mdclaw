"""Boresch selection must publish the executed grid and a usable correction."""

import json
import math
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mdclaw.fep import abfe
from mdclaw.fep.boresch import BoreschRestraint, standard_state_restraint_free_energy
from mdclaw.fep.decouple import decouple_ligand
from mdclaw.fep.identity import write_manifest
from tests.test_abfe import _complex_topology, _frames, _restraint
from tests.test_fep_sampling_contract import _state


@pytest.fixture(scope="module")
def parent(tmp_path_factory):
    """A tiny coupled complex with a real restart and ligand bonds."""
    openmm = pytest.importorskip("openmm")
    from openmm import app

    base = tmp_path_factory.mktemp("complex")
    top, ligand = _complex_topology()
    xyz = _frames(0.01)[0]
    system = openmm.System()
    nb, bonds = openmm.NonbondedForce(), openmm.HarmonicBondForce()
    for _ in top.atoms():
        system.addParticle(12.0)
        nb.addParticle(0, 0.08, 0.01)
    for i, j in zip(ligand, ligand[1:]):
        bonds.addBond(i, j, 0.15, 100.0)
    system.addForce(nb)
    system.addForce(bonds)
    with (base / "top.pdb").open("w") as stream:
        app.PDBFile.writeFile(top, xyz, stream)
    built, report = decouple_ligand(system, ligand)
    files = {"system_xml": base / "system.xml", "hybrid_manifest": base / "hybrid_manifest.json"}
    files["system_xml"].write_text(openmm.XmlSerializer.serialize(built))
    write_manifest(files, dict(kind=abfe.ABFE_KIND, leg="complex", ligand={"residue_name": "LIG"},
                               ligand_atom_indices=ligand, restraint_required=True, decoupling_report=report,
                               schedules={"elec_lambdas": [1, 0], "sterics_lambdas": [1, 0]}))
    return dict(system_xml_file=str(files["system_xml"]), hybrid_manifest_file=str(files["hybrid_manifest"]),
                topology_pdb_file=str(base / "top.pdb"), state_xml_file=_state(system, xyz, base / "state.xml"),
                platform="Reference", random_seed=1234, restraint_lambdas="0,1")


@pytest.mark.slow
@pytest.mark.parametrize("duration,stride,count,steps_per_frame", [
    (20, 2, 10, 1), (30, 3, 10, 2), (20, 1, 20, 1), (21, 2, 10, 1),
    (45, 4, 11, 2), (50, 5, 10, 2), (70, 7, 10, 4), (23, 2, 12, 1),
])
def test_selection_matches_portable_state(parent, tmp_path, duration, stride, count, steps_per_frame):
    result = abfe.add_boresch_restraint(
        **parent, output_dir=str(tmp_path), sampling_time_ps=duration / 1000,
        frame_interval_ps=stride / 1000, k_distance=2000, k_angle=80.5, temperature_kelvin=310)
    assert result["success"], result
    state = ElementTree.parse(result["state_xml"]).getroot()
    steps = int(state.attrib["stepCount"])
    assert steps == count * steps_per_frame
    assert float(state.attrib["time"]) == pytest.approx(steps * 0.002)
    manifest = json.loads(Path(result["hybrid_manifest"]).read_text())
    metadata = json.loads((Path(result["output_dir"]) / "amber_metadata.json").read_text())
    definition = manifest["boresch"]
    assert definition == metadata["parameters"]["boresch"] == result["boresch"]
    run = definition["selection_run"]
    assert run["sampling_time_ps"] == pytest.approx(float(state.attrib["time"]))
    assert run["frame_interval_ps"] == pytest.approx(steps_per_frame * 0.002)
    assert run["n_frames"] == definition["statistics"]["n_frames"] == count
    assert run["steps"] == steps and run["sample_interval_steps"] == steps_per_frame
    assert run["timestep_fs"] == 2 and run["temperature_kelvin"] == 310
    assert run["requested_sampling_time_ps"] == duration / 1000
    assert run["requested_frame_interval_ps"] == stride / 1000
    rounded = duration != steps * 2 or stride != steps_per_frame * 2
    assert any("round" in w.lower() for w in result["warnings"]) == rounded
    restraint = BoreschRestraint.from_json(definition)
    assert restraint.k_distance == 2000 and restraint.k_angle == 80.5
    dg = standard_state_restraint_free_energy(restraint, 310)
    assert math.isfinite(dg) and dg == pytest.approx(manifest["restraint_free_energy_kj_mol"]["value"])


_INVALID = [0, -1.0, math.nan, math.inf, -math.inf, True, "2", None]


@pytest.mark.slow
@pytest.mark.parametrize("key", ["k_distance", "k_angle", "temperature_kelvin", "sampling_time_ps", "frame_interval_ps"])
@pytest.mark.parametrize("value", _INVALID)
def test_invalid_request_precedes_selection(parent, tmp_path, monkeypatch, key, value):
    monkeypatch.setattr(abfe, "_sample_frames", lambda *a, **kw: pytest.fail("started selection"))
    path = tmp_path / "derived"
    result = abfe.add_boresch_restraint(**parent, output_dir=str(path), **{key: value})
    assert result.get("code") == "invalid_parameter_value" and result["next_action"], result
    assert not path.exists()


@pytest.mark.parametrize("key", ["k_distance_kj_mol_nm2", "k_angle_kj_mol_rad2"])
@pytest.mark.parametrize("value", _INVALID)
def test_reader_checks_constants_on_legacy_records(key, value):
    legacy = _restraint().to_json()
    legacy["selection_run"] = {"sampling_time_ps": 0.03, "frame_interval_ps": 0.003, "temperature_kelvin": 300}
    assert BoreschRestraint.from_json(legacy) == _restraint()
    with pytest.raises(ValueError):
        BoreschRestraint.from_json({**legacy, key: value})


@pytest.mark.slow
@pytest.mark.parametrize("fault", ["frames", "step", "time", "angle", "constant", "correction"])
def test_invalid_selection_never_published(parent, tmp_path, monkeypatch, fault):
    sample = abfe._sample_frames
    select = abfe.select_boresch_restraint

    def bad_sample(*args, **kwargs):
        frames, boxes, state = sample(*args, **kwargs)
        if fault == "frames":
            return frames[:-1], boxes, state
        if fault == "step":
            monkeypatch.setattr(state, "getStepCount", lambda: 11)
        if fault == "time":
            wrong = 2 * state.getTime()
            monkeypatch.setattr(state, "getTime", lambda: wrong)
        return frames, boxes, state

    def bad_definition(*args, **kwargs):
        restraint = select(*args, **kwargs)
        if fault == "angle":
            restraint.theta_a0 = math.pi
        if fault == "constant":
            restraint.k_angle = math.inf
        return restraint

    monkeypatch.setattr(abfe, "_sample_frames", bad_sample)
    monkeypatch.setattr(abfe, "select_boresch_restraint", bad_definition)
    if fault == "correction":
        monkeypatch.setattr(abfe, "standard_state_restraint_free_energy", lambda *a: math.nan)
    result = abfe.add_boresch_restraint(
        **parent, output_dir=str(tmp_path), sampling_time_ps=0.02, frame_interval_ps=0.002)
    assert result.get("code") == "abfe_restraint_unstable" and result["next_action"], result
    assert not any(path.is_file() for path in tmp_path.rglob("*"))


@pytest.mark.parametrize("dtype", ["float32", "float64", "int64"])
def test_real_scalar_restraints_are_normalized(dtype):
    import numpy as np

    top, ligand = _complex_topology()
    frames = _frames(0.01)
    scalar = np.dtype(dtype).type
    reference = abfe.select_boresch_restraint(top, frames, None, ligand,
                                              temperature_kelvin=300., k_distance=2000., k_angle=80.)
    selected = abfe.select_boresch_restraint(top, frames, None, ligand, temperature_kelvin=scalar(300),
                                             k_distance=scalar(2000), k_angle=scalar(80))
    assert json.loads(json.dumps(selected.to_json())) == json.loads(json.dumps(reference.to_json()))
    assert standard_state_restraint_free_energy(selected, scalar(300)) == standard_state_restraint_free_energy(reference, 300.)


@pytest.mark.parametrize("value", [True, 1j, "300", float("inf"), float("nan"), 10**500])
def test_scalar_conversion_has_a_finite_domain(value):
    from mdclaw.fep.boresch import positive_parameter

    with pytest.raises(ValueError):
        positive_parameter("temperature_kelvin", value)


@pytest.mark.parametrize("unit", ["s", "ns"])
def test_duration_is_not_a_temperature(unit):
    import numpy as np

    result = abfe.add_boresch_restraint(temperature_kelvin=np.timedelta64(300, unit))
    assert result["code"] == "invalid_parameter_value"


@pytest.mark.parametrize("precision", ["float32", "float64"])
def test_selection_grid_preserves_the_input_frame_count(precision):
    import numpy as np

    scalar = np.dtype(precision).type
    clock, timing = abfe._selection_grid(scalar(.03), scalar(.003), scalar(300))
    assert timing["n_frames"] == 10 and timing["steps"] == 20
    assert timing["frame_interval_ps"] == clock.sample_interval_steps * 0.002
    with pytest.raises(ValueError):
        abfe._selection_grid(scalar(.029), scalar(.003), scalar(300))


def test_frame_count_uses_input_resolution_without_low_precision_overflow():
    import numpy as np

    with np.errstate(all="raise"):
        duration, stride = np.float16(200), np.float16(.002)
        _, timing = abfe._selection_grid(duration, stride, 300)
        assert timing["n_frames"] == round(float(duration) / float(stride))
        out = abfe.add_boresch_restraint(sampling_time_ps=np.float32(1e30), frame_interval_ps=np.float32(1e-20))
        assert out["code"] == "invalid_parameter_value"


@pytest.mark.parametrize("scalar", [int, float])
def test_mixed_timing_preserves_the_input_grid(scalar):
    import numpy as np

    _, timing = abfe._selection_grid(scalar(1), np.float32(.1), 300)
    assert timing["n_frames"] == 10 and timing["steps"] == 500
    with pytest.raises(ValueError):
        abfe._selection_grid(scalar(1), np.float32(.101), 300)


@pytest.mark.parametrize("precision", ["float16", "float32"])
def test_frame_cutoff_matches_scalar_division_in_either_order(precision):
    import numpy as np

    scalar = np.dtype(precision).type
    for i in range(1, 201):
        duration, stride = i / 100, i / 1000
        for a, b in ((duration, scalar(stride)), (scalar(duration), stride), (scalar(duration), scalar(stride))):
            if a / b >= 10:
                _, timing = abfe._selection_grid(a, b, 300)
                assert timing["n_frames"] == 10
