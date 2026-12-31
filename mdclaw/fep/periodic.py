"""Periodic displacements for FEP site distances and restraint coordinates."""

import math

import numpy as np


def geometry_key(value):
    """Compare distances (nm) and angles (rad) at a common precision.

    Lattice translation introduces cancellation at numerical ties. Retain
    full precision in forces, saved coordinates and reported measurements.
    """
    return np.round(value, decimals=12)


def _wrap(delta, vector, axis):
    """Subtract whole copies of a reduced box vector along its last nonzero axis."""
    copies = np.floor(delta[..., axis] / vector[axis] + 0.5)
    return delta - copies[..., None] * vector


def minimum_image(delta: np.ndarray, box: np.ndarray, *, for_restraint: bool = False) -> np.ndarray:
    """Return nearest displacements in a reduced OpenMM box (row vectors).

    OpenMM wraps bonded vectors in z, y, x order. In a skew cell another
    image can be closer. Use the shortest distance for exclusions, and only
    allow restraints where OpenMM uses that same, unambiguous image.
    """
    box = np.asarray(box, dtype=float)
    if box.shape != (3, 3) or not np.isfinite(box).all():
        raise ValueError("expected a finite 3x3 periodic box")
    lengths = box.diagonal()
    tilt = box - np.diag(lengths)
    if (np.any(lengths <= 0) or np.any(np.triu(box, 1))
            or np.any(np.abs(tilt) > 0.5 * lengths)):
        raise ValueError("expected periodic box vectors in OpenMM reduced form")

    a, b, c = box
    wrapped = _wrap(_wrap(_wrap(delta, c, 2), b, 1), a, 0)
    if for_restraint and np.any(np.abs(wrapped) >= (0.5 - 1e-12) * lengths):
        raise ValueError("a Boresch vector lies on a periodic image boundary")
    if not np.any(tilt):
        return wrapped

    # The wrapped vector lies in the Cartesian half-box, so any better
    # image has norm <= radius. Starting from centered z, then recentering
    # y for each c shift, |n| <= 1/2 + radius/length bounds each search.
    # For each (c, b) pair the best a shift is just a final x wrap.
    radius = 0.5 * math.hypot(*lengths)
    bounds = 0.5 + radius / lengths[1:]
    if np.any(bounds >= 32):
        raise ValueError("skew periodic box is too anisotropic for a bounded image search")
    ny, nz = (int(x) for x in bounds)
    best = wrapped
    best_sq = np.sum(best**2, axis=-1)
    for k in range(-nz, nz + 1):
        row = _wrap(wrapped - k * c, b, 1) if k else wrapped
        for j in range(-ny, ny + 1):
            if k == j == 0:
                continue
            candidate = _wrap(row - j * b, a, 0)
            sq = np.sum(candidate**2, axis=-1)
            if for_restraint and np.any(sq <= best_sq * (1 + 1e-12)):
                raise ValueError("the OpenMM restraint image is not the unique nearest image")
            closer = sq < best_sq
            best = np.where(closer[..., None], candidate, best)
            best_sq = np.minimum(sq, best_sq)
    return best
