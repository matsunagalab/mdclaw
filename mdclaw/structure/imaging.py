"""Periodic-box imaging helpers for build-time coordinate hygiene.

OpenMM's primary periodic cell is the corner-origin box ``[0, Lx) x [0, Ly) x
[0, Lz)``. Solvation tools (packmol-memgen, ``Modeller.addSolvent``) commonly
place the solute centered near the coordinate origin, so a plain
``enforcePeriodicBox=True`` wrap splits the solute across the periodic boundary
and scatters its fragments into box corners. That is purely a *visualization*
artifact -- the physics is translation-invariant under PBC -- but it makes the
emitted ``topology.pdb`` / ``state.xml`` look broken in PyMOL/VMD.

:func:`center_solute_and_wrap_solvent` reproduces cpptraj ``autoimage``
semantics for orthorhombic boxes: rigidly translate the whole system so the
largest molecule (the solute anchor) sits at the box center, then image every
other molecule as a whole unit to the periodic image nearest that anchor. The
anchor molecule is only translated, never wrapped, so its internal geometry is
untouched, and nothing bound to it is carried a box away.
"""

from __future__ import annotations

from typing import Any, List, Sequence

from mdclaw.chemistry_constants import is_water_residue

__all__ = ["center_solute_and_wrap_solvent", "image_periodic_context", "image_positions"]

# A molecule with an atom this close to the solute's own extent is taken to
# belong with it — a bound ligand, a coordinated ion, a lipid around a membrane
# protein — and is imaged with the solute rather than into the cell.
_CONTACT_NM = 0.5
# A molecule no bigger than this is small enough that its centroid stands in
# for its atoms, so the cheap screen below applies to it. Water is 3-4 atoms and
# an ion is 1; everything larger is measured atom by atom.
_SMALL_MOLECULE_ATOMS = 6
# How far a small molecule's centroid may be from the anchor before it cannot
# possibly be touching it. This keeps the per-atom test off the bulk solvent,
# which is nearly all of the system.
_SCREEN_NM = 5.0


def _site_links(topology: Any, system: Any):
    """Edges absent from the topology's chemical bonds, for imaging only."""
    if system is not None:
        for index in range(system.getNumParticles()):
            if system.isVirtualSite(index):
                site = system.getVirtualSite(index)
                for i in range(site.getNumParticles()):
                    yield index, site.getParticle(i)
        return

    # A PDB + State export has no System. Keep the complete water residue
    # together even if PDBFile restored only its O-H bonds. Do not infer
    # bonds for arbitrary ligands from the presence of an extra particle.
    if not hasattr(topology, "residues"):
        return  # plain bond graph without residue annotations
    for residue in topology.residues():
        atoms = list(residue.atoms())
        if len(atoms) > 1 and is_water_residue(residue.name, (
            atom.element.symbol if atom.element else "" for atom in atoms
        )):
            for atom in atoms[1:]:
                yield atoms[0].index, atom.index


