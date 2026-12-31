"""Shared positional-restraint atom selection for simulation nodes."""

import json
import math
import re
from pathlib import Path
from typing import Any, Optional

from mdclaw.chemistry_constants import is_bare_ion_residue, is_water_residue


RESTRAINT_SELECTIONS = ("solute_heavy", "CA", "backbone", "heavy")
_DISTANCE_RESTRAINT_FIELDS = {
    "name",
    "selection_group1",
    "selection_group2",
    "force_constant_kj_mol_nm2",
    "target_distance_nm",
}
_DISTANCE_RESTRAINT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_BACKBONE_NAMES = {"N", "CA", "C", "O"}
# Kept crystal waters have a prep component too. They remain solvent.
_SOLUTE_COMPONENT_TYPES = {"protein", "nucleic", "glycan", "ligand", "ion"}
# Used only when prep provenance is unavailable. The canonical path selects
# prep-derived chains by index and therefore does not classify residue names.
_COMMON_LIPID_RESNAMES = {
    "PA", "PC", "PE", "PGR", "PG", "PS", "PSER", "OL",
    "POPC", "POPE", "POPG", "POPS", "DOPC", "DOPE", "DOPG", "DOPS",
    "DPPC", "DPPE", "DPPG", "DMPC", "DSPC", "DLPC", "CHL", "CHL1",
}


class DistanceRestraintError(RuntimeError):
    """Structured validation error for declarative distance restraints."""

    def __init__(self, *, code: str, message: str):
        super().__init__(message)
        self.code = code


def normalize_distance_restraints(
    distance_restraints: Optional[list[dict]],
) -> Optional[list[dict]]:
    """Validate and normalize the topology-independent restraint schema."""
    if distance_restraints is None:
        return None
    if not isinstance(distance_restraints, list) or not distance_restraints:
        raise DistanceRestraintError(
            code="distance_restraints_invalid",
            message="distance_restraints must be a non-empty list of objects.",
        )

    normalized: list[dict] = []
    names: set[str] = set()
    for index, item in enumerate(distance_restraints):
        if not isinstance(item, dict):
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=f"distance_restraints[{index}] must be an object.",
            )
        missing = _DISTANCE_RESTRAINT_FIELDS - set(item)
        unknown = set(item) - _DISTANCE_RESTRAINT_FIELDS
        if missing or unknown:
            details = []
            if missing:
                details.append("missing " + ", ".join(sorted(missing)))
            if unknown:
                details.append("unknown " + ", ".join(sorted(unknown)))
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=f"distance_restraints[{index}] has " + "; ".join(details) + ".",
            )

        name = item["name"]
        if not isinstance(name, str) or not _DISTANCE_RESTRAINT_NAME_RE.fullmatch(name):
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=(
                    f"distance_restraints[{index}].name must match "
                    "[A-Za-z][A-Za-z0-9_]*."
                ),
            )
        if name in names:
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=f"distance restraint name {name!r} is duplicated.",
            )
        names.add(name)

        selections = {}
        for key in ("selection_group1", "selection_group2"):
            value = item[key]
            if not isinstance(value, str) or not value.strip():
                raise DistanceRestraintError(
                    code="distance_restraints_invalid",
                    message=f"distance_restraints[{index}].{key} must be a non-empty string.",
                )
            selections[key] = value.strip()

        force_constant = item["force_constant_kj_mol_nm2"]
        target_distance = item["target_distance_nm"]
        if (
            isinstance(force_constant, bool)
            or not isinstance(force_constant, (int, float))
            or not math.isfinite(float(force_constant))
            or float(force_constant) <= 0.0
        ):
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=(
                    f"distance_restraints[{index}].force_constant_kj_mol_nm2 "
                    "must be finite and greater than 0."
                ),
            )
        if (
            isinstance(target_distance, bool)
            or not isinstance(target_distance, (int, float))
            or not math.isfinite(float(target_distance))
            or float(target_distance) < 0.0
        ):
            raise DistanceRestraintError(
                code="distance_restraints_invalid",
                message=(
                    f"distance_restraints[{index}].target_distance_nm must be "
                    "finite and greater than or equal to 0."
                ),
            )

        normalized.append({
            "name": name,
            **selections,
            "force_constant_kj_mol_nm2": float(force_constant),
            "target_distance_nm": float(target_distance),
        })
    return normalized


