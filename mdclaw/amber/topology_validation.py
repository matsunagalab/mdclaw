"""Final artifact validation for Amber/OpenMM topology builds."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Optional


def _unique_messages(messages: list[str]) -> list[str]:
    """Preserve order while dropping duplicate diagnostic messages."""
    seen: set[str] = set()
    unique: list[str] = []
    for message in messages:
        if message in seen:
            continue
        seen.add(message)
        unique.append(message)
    return unique


def _is_sg_atom(atom: Any) -> bool:
    return (getattr(atom, "name", "") or "").upper() == "SG"


def _sg_sg_topology_bond_pairs(topology: Any) -> set[tuple[int, int]]:
    """Return topology atom-index pairs for final SG-SG covalent bonds."""
    pairs: set[tuple[int, int]] = set()
    for atom1, atom2 in topology.bonds():
        if _is_sg_atom(atom1) and _is_sg_atom(atom2):
            pairs.add(tuple(sorted((int(atom1.index), int(atom2.index)))))
    return pairs


def _count_system_harmonic_bonds_for_pairs(
    system: Any,
    atom_pairs: set[tuple[int, int]],
) -> int:
    """Count HarmonicBondForce terms that correspond to topology atom pairs."""
    if not atom_pairs:
        return 0
    count = 0
    for force in system.getForces():
        if type(force).__name__ != "HarmonicBondForce":
            continue
        for index in range(force.getNumBonds()):
            atom1, atom2, *_ = force.getBondParameters(index)
            pair = tuple(sorted((int(atom1), int(atom2))))
            if pair in atom_pairs:
                count += 1
    return count


def _expected_disulfide_count(
    disulfide_bonds: Optional[list[dict[str, Any]]],
) -> int:
    """Return requested disulfide count from raw or resolved plan records."""
    if not disulfide_bonds:
        return 0
    count = 0
    for entry in disulfide_bonds:
        topology_residues = entry.get("topology_residues")
        if isinstance(topology_residues, list) and topology_residues:
            count += len(topology_residues)
        elif entry.get("status") == "emitted_duplicate":
            continue
        else:
            count += 1
    return count


def _validate_final_disulfides(
    *,
    topology: Any,
    system: Any,
    disulfide_bonds: Optional[list[dict[str, Any]]],
    manual_added_count: int,
    positions: Any = None,
) -> dict[str, Any]:
    """Validate disulfides against final topology and System, not patch logs."""
    from mdclaw.amber.disulfide_contract import (
        DisulfidePlanError, resolve_disulfides, sulfur_chemistry_errors,
        unbonded_disulfide_geometry_errors,
    )
    topology_pairs = _sg_sg_topology_bond_pairs(topology)
    errors = sulfur_chemistry_errors(topology)
    unbonded_geometry = (
        unbonded_disulfide_geometry_errors(topology, positions, disulfide_bonds)
        if positions is not None else [])
    errors.extend(f"unbonded_disulfide_geometry: {item}" for item in unbonded_geometry)
    try:
        expected_pairs = {tuple(sorted((a.index, b.index)))
                          for a, b in resolve_disulfides(topology, disulfide_bonds)}
    except DisulfidePlanError as exc:
        errors.append(str(exc))
        expected_pairs = set()
    expected_count = len(expected_pairs)
    system_pairs = set()
    for force in system.getForces():
        if type(force).__name__ == "HarmonicBondForce":
            for index in range(force.getNumBonds()):
                a, b, *_ = force.getBondParameters(index)
                system_pairs.add(tuple(sorted((int(a), int(b)))))
    for index in range(system.getNumConstraints()):
        a, b, _ = system.getConstraintParameters(index)
        system_pairs.add(tuple(sorted((int(a), int(b)))))
    system_harmonic_count = _count_system_harmonic_bonds_for_pairs(system, topology_pairs)
    missing_topology = expected_pairs - topology_pairs
    missing_system = (expected_pairs | topology_pairs) - system_pairs
    if errors or missing_topology or missing_system:
        status = "failed"
    elif disulfide_bonds or topology_pairs:
        status = "passed"
    else:
        status = "not_requested"
    notes: list[str] = []
    if (
        expected_count
        and manual_added_count != expected_count
        and status == "passed"
    ):
        notes.append(
            "Manual disulfide add count differed from the requested count, "
            "but final topology/System validation observed the requested "
            "SG-SG bonds; the manual-add count is non-authoritative."
        )
    return {
        "status": status,
        "expected_count": expected_count,
        "chemistry_errors": errors,
        "unbonded_disulfide_geometry": unbonded_geometry,
        "missing_topology_pairs": sorted(missing_topology),
        "missing_system_pairs": sorted(missing_system),
        "requested_atom_pairs": sorted(expected_pairs),
        "manual_added_count": manual_added_count,
        "observed_topology_sg_sg_bond_count": len(topology_pairs),
        "observed_system_harmonic_sg_sg_bond_count": system_harmonic_count,
        "non_authoritative_notes": notes,
    }


_AMBER_VARIANT_ATOM_CONTRACTS = {
    "ASH": {"required": {"HD2"}, "forbidden": set()},
    "GLH": {"required": {"HE2"}, "forbidden": set()},
    "LYN": {"required": set(), "forbidden": {"HZ3"}},
    "CYM": {"required": set(), "forbidden": {"HG"}},
    # A disulfide cysteine is not a titration state, but it goes through the
    # same substitute-and-restore and so needs the same contract: without it a
    # CYX carrying HG validated as passed with an empty forbidden list, while
    # the identical residue named CYM failed on the same atom.
    "CYX": {"required": set(), "forbidden": {"HG"}},
}


def _validate_final_protonation_variants(
    *,
    topology: Any,
    restore_report: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """Validate each restored variant by exact site, uniqueness, and H pattern."""
    restore_report = restore_report or {
        "expected_count": 0,
        "restored_count": 0,
        "records": [],
    }
    expected_count = int(restore_report.get("expected_count") or 0)
    restored_count = int(restore_report.get("restored_count") or 0)
    topology_residues = list(topology.residues())
    records = []
    for requested in restore_report.get("records") or []:
        variant = requested.get("variant")
        candidates = [
            residue
            for residue in topology_residues
            if str(getattr(residue.chain, "id", "") or "").strip()
            == str(requested.get("chain") or "").strip()
            and str(residue.id) == str(requested.get("resnum"))
            and (requested.get("icode") is None or
                 str(getattr(residue, "insertionCode", "") or "").strip() ==
                 str(requested["icode"]).strip())
            and residue.name == variant
        ]
        contract = _AMBER_VARIANT_ATOM_CONTRACTS.get(
            variant,
            {"required": set(), "forbidden": set()},
        )
        atom_names = (
            {atom.name for atom in candidates[0].atoms()}
            if len(candidates) == 1
            else set()
        )
        missing_atoms = sorted(contract["required"] - atom_names)
        forbidden_atoms_present = sorted(contract["forbidden"] & atom_names)
        passed = (
            requested.get("restored") is True
            and len(candidates) == 1
            and not missing_atoms
            and not forbidden_atoms_present
        )
        records.append({
            **requested,
            "final_candidate_count": len(candidates),
            "required_atoms": sorted(contract["required"]),
            "forbidden_atoms": sorted(contract["forbidden"]),
            "missing_atoms": missing_atoms,
            "forbidden_atoms_present": forbidden_atoms_present,
            "status": "passed" if passed else "failed",
        })
    if expected_count == 0:
        status = "not_requested"
    elif (
        restored_count == expected_count
        and len(records) == expected_count
        and all(record["status"] == "passed" for record in records)
    ):
        status = "passed"
    else:
        status = "failed"
    return {
        "status": status,
        "expected_count": expected_count,
        "restored_count": restored_count,
        "validated_count": sum(record["status"] == "passed" for record in records),
        "records": records,
    }


def _build_topology_validation_report(
    *,
    topology: Any,
    system: Any,
    position_count: int,
    minimization: dict[str, Any],
    box_dimensions: Optional[dict[str, float]],
    canon_implicit: Optional[str],
    pablo_used: bool,
    pablo_guardrail_codes: list[str],
    patch_summary: dict[str, Any],
    disulfide_bonds: Optional[list[dict[str, Any]]],
    manual_disulfide_added_count: int,
    amber_variant_restore: Optional[dict[str, Any]],
    non_authoritative_notes: list[str],
    positions: Any = None,
) -> dict[str, Any]:
    """Build an agent-facing validation report from final artifacts."""
    topology_atom_count = int(topology.getNumAtoms())
    system_particle_count = int(system.getNumParticles())
    force_classes = sorted({type(force).__name__ for force in system.getForces()})
    virtual_site_count = sum(
        1
        for index in range(system_particle_count)
        if system.isVirtualSite(index)
    )
    periodic_box_present = topology.getPeriodicBoxVectors() is not None
    core = {
        "status": "passed"
        if (
            topology_atom_count == system_particle_count == position_count
            and bool(minimization.get("energy_is_finite"))
            and bool(minimization.get("positions_are_finite"))
        )
        else "failed",
        "topology_atom_count": topology_atom_count,
        "system_particle_count": system_particle_count,
        "state_position_count": position_count,
        "atom_count_preserved": (
            topology_atom_count == system_particle_count == position_count
        ),
        "energy_is_finite": bool(minimization.get("energy_is_finite")),
        "positions_are_finite": bool(minimization.get("positions_are_finite")),
        "periodic_box_expected": bool(box_dimensions),
        "periodic_box_present": periodic_box_present,
        "implicit_solvent_requested": canon_implicit,
        "force_classes": force_classes,
        "virtual_site_count": virtual_site_count,
    }
    disulfides = _validate_final_disulfides(
        topology=topology,
        system=system,
        disulfide_bonds=disulfide_bonds,
        manual_added_count=manual_disulfide_added_count,
        positions=positions,
    )
    protonation_variants = _validate_final_protonation_variants(
        topology=topology,
        restore_report=amber_variant_restore,
    )
    status = "passed"
    if (
        core["status"] != "passed"
        or disulfides["status"] == "failed"
        or protonation_variants["status"] == "failed"
    ):
        status = "failed"
    return {
        "schema_version": "1.0",
        "status": status,
        "source": "final_openmm_topology_system_state",
        "core": core,
        "loader": {
            "used_pablo": bool(pablo_used),
            "guardrail_codes": list(pablo_guardrail_codes or []),
            "status": "pablo" if pablo_used else "fallback_validated",
        },
        "patches": patch_summary,
        "disulfides": disulfides,
        "protonation_variants": protonation_variants,
        "non_authoritative_notes": _unique_messages(non_authoritative_notes),
    }


def ion_conservation_refusal(expected: Counter, topology: Any, *, system: Any = None) -> Optional[dict]:
    """Check loaded elements and counts, then each actual particle charge.

    Comparing a set of names or only the total charge would miss a lost
    copy of one ion or compensating charge changes on two different atoms.
    """
    from openmm import NonbondedForce, unit
    from mdclaw.chemistry_constants import BARE_ION_CHARGES, standard_bare_ion_name

    charges = {name: charge for name, _, charge in expected}
    observed = Counter()
    if system is not None:
        forces = [f for f in system.getForces() if isinstance(f, NonbondedForce)]
    for residue in topology.residues():
        canonical = standard_bare_ion_name(residue.name)
        if canonical is None and residue.name not in charges:
            continue
        atoms = list(residue.atoms())
        if len(atoms) != 1:
            continue
        atom = atoms[0]
        symbol = atom.element.symbol if atom.element else None
        name = canonical or residue.name
        charge = BARE_ION_CHARGES[canonical] if canonical else charges[name]
        if system is not None:
            if len(forces) != 1 or atom.index >= forces[0].getNumParticles():
                charge = None
            else:
                q = forces[0].getParticleParameters(atom.index)[0].value_in_unit(unit.elementary_charge)
                if not math.isclose(q, charge, abs_tol=1e-7):
                    charge = q
        observed[name, symbol, charge] += 1
    if observed == expected:
        return None
    stage = "System creation" if system is not None else "Topology loading"
    return {
        "success": False,
        "code": "topology_validation_failed",
        "errors": [f"{stage} changed the input ions (name, element, charge in e). "
                   f"Missing: {dict(expected - observed)}. Unexpected: {dict(observed - expected)}."],
        "next_action": "Check the ion positions, elements and oxidation states in the PDB "
                       "and verify the matching force-field templates before rebuilding.",
    }


def _residue_address(r):
    return str(r.chain.id or "").strip(), str(r.id), str(getattr(r, "insertionCode", "") or "").strip()


def heavy_atom_inventory(topology: Any):
    """Count heavy-atom identities, including multiplicity and insertion codes."""
    from mdclaw._topology_pablo import is_topology_water
    from mdclaw.chemistry_constants import AMBER_RESTORED_VARIANT_BASES

    aliases = {**AMBER_RESTORED_VARIANT_BASES,
               **dict.fromkeys(("HID", "HIE", "HIP", "HSD", "HSE", "HSP"), "HIS")}
    return Counter(
        (*_residue_address(r), "HOH" if is_topology_water(r) else aliases.get(r.name, r.name), a.name)
        for r in topology.residues() for a in r.atoms()
        if a.element is not None and a.element.atomic_number > 1
    )


def _water_oxygen_sites(topology, positions):
    """Keep residue order and coordinates, including duplicate water numbers."""
    import numpy as np
    from openmm import unit
    from mdclaw._topology_pablo import is_topology_water

    oxygens = [a for r in topology.residues() if is_topology_water(r)
               for a in r.atoms() if a.element and a.element.atomic_number == 8]
    xyz = np.asarray(positions.value_in_unit(unit.nanometer))
    return [(a.residue.index, _residue_address(a.residue)) for a in oxygens], xyz[[a.index for a in oxygens]]


def validate_loader_conservation(reference: Any, loaded: Any, *, reference_positions: Any,
                                 loaded_positions: Any, expected_water_sites=None) -> dict:
    """Compare the effective prepared input with loader output, before patching.

    PDBFile resolves altlocs and standard atom aliases on the reference side.
    Added virtual particles and changed hydrogen patterns cannot hide heavy
    atom or residue loss; duplicate residue IDs retain their multiplicity.
    """
    import numpy as np

    expected = heavy_atom_inventory(reference)
    observed = heavy_atom_inventory(loaded)
    missing, added = expected - observed, observed - expected
    # A counter alone cannot detect a bulk oxygen substituted for a
    # recorded water with the same identifiers. No geometry may move yet.
    original, xyz = _water_oxygen_sites(reference, reference_positions)
    current, loaded_xyz = _water_oxygen_sites(loaded, loaded_positions)
    # Both loaders can silently discard the *same* duplicate. Anchor the
    # comparison to the selected input before either loader parsed the box.
    baseline = xyz
    addresses = tuple(address for _, address in original)
    if expected_water_sites is not None:
        addresses = tuple(key for key, _ in expected_water_sites)
        baseline = np.asarray([pos for _, pos in expected_water_sites]).reshape(-1, 3)
    waters_match = (original == current and tuple(address for _, address in original) == addresses
                    and bool(np.allclose(baseline, xyz, atol=1e-6, rtol=0))
                    and bool(np.allclose(baseline, loaded_xyz, atol=1e-6, rtol=0)))
    return {
        "status": "passed" if (not missing and not added and waters_match
                               and reference.getNumResidues() == loaded.getNumResidues()) else "failed",
        "source": "effective_prepared_pdb_before_loader",
        "input_water_oxygens": len(baseline),
        "loaded_water_oxygens": len(current),
        "water_oxygen_sites_preserved": waters_match,
        "input_heavy_atoms": sum(expected.values()),
        "loaded_heavy_atoms": sum(observed.values()),
        "input_residues": reference.getNumResidues(),
        "loaded_residues": loaded.getNumResidues(),
        "missing_heavy_atoms": [{"site": list(k), "count": v} for k, v in missing.items()],
        "unexpected_heavy_atoms": [{"site": list(k), "count": v} for k, v in added.items()],
    }
