"""Mass repartitioning evidence must survive crystal-water reordering."""

import pytest

from mdclaw.simulation.xml_contract import _ModernSystemContractError, _validate_xml_system_contract


def _contract(groups, request, *, rigid=True, name="WAT"):
    openmm = pytest.importorskip("openmm")
    from openmm import app

    system = openmm.System()
    top = app.Topology()
    chain = top.addChain()
    for group in groups:
        if group == "water":
            res = top.addResidue(name, chain)
            o = system.addParticle(16)
            top.addAtom("O", app.element.oxygen, res)
            for h in ("H1", "H2"):
                index = system.addParticle(1.008)
                top.addAtom(h, app.element.hydrogen, res)
                system.addConstraint(o, index, 0.096)
            if rigid:
                system.addConstraint(o + 1, o + 2, 0.152)
        else:
            res = top.addResidue("ALA", chain)
            top.addAtom("H", app.element.hydrogen, res)
            system.addParticle(group)
    _validate_xml_system_contract(system, top, hmr_request=request, implicit_solvent_request=None)


@pytest.mark.parametrize("name", ["WAT", "HOH", "OPC"])
@pytest.mark.parametrize("groups", [("water", 4.0), (4.0, "water")])
def test_solute_hmr_independent_of_water_position(name, groups):
    _contract(groups, True, name=name)
    with pytest.raises(_ModernSystemContractError, match="hmr=False"):
        _contract(groups, False, name=name)


def test_only_rigid_water_carries_no_hmr_evidence():
    for requested in (True, False):
        _contract(["water"], requested)
    with pytest.raises(_ModernSystemContractError, match="hmr=True"):
        _contract(["water"], True, rigid=False)


@pytest.mark.parametrize("masses", [(1.008, 4.0), (4.0, 1.008)])
def test_inconsistent_solute_masses_cannot_match_either_setting(masses):
    for requested in (True, False):
        with pytest.raises(_ModernSystemContractError) as exc:
            _contract(masses, requested)
        assert exc.value.code == "modern_system_hmr_mismatch"