def distance_restraint_signature(
    distance_restraints: Optional[list[dict]],
) -> Optional[dict]:
    """Return the reproducibility signature for declarative distance bias."""
    normalized = normalize_distance_restraints(distance_restraints)
    if normalized is None:
        return None
    return {
        "kind": "openmm_centroid_distance_restraints",
        "mass_weighting": "physical_element",
        "restraints": normalized,
    }


def resolve_centroid_groups(
    topology,
    normalized: list[dict],
    *,
    n_particles: Optional[int] = None,
) -> list[tuple[list[int], list[float], list[int], list[float]]]:
    """Resolve the two mdtraj selections of every normalized restraint into
    ``(group1, weights1, group2, weights2)`` with physical elemental masses.

    Shared by the per-window umbrella route (``load_distance_restraints``)
    and any other tool that biases the same centre-of-mass distance."""
    import mdtraj as md
    from openmm.unit import dalton

    mdtraj_topology = md.Topology.from_openmm(topology)
    if n_particles is not None and mdtraj_topology.n_atoms != n_particles:
        raise DistanceRestraintError(
            code="distance_restraint_topology_mismatch",
            message=(
                f"topology.pdb has {mdtraj_topology.n_atoms} atoms but system.xml "
                f"has {n_particles} particles."
            ),
        )

    topology_atoms = list(topology.atoms())
    groups: list[tuple[list[int], list[float], list[int], list[float]]] = []
    for item in normalized:
        selected: list[list[int]] = []
        selected_weights: list[list[float]] = []
        for key in ("selection_group1", "selection_group2"):
            try:
                indices = [int(value) for value in mdtraj_topology.select(item[key])]
            except Exception as exc:
                raise DistanceRestraintError(
                    code="distance_restraint_selection_invalid",
                    message=(
                        f"distance restraint {item['name']!r} has an invalid "
                        f"{key}: {exc}"
                    ),
                ) from exc
            if not indices:
                raise DistanceRestraintError(
                    code="restraint_selection_empty",
                    message=(
                        f"distance restraint {item['name']!r} {key}={item[key]!r} "
                        "matched zero atoms."
                    ),
                )
            selected_residues = {
                topology_atoms[atom_index].residue.index:
                topology_atoms[atom_index].residue
                for atom_index in indices
            }
            water_count = sum(_is_water(residue) for residue in selected_residues.values())
            ion_count = sum(_is_ion(residue) for residue in selected_residues.values())
            if water_count or ion_count:
                raise DistanceRestraintError(
                    code="distance_restraints_invalid",
                    message=(
                        f"distance restraint {item['name']!r} {key} matched "
                        f"{water_count} water residue(s) and {ion_count} "
                        "bare-ion residue(s). On a solvated topology, use "
                        "resid rather than resSeq so wrapped/reused PDB residue "
                        "numbers cannot select solvent."
                    ),
                )
            weights = [
                (
                    topology_atoms[atom_index].element.mass.value_in_unit(dalton)
                    if topology_atoms[atom_index].element is not None
                    else 0.0
                )
                for atom_index in indices
            ]
            if sum(weights) <= 0.0:
                raise DistanceRestraintError(
                    code="distance_restraints_invalid",
                    message=(
                        f"distance restraint {item['name']!r} {key} has zero "
                        "total particle mass."
                    ),
                )
            selected.append(indices)
            selected_weights.append(weights)
        overlap = sorted(set(selected[0]) & set(selected[1]))
        if overlap:
            raise DistanceRestraintError(
                code="distance_restraint_groups_overlap",
                message=(
                    f"distance restraint {item['name']!r} groups overlap at "
                    f"{len(overlap)} atoms; use disjoint groups."
                ),
            )
        groups.append((
            selected[0], selected_weights[0], selected[1], selected_weights[1]
        ))

    return groups


