"""The local dummy force graph is invariant to embedding and HB naming."""

import pytest

from mdclaw.fep.hybrid import GROUP_DUMMY_OLD, HybridBuild, dummy_signature
from mdclaw.fep.mapping import atom_records_from_topology, map_mutation
from tests import test_fep as fixtures


def test_signature_tracks_parameters_and_constraints_without_global_indices():
    mm = pytest.importorskip("openmm")
    from openmm import app

    def topology(residue, names, prefix):
        top = app.Topology()
        chain = top.addChain()
        if prefix:
            top.addAtom("CA", app.element.carbon, top.addResidue("GLY", chain))
        site = top.addResidue(residue, chain)
        for name in names:
            top.addAtom(name, app.Element.getBySymbol(name[0]), site)
        return top

    def signature(prefix=False, hb="HB2", k=200, length=0.11):
        a = topology("LEU", fixtures.LEU, prefix)
        b = topology("ALA", fixtures.ALA, prefix)
        mapping = map_mutation(atom_records_from_topology(a), atom_records_from_topology(b), int(prefix))
        ids = {atom.name: mapping.old_to_hybrid[atom.index] for atom in a.atoms()}
        system = mm.System()
        for _ in range(mapping.n_hybrid):
            system.addParticle(1.0)
        force = mm.HarmonicAngleForce()
        force.setForceGroup(GROUP_DUMMY_OLD)
        force.addAngle(ids[hb], ids["CB"], ids["CG"], 1.9, k)
        system.addForce(force)
        system.addConstraint(ids["CG"], ids["HG"], length)
        return dummy_signature(HybridBuild(system, [], mapping), a, b)

    baseline = signature()
    assert baseline == signature(prefix=True, hb="HB3")
    assert baseline != signature(k=201)
    assert baseline != signature(length=0.12)