def _connected_molecules(topology: Any, system: Any = None) -> List[List[int]]:
    """Union chemical bonds and the dependency graph of extra particles."""
    n = topology.getNumAtoms()
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a1, a2 in topology.bonds():
        join(a1.index, a2.index)
    for a, b in _site_links(topology, system):
        join(a, b)

    groups: dict[int, List[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def image_positions(topology: Any, positions: Any, box_vectors: Any, *, system: Any = None) -> Any:
    """Image an orthorhombic OpenMM frame, preserving all other frames as given.

    The full cell belongs to this frame. Dropping off-diagonal entries from a
    skew cell would move molecules by non-lattice vectors, changing forces.
    """
    import numpy as np
    from openmm import unit

    if box_vectors is None:
        return positions
    vectors = np.asarray(box_vectors.value_in_unit(unit.nanometer), dtype=float)
    lengths = np.diag(vectors)
    if not np.all(lengths > 0) or not np.array_equal(vectors, np.diag(lengths)):
        return positions
    raw = positions.value_in_unit(unit.nanometer) if unit.is_quantity(positions) else positions
    imaged = center_solute_and_wrap_solvent(topology, raw, lengths, system=system)
    return unit.Quantity(imaged, unit.nanometer)


def image_periodic_context(topology: Any, context: Any) -> None:
    """Give both builders and run-side PDB exports the same imaging rules."""
    state = context.getState(getPositions=True, enforcePeriodicBox=False)
    positions = state.getPositions(asNumpy=True)
    imaged = image_positions(
        topology, positions, state.getPeriodicBoxVectors(asNumpy=True), system=context.getSystem()
    )
    if imaged is not positions:
        context.setPositions(imaged)
        # setPositions does not update extra points. Recompute before the
        # builders read back positions, forces and energy for serialization.
        context.computeVirtualSites()


def center_solute_and_wrap_solvent(
    topology: Any,
    positions_nm: Any,
    box_lengths_nm: Sequence[float],
    *,
    system: Any = None,
) -> Any:
    """Center the solute anchor and whole-molecule-wrap everything else.

    Args:
        topology: OpenMM ``Topology`` with bonds and residue identities.
        positions_nm: ``(N, 3)`` array-like of positions in nanometers, with
            molecules already contiguous (i.e. *not* per-atom wrapped).
        box_lengths_nm: Orthorhombic box edge lengths ``(Lx, Ly, Lz)`` in nm.
        system: Optional OpenMM System supplying virtual-site dependencies.

    Returns:
        A ``(N, 3)`` ``numpy.ndarray`` of imaged positions in nanometers, in the
        cell centred on the anchor rather than the corner-origin one. The input
        is returned unchanged (as an array) when the box is degenerate or no
        molecules are found.
    """
    import numpy as np

    pos = np.asarray(positions_nm, dtype=float).copy()
    box = np.asarray(box_lengths_nm, dtype=float)
    if pos.ndim != 2 or pos.shape[1] != 3 or box.shape[0] != 3:
        return pos
    if not np.all(box > 0):
        return pos

    molecules = _connected_molecules(topology, system)
    if not molecules:
        return pos

    anchor = max(molecules, key=len)
    anchor_idx = np.asarray(anchor, dtype=int)

    # Rigid translation so the anchor centroid lands at the box center. This is
    # translation-invariant under PBC, so energies/forces are unaffected.
    shift = (box / 2.0) - pos[anchor_idx].mean(axis=0)
    pos += shift

    # Image every non-anchor molecule as a whole unit to the periodic image
    # nearest the anchor — not into [0, L).
    #
    # Folding into the primary cell looks equivalent and is not: after the
    # anchor is centred, a bound ligand or ion whose centroid lands a hair
    # outside a face is moved one full box away from its site. Reproduced at
    # 0.2 A -> 9.8 A from the binding site. The same applies to any chain that
    # is a separate connected component (a noncovalent multimer), and to a
    # bilayer under a protein whose centroid is not the membrane midplane —
    # its two leaflets end up at opposite z faces.
    #
    # Nearest-image-to-anchor keeps everything associated with the solute
    # around it, and puts bulk solvent in the cell centred on the anchor
    # instead of the corner-origin one, which is the frame the picture wants
    # anyway. Still a whole-molecule move, so no molecule is ever split.
    #
    # "Nearest the anchor" is measured against the anchor's extent, not its
    # centroid. A long anchor puts its own ends more than half a box from its
    # centre, so a centroid test moves a ligand bound at one end a full box
    # away -- the same defect in a different disguise. The cell is
    # orthorhombic here, so the choice separates per axis and stays O(1) per
    # molecule.
    anchor_lo = pos[anchor_idx].min(axis=0)
    anchor_hi = pos[anchor_idx].max(axis=0)
    anchor_centre = pos[anchor_idx].mean(axis=0)
    others = [np.asarray(mol, dtype=int) for mol in molecules if mol is not anchor]
    if not others:
        return pos

    centroids = np.array([pos[idx].mean(axis=0) for idx in others], dtype=float)

    def gap(points):
        # Per-axis distance from each point to the anchor's extent.
        return (
            np.maximum(anchor_lo - points, 0.0)
            + np.maximum(points - anchor_hi, 0.0)
        )

    def closest_gap(idx, shift_row):
        # The molecule's own closest approach to the anchor's extent, not its
        # centroid's. A centroid test asks the wrong question for anything
        # long: an eight-atom chain touching the anchor at one end and
        # extending away from it has its centroid well clear of the anchor, so
        # the contact is not seen and the chain is carried a box away
        # (measured: nearest approach 0.2 -> 2.2 nm). What decides whether a
        # molecule belongs with the solute is its nearest atom, not its middle.
        moved = pos[idx] + shift_row * box
        return float(np.min(np.linalg.norm(gap(moved), axis=1)))

    # Two candidate images per molecule. The centroid one puts it in the cell
    # centred on the anchor, which is what bulk solvent should fill. The extent
    # one puts it against the anchor's own surface, which is what anything
    # touching the anchor should follow.
    centred = -np.round((centroids - anchor_centre) / box)
    against = centred.copy()
    best_gap = gap(centroids + against * box)
    for step in (-1.0, 1.0):
        trial = centred + step
        trial_gap = gap(centroids + trial * box)
        closer = trial_gap < best_gap - 1e-9
        tied = (np.abs(trial_gap - best_gap) <= 1e-9) & (
            np.abs(trial) < np.abs(against)
        )
        take = closer | tied
        against = np.where(take, trial, against)
        best_gap = np.where(take, trial_gap, best_gap)

    # Follow the anchor only where that means staying in contact with it.
    # Applying it to bulk solvent as well would spread the solvent over the
    # anchor's extent plus a box instead of filling one box, which is a worse
    # picture than the one this function exists to produce.
    #
    # The centroid screen is only safe for molecules small enough that their
    # centroid stands in for their atoms. A chain touching the anchor at one
    # end and reaching 12 nm the other way has its centroid 6 nm out, so any
    # centroid screen drops it and the atom test never runs (measured: nearest
    # approach 0.2 -> 3.0 nm). Screen by size instead: everything with more
    # atoms than a water or a monatomic ion gets the atom test, and the bulk
    # solvent -- which is nearly all of the system -- is what the fast path is
    # for.
    shift = centred.copy()
    for row, idx in enumerate(others):
        small = len(idx) <= _SMALL_MOLECULE_ATOMS
        if small and float(np.linalg.norm(best_gap[row])) > _SCREEN_NM:
            continue                      # a small molecule genuinely far away
        if closest_gap(idx, against[row]) <= _CONTACT_NM:
            shift[row] = against[row]

    for row, idx in enumerate(others):
        moved = shift[row]
        if moved.any():
            pos[idx] += moved * box

    return pos