def groups_share_molecule(topology, group1, group2) -> bool:
    """True when every atom of both groups belongs to one bonded molecule."""
    import mdtraj as md

    mdtop = md.Topology.from_openmm(topology)
    if mdtop.n_bonds == 0:
        return False  # no bonds: every atom is its own molecule (mdtraj refuses to guess)
    wanted = set(int(i) for i in group1) | set(int(i) for i in group2)
    for molecule in mdtop.find_molecules():
        members = {atom.index for atom in molecule}
        if wanted & members:
            return wanted <= members
    return False


def distance_cv_periodicity(*, system, topology, groups, is_periodic, max_target_nm, label):
    """Decide whether a centre-of-mass distance is evaluated with the minimum
    image, and refuse targets the minimum image cannot represent.

    An intramolecular distance is evaluated on the raw (unwrapped) positions:
    OpenMM never wraps the Context positions of a bonded molecule, so the
    direct distance is exact at any length, whereas the minimum image folds
    back at half the box (a 6.6 nm box turned a 4.0 nm extended peptide into a
    2.6 nm "distance" and an umbrella pulled it further apart).  A distance
    between molecules needs the minimum image and is therefore only defined
    up to half the shortest box vector; a larger target is refused.
    """
    periodic = bool(is_periodic)
    if periodic and all(groups_share_molecule(topology, g1, g2) for g1, _, g2, _ in groups):
        periodic = False
    if periodic:
        try:
            box = system.getDefaultPeriodicBoxVectors()
            from openmm.unit import nanometer
            half = 0.5 * min(v[i].value_in_unit(nanometer) for i, v in enumerate(box))
        except Exception:  # noqa: BLE001
            half = None
        if half is not None and max_target_nm is not None and max_target_nm > half:
            raise DistanceRestraintError(
                code="distance_restraint_exceeds_half_box",
                message=(
                    f"{label}: a distance between molecules is a minimum-image distance and is only "
                    f"defined up to half the box ({half:.2f} nm), but a target of {max_target_nm:.2f} nm "
                    "was requested. Solvate with a larger box or restrict the targets."
                ),
            )
    return periodic


def load_distance_restraints(
    *,
    system,
    topology,
    distance_restraints: list[dict],
    is_periodic: bool,
) -> dict:
    """Build one native OpenMM harmonic COM-distance bias force."""
    import numpy as np
    from openmm import CustomCentroidBondForce

    normalized = normalize_distance_restraints(distance_restraints)
    groups = resolve_centroid_groups(
        topology, normalized, n_particles=system.getNumParticles()
    )

    force = CustomCentroidBondForce(
        2, "0.5*k*(distance(g1,g2)-r0)^2"
    )
    force.addPerBondParameter("k")
    force.addPerBondParameter("r0")
    periodic = distance_cv_periodicity(
        system=system, topology=topology, groups=groups, is_periodic=is_periodic,
        max_target_nm=max(item["target_distance_nm"] for item in normalized),
        label="distance_restraints",
    )
    force.setUsesPeriodicBoundaryConditions(periodic)
    for item, group in zip(normalized, groups):
        group1, weights1, group2, weights2 = group
        # Use physical elemental masses rather than the System particle masses:
        # HMR changes both hydrogen and bonded-heavy-atom masses, but the
        # scientific COM coordinate must not change when HMR is enabled.
        group1_id = force.addGroup(group1, weights1)
        group2_id = force.addGroup(group2, weights2)
        force.addBond(
            [group1_id, group2_id],
            [item["force_constant_kj_mol_nm2"], item["target_distance_nm"]],
        )

    def _evaluator(positions_np, box_np):
        values = {}
        for item, group in zip(normalized, groups):
            group1, weights1, group2, weights2 = group
            center1 = np.average(positions_np[group1], axis=0, weights=weights1)
            center2 = np.average(positions_np[group2], axis=0, weights=weights2)
            displacement = center2 - center1
            if periodic and box_np is not None:
                fractional = displacement @ np.linalg.inv(box_np)
                displacement -= np.rint(fractional) @ box_np
            values[item["name"]] = float(np.linalg.norm(displacement))
        return values

    signature = distance_restraint_signature(normalized)
    signature["minimum_image"] = periodic
    return {
        "forces": [force],
        "minimum_image": periodic,
        "evaluator": _evaluator,
        "cv_names": [item["name"] for item in normalized],
        "kind": signature["kind"],
        "signature": signature,
        "restraints": normalized,
    }


