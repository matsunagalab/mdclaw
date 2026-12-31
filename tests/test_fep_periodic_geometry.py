"""Physical nearest images, and the images the OpenMM restraint actually uses."""

import itertools

import numpy as np
import pytest

from mdclaw.fep.boresch import (
    BoreschError,
    BoreschRestraint,
    boresch_coordinates,
    boresch_force,
    select_boresch_restraint,
)
from mdclaw.fep.coion import CoIonError, plan_coalchemical_ions


_CELL = np.array([[2.2, 0, 0], [1.1, 2.2, 0], [0, 0, 2.2]])
_ANCHORS = np.array([
    [0, 0.09, 0.13], [0, 0.15, 0], [0, 0, 0],
    [1.221, 0.33, 0], [1.221, 0.33, 0.14], [1.221, 0.46, 0.19],
])
_SHIFTS = np.array([[0, 1, 3], [-3, 1, 5], [2, 0, 0], [1, 2, -2], [2, 3, 0], [4, 0, -5]])
_CELLS = [
    np.diag([2.2, 2.4, 2.6]),
    _CELL,
    np.array([[2.2, 0, 0], [-1.1, 2.4, 0], [0.8, -1.1, 2.6]]),
    np.array([[4.8, 0, 0], [1.0, 0.6, 0], [1.4, 0.2, 0.7]]),
]


def _nearest(delta, box):
    # Inputs here lie in the central cell or its immediate neighbors. Include
    # more shells for the narrow cell. Apply large translations only to the SUT.
    images = np.array(list(itertools.product(range(-6, 7), repeat=3))) @ box
    distances = np.linalg.norm(delta[..., None, :] - images, axis=-1)
    return delta - images[distances.argmin(axis=-1)]


def _select(pos, box):
    app = pytest.importorskip("openmm.app")
    top = app.Topology()
    chain = top.addChain()
    for name, atoms in (("ALA", ("N", "C", "CA")), ("LIG", ("C1", "C2", "C3"))):
        residue = top.addResidue(name, chain)
        for atom in atoms:
            top.addAtom(atom, app.Element.getBySymbol(atom[0]), residue)
    return select_boresch_restraint(
        top, np.repeat(pos[None], 10, axis=0), np.repeat(box[None], 10, axis=0),
        [3, 4, 5], bonds=[(3, 4), (4, 5)],
    )


def _reference(restraint, pos, box):
    mm = pytest.importorskip("openmm")
    from openmm import unit

    system = mm.System()
    for _ in pos:
        system.addParticle(12.0)
    system.setDefaultPeriodicBoxVectors(*box)
    system.addForce(boresch_force(restraint, periodic=True))
    context = mm.Context(system, mm.VerletIntegrator(0.001), mm.Platform.getPlatformByName("Reference"))

    def energy(coords, scale):
        context.setPositions(coords * unit.nanometer)
        context.setParameter("fep_restraint", scale)
        state = context.getState(getEnergy=True)
        return state.getPotentialEnergy().value_in_unit(unit.kilojoules_per_mole)

    assert energy(pos, 1) == pytest.approx(0, abs=1e-9)
    assert energy(pos + _SHIFTS @ box, 1) == pytest.approx(0, abs=1e-9)
    moved = pos.copy()
    moved[3:, 0] += 0.03
    assert energy(moved, 0) == 0
    full = energy(moved, 1)
    assert full > 0.1
    assert energy(moved, 0.5) == pytest.approx(full / 2)


@pytest.mark.parametrize("box", _CELLS[:3], ids=["orthogonal", "xy", "xyz"])
def test_static_selection_is_the_zero_of_the_real_force(box):
    rest = _select(_ANCHORS, box)
    _reference(rest, _ANCHORS, box)
    delta = _ANCHORS[rest.ligand_atoms[0]] - _ANCHORS[rest.receptor_atoms[-1]]
    assert rest.r0_nm == pytest.approx(np.linalg.norm(_nearest(delta, box)))


def test_each_anchor_vector_uses_its_own_frame_box_and_nearest_image():
    frames = []
    expected = []
    for box in _CELLS[:3]:
        bonds = np.diff(_ANCHORS, axis=0)
        bonds[[0, 1, 3, 4]] += np.array([1.215, 0.34, 0])
        xyz = np.vstack([np.zeros(3), bonds.cumsum(axis=0)])
        frames.append(xyz + _SHIFTS @ box)
        expected.append(np.vstack([np.zeros(3), _nearest(bonds, box).cumsum(axis=0)]))
    indices = (0, 1, 2), (3, 4, 5)
    values = boresch_coordinates(np.array(frames), np.array(_CELLS[:3]), *indices)
    reference = boresch_coordinates(np.array(expected), None, *indices)
    np.testing.assert_allclose(values, reference, atol=1e-11)
    for pos, box, coords in zip(frames, _CELLS, values):
        _reference(BoreschRestraint(*indices, *coords), pos, box)


