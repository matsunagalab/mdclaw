"""Only a well-defined set of angles can anchor a Boresch restraint."""
import numpy as np
import pytest

from mdclaw.fep.boresch import BoreschError, boresch_force, select_boresch_restraint


@pytest.mark.parametrize("shift", [-4, -1, 0, 1, 4])
@pytest.mark.parametrize("case", ["cutoff", "outside", "alternate", "collinear", "transient"])
def test_anchor_domain_is_periodic(case, shift):
    mm = pytest.importorskip("openmm")
    from openmm import app, unit

    box = np.eye(3) * 2.4
    x = .4 if case == "cutoff" else .4 - 1.e-6
    ligand = [[x, 0, 0], [.34, 0, .12], [.24, .05, .07]]
    if case in ("alternate", "collinear", "transient"):
        ligand = [[.61, 0, 0], [.61, 0, .12], [.61, 0, .24]]
        if case == "alternate":
            ligand.append([.61, .13, .24])
    pos = np.array([[0, .09, .13], [0, .15, 0], [0, 0, 0]] + ligand)
    pos[3:] += shift * box[0]
    frames = np.repeat(pos[None], 10, axis=0)
    if case == "transient":
        frames[1:, 5, 1] += .13
    top = app.Topology()
    chain = top.addChain()
    system = mm.System()
    for name, atoms in [("ALA", ["N", "C", "CA"]), ("LIG", [f"C{i}" for i in range(len(ligand))])]:
        residue = top.addResidue(name, chain)
        for atom in atoms:
            top.addAtom(atom, app.element.carbon, residue)
            system.addParticle(12)
    args = (top, frames, np.repeat(box[None], 10, axis=0), list(range(3, len(pos))))
    bonds = [(i, i+1) for i in range(3, len(pos)-1)]
    if case in ("outside", "collinear", "transient"):
        with pytest.raises(BoreschError) as err:
            select_boresch_restraint(*args, bonds=bonds)
        assert err.value.code == "abfe_restraint_unstable"
        return
    chosen = select_boresch_restraint(*args, bonds=bonds)
    system.setDefaultPeriodicBoxVectors(*box)
    system.addForce(boresch_force(chosen, periodic=True))
    ctx = mm.Context(system, mm.VerletIntegrator(.002), mm.Platform.getPlatformByName("Reference"))
    ctx.setPositions(pos)
    state = ctx.getState(getEnergy=True, getForces=True)
    assert np.isfinite(state.getForces(asNumpy=True).value_in_unit(unit.kilojoule_per_mole / unit.nanometer)).all()
    assert state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole) == pytest.approx(0., abs=1.e-9)


@pytest.mark.parametrize("name", ["k_angle", "k_distance", "temperature_kelvin"])
@pytest.mark.parametrize("value", [0, -1, np.nan, np.inf])
def test_direct_selection_respects_physical_units(name, value):
    from tests.test_abfe import _complex_topology, _frames

    top, ligand = _complex_topology()
    with pytest.raises(ValueError, match=name):
        select_boresch_restraint(top, _frames(.01), None, ligand, **{name: value})


@pytest.mark.parametrize("stride", [0.021, 0.035, 0.042, 0.043])
def test_exact_decimal_minimum_frame_count(stride):
    from mdclaw.fep.abfe import _selection_grid

    duration = round(stride * 10, 3)
    _, selection = _selection_grid(duration, stride, 300.)
    assert selection["n_frames"] == 10
    with pytest.raises(ValueError):
        _selection_grid(duration - 1.e-6, stride, 300.)