def _is_heavy_atom(atom) -> bool:
    return atom.element is not None and atom.element.symbol != "H"


def _is_water(residue) -> bool:
    # Serialized topologies may retain solvent aliases and virtual sites.
    # A ligand with the same residue name must still be selectable.
    return is_water_residue(residue.name, (
        atom.element.symbol if atom.element is not None else "" for atom in residue.atoms()
    ))


def _is_ion(residue) -> bool:
    atoms = list(residue.atoms())
    symbol = atoms[0].element.symbol if len(atoms) == 1 and atoms[0].element else ""
    charge = getattr(atoms[0], "formalCharge", None) if len(atoms) == 1 else None
    return is_bare_ion_residue(residue.name, len(atoms), element=symbol, formal_charge=charge)


def _is_legacy_solute_atom(atom) -> bool:
    residue = atom.residue
    return not _is_water(residue) and not _is_ion(residue)


def _component_label(component: dict[str, Any]) -> str:
    component_type = (
        component.get("source_chain_type")
        or component.get("prepared_fragment_role")
        or "unknown"
    )
    if component_type == "nucleic":
        return str(component.get("source_nucleic_subtype") or "nucleic").lower()
    if component_type == "ion":
        return "structural_ion"
    return str(component_type)


def _load_component_map(path: Optional[str]) -> tuple[list[dict], list[str]]:
    """Solute components from prep, in prep's own atom order."""
    if not path:
        return [], []
    try:
        payload = json.loads(Path(path).read_text())
        components = [
            component
            for component in payload.get("components", [])
            if (
                component.get("source_chain_type")
                or component.get("prepared_fragment_role")
            ) in _SOLUTE_COMPONENT_TYPES
        ]
        components.sort(key=lambda c: int(c.get("atom_index_start") or 0))
        return components, []
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return [], [f"Could not read prep chain_identity_map: {exc}"]