@pytest.mark.parametrize("delta", [[1.04, 1.02, 0], [1.1, 0.1, 0]],
                         ids=["nearer-than-openmm", "half-box"])
def test_ambiguous_or_incompatible_periodic_bonds_cannot_define_restraints(delta):
    xyz = _ANCHORS.copy()
    xyz[3:] += np.asarray(delta) - xyz[3]
    with pytest.raises(BoreschError, match="image") as exc:
        boresch_coordinates(xyz[None], _CELL[None], (0, 1, 2), (3, 4, 5))
    assert exc.value.code == "abfe_restraint_unstable"


def test_selection_refuses_when_all_anchors_lie_on_an_image_boundary():
    xyz = _ANCHORS.copy()
    xyz[3:, 0] = 1.1
    with pytest.raises(BoreschError, match="image") as exc:
        _select(xyz, _CELL)
    assert exc.value.code == "abfe_restraint_unstable"


@pytest.fixture
def ion_system():
    mm = pytest.importorskip("openmm")
    from openmm import app

    top = app.Topology()
    chain = top.addChain()
    system = mm.System()
    nb = mm.NonbondedForce()
    system.addForce(nb)
    for name, atoms in (("ALA", [("C", 0), ("C", 0)]),
                        ("HOH", [("O", -0.834), ("H", 0.417), ("H", 0.417)]),
                        ("CL", [("Cl", -1)])):
        res = top.addResidue(name, chain)
        for symbol, charge in atoms:
            top.addAtom(symbol, app.Element.getBySymbol(symbol), res)
            system.addParticle(12)
            nb.addParticle(charge, 0.3, 0.1)
    return top, system


def _water(oxygen):
    x, y, z = oxygen
    return np.array([[0, 0, -0.07], [0, 0, 0.07], [x, y, z],
                     [x + 0.095, y, z], [x - 0.025, y + 0.09, z], [0, 0, 1]])


@pytest.mark.parametrize("box, oxygen", [
    (np.eye(3) * 3, [1.995, 1.05, 0]),
    (_CELL / 2.2 * 3, [1.995, 1.05, 0]),
    (_CELL / 2.2 * 2.6, [1.2, 1.2, 0]),
], ids=["orthogonal", "xy", "nearer-than-openmm"])
def test_water_inside_site_exclusion_never_becomes_an_ion(ion_system, box, oxygen):
    assert np.linalg.norm(_nearest(np.array(oxygen), box)) < 1.5
    with pytest.raises(CoIonError) as exc:
        plan_coalchemical_ions(*ion_system, _water(oxygen), box, [0, 1], 1)
    assert exc.value.code == "fep_coion_box_too_small"


@pytest.mark.parametrize("box", _CELLS, ids=["orthogonal", "xy", "xyz", "narrow"])
@pytest.mark.parametrize("translated", [False, True])
def test_all_ion_distances_match_independent_search(ion_system, box, translated):
    rng = np.random.default_rng(42)
    for oxygen in rng.uniform(-0.75, 0.75, (16, 3)) @ box:
        xyz = _water(oxygen)
        pos = xyz + _SHIFTS @ box if translated else xyz
        plan = plan_coalchemical_ions(
            *ion_system, pos, box, [0, 1], 1,
            min_site_distance_nm=0, min_solute_distance_nm=0, min_ion_distance_nm=0)
        w = plan.waters[0]
        deltas = oxygen - np.vstack([np.zeros(3), xyz[[0, 1, 5]]])
        site, a, b, ion = np.linalg.norm(_nearest(deltas, box), axis=1)
        assert w["site_distance_nm"] == pytest.approx(site)
        assert w["solute_distance_nm"] == pytest.approx(min(a, b))
        assert w["nearest_ion_distance_nm"] == pytest.approx(ion)


@pytest.mark.parametrize("box", [
    np.eye(2), np.diag([2, 0, 2]), np.diag([-2, 2, 2]), np.diag([np.nan, 2, 2]),
    _CELL.T, _CELL + np.array([[0, 0, 0], [0.01, 0, 0], [0, 0, 0]]),
    np.array([[2, 0, 0], [1, 1e-10, 0], [0, 0, 2]]),
], ids=["shape", "singular", "negative", "nan", "orientation", "unreduced", "extreme"])
def test_unsupported_cells_fail_explicitly_in_both_callers(ion_system, box):
    with pytest.raises(CoIonError, match="box") as exc:
        plan_coalchemical_ions(*ion_system, _water([1.9, 1, 0]), box, [0, 1], 1)
    assert exc.value.code == "fep_coion_unsupported"
    with pytest.raises(BoreschError, match="box") as exc:
        _select(_ANCHORS, box)
    assert exc.value.code == "abfe_restraint_unstable"


def test_neutral_change_still_needs_no_periodic_cell():
    assert plan_coalchemical_ions(None, None, None, None, [], 0) is None
