"""Li-Merz 12-6-4 nonbonded model for bare ions.

The water-model XMLs carry 12-6 ion parameters only. This module turns a built
System into the 12-6-4 one: it swaps the ions' LJ for the values fitted
together with C4 and adds the ``-C4/r^4`` ion-induced-dipole term. The two
belong together; either one alone is a force field nobody parameterized.

C4 follows ParmEd's ``add12_6_4``, the route Amber users take::

    C4(ion, X) = C4(ion, water) / pol(water) * pol(X)

summed over both directions for two different ions and counted once for two
ions of the same kind. LJ and polarizabilities are read from the AmberTools
files and C4 from ParmEd, so no parameter is copied into this repository.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from mdclaw.amber.content_detection import _ion_element_symbol
from mdclaw.chemistry_constants import BARE_ION_CHARGES

ION_LJ_MODELS = ("12-6", "12-6-4")

FORCE_NAME = "IonC4Force"
WATER_POLARIZABILITY = 1.444
POLARIZABILITY_FILE = "lj_1264_pol.dat"

_FRCMOD_FILES = {
    "opc": ("frcmod.ionslm_1264_opc",),
    "opc3": ("frcmod.ionslm_1264_opc3",),
    "tip3p": ("frcmod.ions1lm_1264_tip3p", "frcmod.ions234lm_1264_tip3p"),
    "spce": ("frcmod.ions1lm_1264_spce", "frcmod.ions234lm_1264_spce"),
    "tip4pew": ("frcmod.ions1lm_1264_tip4pew", "frcmod.ions234lm_1264_tip4pew"),
}
SUPPORTED_WATER_MODELS = tuple(sorted(_FRCMOD_FILES))

_WATER_RESNAMES = {"HOH", "WAT"}
# Before the build the node is still pending; once it began it is sealed.
_RERUN = "use --ion-lj-model 12-6"
_NEW_NODE = "Create a new topo node from the same solv parent and build it with --ion-lj-model 12-6."
_KCAL = 4.184
_C4_TO_NM = _KCAL * 1e-4
_RMIN_HALF_TO_SIGMA_NM = 2.0 * 2.0 ** (-1.0 / 6.0) * 0.1


class Ion1264Error(RuntimeError):
    """Refusal with a stable ``code`` and the fix in ``next_action``."""

    def __init__(self, *, code: str, message: str, next_action: str):
        super().__init__(message)
        self.code = code
        self.next_action = next_action


def check_ion_1264_request(*, solvent_type: str, water_model: str | None, has_waters: bool,
                           ion_residue_names: Any) -> Ion1264Error | None:
    """The refusals that need no System, so the node can stay pending.

    ``ion_residue_names`` are the ions recognized in the input PDB. The scan
    behind them misses salt and unusual names, so an empty list is no refusal;
    :func:`apply_ion_1264` finds the ions in the topology.
    """
    if solvent_type != "explicit":
        return Ion1264Error(
            code="ion_1264_requires_explicit_solvent",
            message=f"The 12-6-4 ion sets are fitted in explicit water, but solvent_type={solvent_type!r}.",
            next_action=f"Solvate first (solvate_structure) and build under that solv node, or {_RERUN}.",
        )
    if water_model not in _FRCMOD_FILES:
        return Ion1264Error(
            code="ion_1264_water_model_unsupported",
            message=f"No 12-6-4 ion set is wired for water model {water_model!r}.",
            next_action=f"Create a new solv node with one of {', '.join(SUPPORTED_WATER_MODELS)}, or {_RERUN}.",
        )
    kinds = {
        _ion_type(_ion_element_symbol(name), BARE_ION_CHARGES[name])
        for name in ion_residue_names if name in BARE_ION_CHARGES
    }
    try:
        tables = _load_tables(water_model)
        _require_parameters(kinds, tables, water_model)
    except Ion1264Error as exc:
        exc.next_action = f"{_RERUN[0].upper()}{_RERUN[1:]}."
        return exc
    if not has_waters:
        return Ion1264Error(
            code="ion_1264_requires_explicit_solvent",
            message="The periodic box contains no water residues. The 12-6-4 ion sets require explicit water.",
            next_action=f"Solvate with water and build under that solv node, or {_RERUN}.",
        )
    return None


def _leap_parm_dir(required: tuple[str, ...] = ()) -> Path:
    names = (POLARIZABILITY_FILE, *required)
    for root in (os.environ.get("AMBERHOME"), sys.prefix):
        if root:
            candidate = Path(root) / "dat" / "leap" / "parm"
            if all((candidate / name).is_file() for name in names):
                return candidate
    raise Ion1264Error(
        code="ion_1264_parameters_unavailable",
        message=f"AmberTools parameter files {', '.join(names)} were not found together under AMBERHOME or {sys.prefix}.",
        next_action=_NEW_NODE,
    )


def _read_polarizabilities(path: Path) -> dict[str, float]:
    table = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 2:
            table[fields[0]] = float(fields[1])
    return table


def _read_frcmod_lj(path: Path) -> dict[str, tuple[float, float]]:
    """``{type: (Rmin/2 in A, epsilon in kcal/mol)}`` from the NONBON section."""
    table: dict[str, tuple[float, float]] = {}
    in_section = False
    for line in path.read_text().splitlines():
        if line.startswith("NONB"):
            in_section = True
        elif in_section:
            fields = line.split()
            if not fields:
                break
            table[fields[0]] = (float(fields[1]), float(fields[2]))
    return table


def _ion_type(symbol: str, charge: int) -> str:
    """Amber ion type name: ``Nd3+``, ``Na+``, ``Cl-``."""
    magnitude = "" if abs(charge) == 1 else str(abs(charge))
    return f"{symbol}{magnitude}{'+' if charge > 0 else '-'}"


def _load_tables(water_model: str) -> dict[str, dict]:
    """Polarizability, LJ and ion-water C4 of the water model, keyed by ion type."""
    from parmed.tools.add1264 import DEFAULT_C4_PARAMS

    files = _FRCMOD_FILES[water_model]
    parm_dir = _leap_parm_dir(files)
    lj: dict[str, tuple[float, float]] = {}
    for name in files:
        lj.update(_read_frcmod_lj(parm_dir / name))
    c4 = {}
    for key, value in DEFAULT_C4_PARAMS[water_model.upper()].items():   # "Nd3", "Cl-1"
        symbol = key.rstrip("-0123456789")
        c4[_ion_type(symbol, int(key[len(symbol):]))] = value
    return {"polarizability": _read_polarizabilities(parm_dir / POLARIZABILITY_FILE), "lj": lj, "c4": c4}


def _require_parameters(kinds: Any, tables: dict[str, dict], water_model: str) -> None:
    missing = sorted(kind for kind in kinds if any(kind not in table for table in tables.values()))
    if missing:
        raise Ion1264Error(
            code="ion_1264_parameters_unavailable",
            message=f"No 12-6-4 parameters for {', '.join(missing)} in {water_model} water.",
            next_action=_NEW_NODE,
        )


def _amber_atom_types(forcefield: Any, topology: Any, residue_templates: dict) -> list[str]:
    """Amber atom type of every atom, as the ForceField just assigned it.

    OpenMM does not keep the assignment on the System, so the template match of
    ``createSystem`` is repeated. Call after it, when generated ligand
    templates are registered.
    """
    from openmm.app import ForceField

    data = ForceField._SystemData(topology)
    forcefield._matchAllResiduesToTemplates(data, topology, residue_templates, False)
    types = []
    for atom in data.atoms:
        # The class carries the Amber type, prefixed with its XML family
        # ("protein-XC"). The type name does not: ff19SB calls a backbone CA
        # "cmap-ASP-CA", and CA is the aromatic carbon in the Amber table.
        name = forcefield._atomTypes[data.atomType[atom]].atomClass.split("-", 1)[-1]
        if atom.residue.name in _WATER_RESNAMES:
            element = atom.element.symbol if atom.element is not None else None
            name = {"O": "OW", "H": "HW", None: "EP"}[element]
        types.append(name)
    return types


def apply_ion_1264(
    system: Any,
    topology: Any,
    forcefield: Any,
    *,
    water_model: str,
    residue_templates: dict | None = None,
) -> dict:
    """Convert ``system`` in place to the 12-6-4 ion model; return a report.

    Every bare ion is converted, the monovalent salt included: the published
    sets are fitted per water model as a whole. A bare ion is any charged
    one-atom residue, whatever its name: OpenMM matches those by element, so a
    name list would leave ``YT3`` or ``IOD`` on 12-6 unnoticed. The System is
    not touched when :class:`Ion1264Error` is raised.
    """
    import openmm
    from openmm import unit

    nonbonded = [f for f in system.getForces() if isinstance(f, openmm.NonbondedForce)]
    if len(nonbonded) != 1 or any(isinstance(f, openmm.CustomNonbondedForce) for f in system.getForces()):
        raise Ion1264Error(
            code="ion_1264_unsupported_system",
            message="12-6-4 needs a System whose LJ lives in exactly one NonbondedForce.",
            next_action=_NEW_NODE,
        )
    nb = nonbonded[0]

    ions: dict[int, str] = {}
    for residue in topology.residues():
        atoms_of_residue = list(residue.atoms())
        if len(atoms_of_residue) != 1 or atoms_of_residue[0].element is None:
            continue
        (atom,) = atoms_of_residue
        charge = round(nb.getParticleParameters(atom.index)[0].value_in_unit(unit.elementary_charge))
        if charge:
            ions[atom.index] = _ion_type(atom.element.symbol, charge)
    if not ions:
        raise Ion1264Error(
            code="ion_1264_no_ions",
            message="ion_lj_model='12-6-4' was requested but the system holds no bare ion.",
            next_action=_NEW_NODE,
        )
    tables = _load_tables(water_model)
    _require_parameters(set(ions.values()), tables, water_model)
    polarizability = tables["polarizability"]
    parameters = {
        kind: {
            "rmin_half_angstrom": tables["lj"][kind][0], "epsilon_kcal_mol": tables["lj"][kind][1],
            "c4_water_kcal_mol_angstrom4": tables["c4"][kind],
        }
        for kind in sorted(set(ions.values()))
    }

    types = _amber_atom_types(forcefield, topology, residue_templates or {})
    atoms = list(topology.atoms())
    unknown: dict[str, str] = {}
    for index, name in enumerate(types):
        if index not in ions and name not in polarizability:
            unknown.setdefault(name, f"{atoms[index].residue.name}:{atoms[index].name}")
    if unknown:
        raise Ion1264Error(
            code="ion_1264_polarizability_unknown",
            message=f"{POLARIZABILITY_FILE} lists no polarizability for atom type(s) "
            + ", ".join(f"{name} ({where})" for name, where in sorted(unknown.items())) + ".",
            next_action=_NEW_NODE,
        )

    # a is the ion's C4 per unit polarizability (0 off the ions), p the
    # polarizability, kind an id that marks two ions of the same species.
    force = openmm.CustomNonbondedForce(
        "-(a1*p2+a2*p1)*(1-0.5*delta(kind1-kind2))/r^4"
    )
    force.setName(FORCE_NAME)
    for name in ("a", "p", "kind"):
        force.addPerParticleParameter(name)
    kind_id = {kind: n for n, kind in enumerate(parameters, start=1)}
    for index, name in enumerate(types):
        kind = ions.get(index)
        if kind is None:
            force.addParticle([0.0, polarizability[name], 0])
            continue
        values = parameters[kind]
        force.addParticle([
            values["c4_water_kcal_mol_angstrom4"] * _C4_TO_NM / WATER_POLARIZABILITY,
            polarizability[kind], kind_id[kind],
        ])
        nb.setParticleParameters(
            index, nb.getParticleParameters(index)[0],
            values["rmin_half_angstrom"] * _RMIN_HALF_TO_SIGMA_NM,
            values["epsilon_kcal_mol"] * _KCAL,
        )
    for n in range(nb.getNumExceptions()):
        i, j, *_ = nb.getExceptionParameters(n)
        force.addExclusion(i, j)
    force.addInteractionGroup(sorted(ions), range(system.getNumParticles()))
    if nb.usesPeriodicBoundaryConditions():
        force.setNonbondedMethod(force.CutoffPeriodic)
        force.setCutoffDistance(nb.getCutoffDistance())
        force.setUseLongRangeCorrection(True)
    system.addForce(force)

    counts: dict[str, int] = {}
    for kind in ions.values():
        counts[kind] = counts.get(kind, 0) + 1
    return {
        "model": "12-6-4",
        "water_model": water_model,
        "ion_counts": counts,
        "ion_parameters": parameters,
        "parameter_files": [*_FRCMOD_FILES[water_model], POLARIZABILITY_FILE],
        "c4_source": "parmed.tools.add1264.DEFAULT_C4_PARAMS",
    }