def select_restraint_atoms(
    topology,
    selection: str,
    *,
    chain_identity_map_file: Optional[str] = None,
) -> dict[str, Any]:
    """Return atom indices and provenance for a restraint selection."""
    if selection not in RESTRAINT_SELECTIONS:
        raise ValueError(f"Unknown restraint selection: {selection}")

    if selection == "solute_heavy":
        components, warnings = _load_component_map(chain_identity_map_file)
        if components:
            # Address components by their prep atom-index range, not by chain
            # index. Topology generation does not preserve prep's chain
            # decomposition: when Pablo identifies every residue it emits each
            # ACE/NME cap as a chain of its own, and when it falls back to
            # PDBFile it does not. Chain index N in prep is then a different
            # molecule in the built topology -- and the failure is silent,
            # because the wrong chains still yield plausible-looking counts.
            # Solute atoms keep prep's order and lead the topology (solvent and
            # its virtual sites are appended), so the ranges do carry over.
            atoms = list(topology.atoms())
            indices: list[int] = []
            counts: dict[str, int] = {}
            for component in components:
                start = component.get("atom_index_start")
                end = component.get("atom_index_end_exclusive")
                if start is None or end is None:
                    warnings.append(
                        "prep chain_identity_map component "
                        f"{component.get('component_id')} carries no atom range"
                    )
                    continue
                start, end = int(start), int(end)
                if end > len(atoms):
                    warnings.append(
                        "prep chain_identity_map component "
                        f"{component.get('component_id')} ends at atom {end}, "
                        f"past the {len(atoms)}-atom topology"
                    )
                    continue
                label = _component_label(component)
                for atom in atoms[start:end]:
                    if _is_water(atom.residue):
                        warnings.append(
                            "prep chain_identity_map component "
                            f"{component.get('component_id')} covers solvent at "
                            f"atom {atom.index}; solute atom order did not carry "
                            "over to the built topology"
                        )
                        break
                    if _is_heavy_atom(atom):
                        indices.append(atom.index)
                        counts[label] = counts.get(label, 0) + 1
            return {
                "success": True,
                "atom_indices": indices,
                "counts_by_component": counts,
                "selection_source": "prep_chain_identity_map",
                "warnings": warnings,
                "errors": [],
            }

        warnings.append(
            "prep chain_identity_map is unavailable; structural and solvent "
            "ions cannot be distinguished, so ions are excluded"
        )
        indices = []
        for atom in topology.atoms():
            resname = atom.residue.name.strip().upper()
            if resname in _COMMON_LIPID_RESNAMES:
                continue
            if not _is_legacy_solute_atom(atom) or not _is_heavy_atom(atom):
                continue
            indices.append(atom.index)
        return {
            "success": True,
            "atom_indices": indices,
            "counts_by_component": {"unclassified_solute": len(indices)},
            "selection_source": "topology_fallback",
            "warnings": warnings,
            "errors": [],
        }

    indices = []
    for atom in topology.atoms():
        if not _is_legacy_solute_atom(atom):
            continue
        if selection == "heavy":
            if not _is_heavy_atom(atom):
                continue
        elif selection == "CA":
            if atom.name != "CA":
                continue
        elif atom.name not in _BACKBONE_NAMES:
            continue
        indices.append(atom.index)
    return {
        "success": True,
        "atom_indices": indices,
        "counts_by_component": {"legacy_solute": len(indices)},
        "selection_source": "legacy_selection",
        "warnings": [],
        "errors": [],
    }


def select_lipid_headgroup_anchors(topology) -> dict[str, Any]:
    """Phosphorus atoms of the lipid headgroups, for a flat-bilayer restraint.

    Minimisation and the first thermalisation exist to close what assembly left
    open: the gap where lipids were carved away from the solute, the seams
    between stacked water slabs, the thin few angstroms at each end of the
    cell. A bilayer with nothing holding it can answer that by bending or
    thinning into those spaces instead, and the picture that would show it is
    the one whose defects took a day to find.

    Restraining the headgroup phosphorus in z alone is what CHARMM-GUI's
    membrane protocol does, and it is the restraint that matches the intent:
    the bilayer keeps its thickness and stays flat, while lipids remain free to
    move in the membrane plane and pack back around the solute — which is the
    relaxation being asked for. A full positional restraint on lipid heavy
    atoms would stop that too.

    Sterols carry no phosphorus and are not anchors; they follow the
    phospholipids they sit between.
    """
    from mdclaw.solvation.constants import lipid21_template_contract

    contract = lipid21_template_contract()
    head_names = {name.upper() for name in contract.head_names}
    whole_names = {name.upper() for name in contract.full_names}
    indices: list[int] = []
    for atom in topology.atoms():
        if atom.element is None or atom.element.symbol != "P":
            continue
        resname = atom.residue.name.strip().upper()
        if resname in head_names or resname in whole_names:
            indices.append(atom.index)
    return {
        "atom_indices": indices,
        "count": len(indices),
        "selection": "lipid_headgroup_phosphorus",
    }
