"""AmberTools-backed MM/GBSA and MM/PBSA analysis.

The MD run-side topology contract is OpenMM's ``system.xml`` +
``topology.pdb`` + ``state.xml`` triple.  MMPBSA.py consumes Amber topology
files, so this module performs a provenance-preserving conversion with ParmEd,
splits one noncovalent ligand from the receptor, runs AmberTools, and records
machine-readable results on an ``analyze`` DAG node.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

import numpy as np

from mdclaw._common import (
    create_validation_error,
    ensure_directory,
    get_timeout,
    run_command,
    setup_logger,
    tail_for_agent,
)
from mdclaw._tool_meta import node_tool, tool_parameter_examples
from mdclaw.analyze.inputs import _rel_to_node_root

logger = setup_logger(__name__)


_GB_MODELS: dict[str, tuple[int, str]] = {
    "HCT": (1, "mbondi"),
    "OBC1": (2, "mbondi2"),
    "OBC2": (5, "mbondi2"),
    "GBN": (7, "bondi"),
    "GBN2": (8, "mbondi3"),
}
_RADII_SETS = frozenset({"bondi", "mbondi", "mbondi2", "mbondi3", "amber6"})
_DEFAULT_STRIP_MASK = (
    ":WAT,HOH,SOL,TIP3,TIP3P,SPC,SPCE,OPC,OPC3,"
    "Cl*,CIO,Cs+,IB,K*,Li+,MG*,Na+,Rb+,CS,RB,NA,F,CL"
)
_EXPLICIT_SOLVENT_ION_RESNAMES = frozenset(
    {
        "WAT", "HOH", "SOL", "TIP3", "TIP3P", "SPC", "SPCE", "OPC", "OPC3",
        "CL", "CL-", "CLA", "NA", "NA+", "SOD", "K", "K+", "POT", "LI", "LI+",
        "MG", "MG2", "MG2+", "CA", "CA2", "CA2+", "CS", "CS+", "RB", "RB+", "F",
        "F-", "BR", "BR-", "I", "I-", "ZN", "ZN2", "ZN2+",
    }
)
_MMPBSA_CITATION = (
    "Miller, B. R., III; McGee, T. D., Jr.; Swails, J. M.; Homeyer, N.; "
    "Gohlke, H.; Roitberg, A. E. J. Chem. Theory Comput. 2012, 8, 3314-3321."
)


class _RadiiModelMismatch(ValueError):
    pass


class _ExplicitSolventIonRemaining(ValueError):
    pass


class _TopologyPartitionMismatch(ValueError):
    pass


def _endpoint_interpretation(solvation_method: str) -> dict[str, Any]:
    method_label = "MM/GBSA" if solvation_method == "gb" else "MM/PBSA"
    return {
        "estimate_kind": "entropy_free_endpoint_score",
        "estimate_label": f"{method_label} entropy-free endpoint score",
        "entropy_included": False,
        "absolute_binding_affinity_supported": False,
        "recommended_uses": [
            "ranking within a consistently prepared congeneric series",
            "interpreting relative trends and energetic components",
        ],
        "unsupported_claims": [
            "absolute experimental binding affinity",
            "cross-protocol comparison without calibration",
        ],
    }


def _failure(
    code: str,
    message: str,
    *,
    errors: Optional[list[str]] = None,
    warnings: Optional[list[str]] = None,
    context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "success": False,
        "code": code,
        "message": message,
        "errors": errors or [message],
        "warnings": warnings or [],
        "context": context or {},
        "recoverable": True,
    }


def _normalize_method(value: str) -> str:
    method = str(value).strip().lower()
    aliases = {"mmgbsa": "gb", "mm/gbsa": "gb", "mmpbsa": "pb", "mm/pbsa": "pb"}
    return aliases.get(method, method)


def _resolve_model_and_radii(
    solvation_method: str,
    gb_model: str,
    radii_set: Optional[str],
) -> tuple[Optional[int], str, str]:
    method = _normalize_method(solvation_method)
    model = str(gb_model).strip().upper()
    if method == "gb":
        if model not in _GB_MODELS:
            allowed = ", ".join(_GB_MODELS)
            raise ValueError(f"gb_model must be one of {allowed}; got {gb_model!r}")
        igb, default_radii = _GB_MODELS[model]
    elif method == "pb":
        igb, default_radii = None, "mbondi"
    else:
        raise ValueError(f"solvation_method must be 'gb' or 'pb'; got {solvation_method!r}")
    radii = (radii_set or default_radii).strip().lower()
    if radii not in _RADII_SETS:
        raise ValueError(
            f"radii_set must be one of {sorted(_RADII_SETS)}; got {radii_set!r}"
        )
    if method == "gb" and radii != default_radii:
        raise _RadiiModelMismatch(
            f"{model} (igb={igb}) requires radii_set={default_radii}; "
            f"got {radii}. A mismatched GB model/radii pair can produce "
            "plausible but physically inconsistent results."
        )
    return igb, model, radii


def _runtime_metadata(mmpbsa_executable: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "mmpbsa_executable": str(Path(mmpbsa_executable).resolve()),
        "mmpbsa_version": None,
        "ambertools_version": None,
        "ambertools_build": None,
        "amberhome": os.environ.get("AMBERHOME"),
    }
    try:
        proc = subprocess.run(
            [mmpbsa_executable, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        text = (proc.stdout or proc.stderr or "").strip()
        if text:
            metadata["mmpbsa_version"] = text.splitlines()[0]
    except (OSError, subprocess.SubprocessError):
        pass

    amberhome = metadata["amberhome"]
    if amberhome:
        for package_file in sorted(Path(amberhome).glob("conda-meta/ambertools-*.json")):
            try:
                package = json.loads(package_file.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            metadata["ambertools_version"] = package.get("version")
            metadata["ambertools_build"] = package.get("build")
            break
    return metadata


def _trajectory_sampling_metadata(
    trajectory_paths: list[Path], frame_interval: int
) -> dict[str, Any]:
    frequencies: dict[str, Optional[float]] = {}
    for trajectory in trajectory_paths:
        output_frequency: Optional[float] = None
        node_file = trajectory.parent.parent / "node.json"
        if node_file.is_file():
            try:
                node = json.loads(node_file.read_text())
            except (OSError, json.JSONDecodeError):
                node = {}
            raw_frequency = (node.get("metadata") or {}).get(
                "output_frequency_ps"
            )
            if raw_frequency is None:
                raw_frequency = (node.get("conditions") or {}).get(
                    "output_frequency_ps"
                )
            if isinstance(raw_frequency, (int, float)) and not isinstance(
                raw_frequency, bool
            ):
                output_frequency = float(raw_frequency)
        frequencies[str(trajectory)] = output_frequency

    known = [value for value in frequencies.values() if value is not None]
    unique = sorted(set(known))
    analyzed_spacing = (
        unique[0] * int(frame_interval)
        if len(known) == len(frequencies) and len(unique) == 1
        else None
    )
    return {
        "source_output_frequency_ps_by_trajectory": frequencies,
        "analyzed_snapshot_interval_ps": analyzed_spacing,
        "physical_interval_resolved": analyzed_spacing is not None,
    }


def _sampling_diagnostics(values: np.ndarray) -> dict[str, Any]:
    series = np.asarray(values, dtype=np.float64)
    n_frames = int(series.size)
    diagnostics: dict[str, Any] = {
        "n_frames": n_frames,
        "autocorrelation_assessed": False,
        "diagnostic_only": True,
        "inferential_uncertainty_supported": False,
        "cumulative_mean_review_required": True,
        "automated_convergence_claim_supported": False,
    }
    if n_frames < 3:
        diagnostics["reason"] = "At least 3 analyzed frames are required."
        return diagnostics

    centered = series - series.mean()
    variance = float(np.dot(centered, centered) / n_frames)
    if not math.isfinite(variance) or variance <= np.finfo(np.float64).eps:
        diagnostics["reason"] = "DELTA TOTAL has negligible variance."
        return diagnostics

    autocovariance = np.correlate(centered, centered, mode="full")[n_frames - 1 :]
    autocovariance /= np.arange(n_frames, 0, -1, dtype=np.float64)
    autocorrelation = autocovariance / autocovariance[0]
    positive_lags: list[float] = []
    first_nonpositive_lag: Optional[int] = None
    for lag, value in enumerate(autocorrelation[1:], start=1):
        if not math.isfinite(float(value)) or value <= 0:
            first_nonpositive_lag = lag
            break
        positive_lags.append(float(value))
    statistical_inefficiency = max(1.0, 1.0 + 2.0 * sum(positive_lags))
    statistical_inefficiency = min(float(n_frames), statistical_inefficiency)
    effective_samples = float(n_frames / statistical_inefficiency)
    frame_std = float(series.std(ddof=0))
    block = max(1, n_frames // 4)
    diagnostics.update(
        {
            "autocorrelation_assessed": True,
            "lag1_autocorrelation": float(autocorrelation[1]),
            "positive_sequence_lags_used": len(positive_lags),
            "first_nonpositive_lag": first_nonpositive_lag,
            "statistical_inefficiency_frames": statistical_inefficiency,
            "effective_sample_size_frames": effective_samples,
            "autocorrelation_adjusted_sem_kcal_mol": float(
                frame_std / math.sqrt(effective_samples)
            ),
            "first_quarter_mean_kcal_mol": float(series[:block].mean()),
            "last_quarter_mean_kcal_mol": float(series[-block:].mean()),
            "first_to_last_quarter_shift_kcal_mol": float(
                series[-block:].mean() - series[:block].mean()
            ),
        }
    )
    return diagnostics


def _atom_parameter_record(atom: Any) -> tuple[Any, ...]:
    def number(value: Any) -> float:
        return round(float(value if value is not None else 0.0), 8)

    return (
        str(getattr(atom, "name", "")),
        str(getattr(atom, "type", "")),
        int(getattr(atom, "atomic_number", 0) or 0),
        number(getattr(atom, "mass", 0.0)),
        number(getattr(atom, "charge", 0.0)),
        number(getattr(atom, "solvent_radius", 0.0)),
        number(getattr(atom, "screen", 0.0)),
        number(getattr(atom, "rmin", 0.0)),
        number(getattr(atom, "epsilon", 0.0)),
        number(getattr(atom, "rmin_14", 0.0)),
        number(getattr(atom, "epsilon_14", 0.0)),
    )


def _records_sha256(records: list[tuple[Any, ...]]) -> str:
    payload = json.dumps(records, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _remaining_explicit_solvent_ions(structure: Any) -> list[str]:
    return sorted(
        {
            str(residue.name).upper()
            for residue in structure.residues
            if str(residue.name).upper() in _EXPLICIT_SOLVENT_ION_RESNAMES
        }
    )


def _verify_topology_partition(
    complex_parm: Any,
    receptor_parm: Any,
    ligand_parm: Any,
    ligand_residue_indices: list[int],
) -> dict[str, Any]:
    ligand_residues = set(ligand_residue_indices)
    complex_records = [_atom_parameter_record(atom) for atom in complex_parm.atoms]
    expected_ligand = [
        _atom_parameter_record(atom)
        for atom in complex_parm.atoms
        if int(atom.residue.idx) in ligand_residues
    ]
    expected_receptor = [
        _atom_parameter_record(atom)
        for atom in complex_parm.atoms
        if int(atom.residue.idx) not in ligand_residues
    ]
    receptor_records = [_atom_parameter_record(atom) for atom in receptor_parm.atoms]
    ligand_records = [_atom_parameter_record(atom) for atom in ligand_parm.atoms]
    if receptor_records != expected_receptor:
        raise _TopologyPartitionMismatch(
            "receptor.prmtop atom order or atom parameters differ from the "
            "corresponding complex.prmtop partition"
        )
    if ligand_records != expected_ligand:
        raise _TopologyPartitionMismatch(
            "ligand.prmtop atom order or atom parameters differ from the "
            "corresponding complex.prmtop partition"
        )
    complex_charge = sum(float(atom.charge) for atom in complex_parm.atoms)
    endpoint_charge = sum(float(atom.charge) for atom in receptor_parm.atoms) + sum(
        float(atom.charge) for atom in ligand_parm.atoms
    )
    charge_error = float(complex_charge - endpoint_charge)
    if abs(charge_error) > 1.0e-6:
        raise _TopologyPartitionMismatch(
            "complex charge does not equal receptor + ligand charge: "
            f"error={charge_error:.8g} e"
        )
    return {
        "verified": True,
        "checked_atom_fields": [
            "name",
            "type",
            "atomic_number",
            "mass",
            "charge",
            "radius",
            "screen",
            "rmin",
            "epsilon",
            "rmin_14",
            "epsilon_14",
        ],
        "charge_conservation_error_e": charge_error,
        "atom_parameter_sha256": {
            "complex": _records_sha256(complex_records),
            "receptor": _records_sha256(receptor_records),
            "ligand": _records_sha256(ligand_records),
        },
    }


def _write_mmpbsa_input(
    path: Path,
    *,
    method: str,
    igb: Optional[int],
    salt_concentration_molar: float,
    internal_dielectric: float,
    external_dielectric: float,
    start_frame: int,
    end_frame: Optional[int],
    frame_interval: int,
    strip_mask: Optional[str],
    keep_files: int = 0,
    pb_scale: float = 2.0,
) -> None:
    end = int(end_frame) if end_frame is not None else 9_999_999
    general_lines = [
        "&general",
        f"  startframe={int(start_frame)}, endframe={end}, interval={int(frame_interval)},",
        f"  verbose=1, keep_files={int(keep_files)},",
    ]
    if method == "gb":
        # AmberTools 24 MMPBSA.py exposes epsin/epsout in &gb, but its
        # default mmpbsa_py_energy path does not pass those values to the
        # classic GB (igb=1/2/5/7/8) evaluator.  Force the Sander path; the
        # generated mdin is patched and verified below before execution.
        general_lines.append("  use_sander=1,")
    if strip_mask:
        escaped = strip_mask.replace('"', '\\"')
        general_lines.append(f'  strip_mask="{escaped}",')
    general_lines.extend(["/", ""])
    if method == "gb":
        method_lines = [
            "&gb",
            f"  igb={int(igb)}, saltcon={float(salt_concentration_molar):.8g},",
            f"  epsin={float(internal_dielectric):.8g}, epsout={float(external_dielectric):.8g},",
            "/",
        ]
    else:
        method_lines = [
            "&pb",
            f"  indi={float(internal_dielectric):.8g}, exdi={float(external_dielectric):.8g},",
            f"  istrng={float(salt_concentration_molar):.8g}, inp=2, radiopt=0,",
            f"  scale={float(pb_scale):.8g},",
            "/",
        ]
    path.write_text("\n".join([*general_lines, *method_lines, ""]))


def _set_sander_gb_dielectrics(
    path: Path,
    *,
    internal_dielectric: float,
    external_dielectric: float,
) -> None:
    """Set and verify classic-GB dielectric controls in a Sander mdin.

    AmberTools 24 accepts ``epsin``/``epsout`` in MMPBSA.py's ``&gb``
    namelist, but those fields belong to the GBNSR6 input path.  Classic GB
    models use Sander's ``intdiel``/``extdiel`` controls instead.
    """
    text = path.read_text()

    def set_value(source: str, key: str, value: float) -> str:
        pattern = rf"(?i)(\b{re.escape(key)}\s*=\s*)[-+0-9.eEdD]+"
        replacement = rf"\g<1>{float(value):.8g}"
        updated, count = re.subn(pattern, replacement, source)
        if count:
            return updated
        marker = updated.rfind("/")
        if marker < 0:
            raise ValueError(f"Sander GB mdin has no namelist terminator: {path}")
        return updated[:marker] + f" {key}={float(value):.8g},\n" + updated[marker:]

    text = set_value(text, "intdiel", internal_dielectric)
    text = set_value(text, "extdiel", external_dielectric)
    path.write_text(text)

    verified = path.read_text()
    for key, expected in (
        ("intdiel", float(internal_dielectric)),
        ("extdiel", float(external_dielectric)),
    ):
        match = re.search(
            rf"(?i)\b{key}\s*=\s*([-+0-9.eEdD]+)", verified
        )
        if match is None:
            raise ValueError(f"Failed to write {key} to Sander GB mdin: {path}")
        actual = float(match.group(1).replace("D", "E").replace("d", "e"))
        if not math.isclose(actual, expected, rel_tol=0.0, abs_tol=1.0e-10):
            raise ValueError(
                f"Sander GB mdin {key} mismatch: expected {expected}, got {actual}"
            )


def _selected_ligand_indices(
    topology_pdb: Path, selection: str
) -> tuple[list[int], list[int]]:
    import mdtraj as md

    topology = md.load_topology(str(topology_pdb))
    selected = {int(i) for i in topology.select(selection)}
    if not selected:
        raise LookupError(f"ligand_selection {selection!r} matched 0 atoms")
    residues = sorted({topology.atom(i).residue.index for i in selected})
    complete = {
        atom.index
        for residue_index in residues
        for atom in topology.residue(residue_index).atoms
    }
    if selected != complete:
        missing = sorted(complete - selected)
        raise ArithmeticError(
            f"ligand_selection must include complete residues; omitted atom indices {missing[:12]}"
        )
    if len(selected) == topology.n_atoms:
        raise LookupError("ligand_selection matched every atom; receptor would be empty")
    for atom1, atom2 in topology.bonds:
        if (atom1.index in selected) != (atom2.index in selected):
            raise RuntimeError(
                "ligand selection is covalently bonded to the receptor: "
                f"{atom1.residue}-{atom1.name} -- {atom2.residue}-{atom2.name}"
            )
    return residues, sorted(selected)


def _selected_ligand_residues(topology_pdb: Path, selection: str) -> tuple[list[int], int]:
    residues, atoms = _selected_ligand_indices(topology_pdb, selection)
    return residues, len(atoms)


def _strip_preserving_ligand_selection(
    structure: Any, ligand_atom_indices: list[int], solvent_strip_mask: str
) -> tuple[list[int], list[int]]:
    """Carry canonical-topology atom identities through solvent stripping."""
    from parmed.tools.actions import strip

    ligand_atoms = [structure.atoms[index] for index in ligand_atom_indices]
    ligand_indices = set(ligand_atom_indices)
    for bond in structure.bonds:
        if (bond.atom1.idx in ligand_indices) != (bond.atom2.idx in ligand_indices):
            raise RuntimeError(
                "ligand selection is covalently bonded to the receptor in the "
                "OpenMM-derived topology: "
                f"{bond.atom1.residue.name}-{bond.atom1.name} -- "
                f"{bond.atom2.residue.name}-{bond.atom2.name}"
            )
    strip_action = strip(structure, solvent_strip_mask)
    removed = strip_action.mask.Selection()
    if any(removed[index] for index in ligand_atom_indices):
        raise LookupError(
            "solvent_strip_mask removes atoms from the requested ligand_selection; "
            "select the intended partner on the original topology and preserve all its atoms"
        )
    strip_action.execute()
    if len(ligand_atoms) == len(structure.atoms):
        raise LookupError("ligand_selection contains every remaining atom; receptor would be empty")
    # ParmEd keeps surviving Atom objects while updating their atom/residue
    # indices. Do not re-evaluate a chainid/resid/index selection on the new PDB.
    return (
        sorted({int(atom.residue.idx) for atom in ligand_atoms}),
        sorted(int(atom.idx) for atom in ligand_atoms),
    )


def _write_endpoint_pdbs(
    complex_pdb: Path,
    ligand_atom_indices: list[int],
    out_dir: Path,
) -> tuple[Path, Path]:
    import mdtraj as md

    trajectory = md.load(str(complex_pdb))
    ligand_atoms = np.asarray(ligand_atom_indices, dtype=np.int64)
    ligand_set = {int(index) for index in ligand_atoms}
    receptor_atoms = np.asarray(
        [index for index in range(trajectory.n_atoms) if index not in ligand_set],
        dtype=np.int64,
    )
    receptor_pdb = out_dir / "receptor.pdb"
    ligand_pdb = out_dir / "ligand.pdb"
    trajectory.atom_slice(receptor_atoms).save_pdb(str(receptor_pdb))
    trajectory.atom_slice(ligand_atoms).save_pdb(str(ligand_pdb))
    return receptor_pdb, ligand_pdb


def _restore_missing_constrained_hydrogen_bonds(structure: Any, system: Any) -> int:
    """Recover PDB-lost X-H bonds from explicit System evidence, not geometry.

    Nonstandard residues may lose hydrogen CONECT records on a PDB roundtrip.
    With HBonds constraints, these edges need not occur in HarmonicBondForce,
    so ParmEd cannot recover them there. Require one same-residue heavy-atom
    constraint of covalent X-H length and a zero nonbonded exception. Never
    turn rigid-water H-H distance constraints into chemical bonds.
    """
    from openmm import unit
    import parmed as pmd

    if len(structure.atoms) != system.getNumParticles():
        raise ValueError("Cannot restore bonds: System/ParmEd particle counts differ")
    candidates: dict[int, list[int]] = {}
    for index in range(system.getNumConstraints()):
        i, j, distance = system.getConstraintParameters(index)
        a, b = structure.atoms[int(i)], structure.atoms[int(j)]
        if a.atomic_number != 1 and b.atomic_number == 1:
            a, b = b, a
        if a.atomic_number != 1 or b.atomic_number <= 1:
            continue
        if a.residue is not b.residue:
            continue
        if not 0.5 <= distance.value_in_unit(unit.angstrom) <= 1.5:
            continue
        candidates.setdefault(a.idx, []).append(b.idx)

    forces = [f for f in system.getForces() if type(f).__name__ == "NonbondedForce"]
    excluded = set()
    if len(forces) == 1:
        force = forces[0]
        for index in range(force.getNumExceptions()):
            i, j, charge, _, epsilon = force.getExceptionParameters(index)
            if (charge.value_in_unit(unit.elementary_charge**2) == 0.0
                    and epsilon.value_in_unit(unit.kilojoule_per_mole) == 0.0):
                excluded.add(tuple(sorted((int(i), int(j)))))

    additions = []
    for atom in structure.atoms:
        if atom.atomic_number != 1 or atom.bonds:
            continue
        partners = candidates.get(atom.idx, [])
        if len(partners) != 1 or tuple(sorted((atom.idx, partners[0]))) not in excluded:
            raise ValueError(
                "Unbonded hydrogen cannot be restored unambiguously from OpenMM "
                f"constraints and nonbonded exclusions: atom-index={atom.idx}, "
                f"name={atom.name!r}, candidates={partners}"
            )
        additions.append((atom, structure.atoms[partners[0]]))
    for atom, partner in additions:
        structure.bonds.append(pmd.Bond(atom, partner))
    return len(additions)


def _restore_constrained_bond_types(structure: Any, system: Any) -> int:
    """Give ParmEd bond types to constrained bonds omitted from bond forces.

    OpenMM can encode a constrained covalent bond only in ``System``
    constraints.  ParmEd then creates the topology bond but leaves its type as
    ``None``, which prevents Amber topology serialization.  The exact
    constraint distance and a zero force constant are sufficient for
    single-trajectory MM/PBSA because bonded terms cancel between complex,
    receptor, and ligand.  Untyped bonds that are not constraints remain a
    hard error rather than being guessed.
    """
    from openmm import unit
    import parmed as pmd

    constraint_lengths: dict[tuple[int, int], float] = {}
    for constraint_index in range(system.getNumConstraints()):
        atom1, atom2, distance = system.getConstraintParameters(constraint_index)
        key = tuple(sorted((int(atom1), int(atom2))))
        constraint_lengths[key] = float(distance.value_in_unit(unit.angstrom))

    bond_types_by_length: dict[float, Any] = {}
    unresolved: list[tuple[int, int]] = []
    restored = 0
    for bond in structure.bonds:
        if bond.type is not None:
            continue
        key = tuple(sorted((int(bond.atom1.idx), int(bond.atom2.idx))))
        equilibrium_distance = constraint_lengths.get(key)
        if equilibrium_distance is None:
            unresolved.append(key)
            continue
        cache_key = round(equilibrium_distance, 10)
        bond_type = bond_types_by_length.get(cache_key)
        if bond_type is None:
            bond_type = pmd.BondType(0.0, equilibrium_distance)
            structure.bond_types.append(bond_type)
            bond_types_by_length[cache_key] = bond_type
        bond.type = bond_type
        restored += 1

    if unresolved:
        examples = ", ".join(f"{a}-{b}" for a, b in unresolved[:8])
        raise ValueError(
            "ParmEd found untyped bonds that are not OpenMM constraints: "
            f"count={len(unresolved)}, atom-index examples={examples}"
        )
    if restored:
        structure.bond_types.claim()
    return restored


def _prepare_amber_topologies(
    *,
    system_xml_file: Path,
    topology_pdb_file: Path,
    out_dir: Path,
    ligand_selection: str,
    radii_set: str,
    solvent_strip_mask: str,
    ante_executable: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    from openmm import XmlSerializer
    from openmm.app import PDBFile
    import parmed as pmd
    from parmed.tools.actions import changeRadii

    original_ligand_residues, original_ligand_atoms = _selected_ligand_indices(
        topology_pdb_file, ligand_selection
    )

    pdb = PDBFile(str(topology_pdb_file))
    system = XmlSerializer.deserialize(system_xml_file.read_text())
    if system.getNumParticles() != pdb.topology.getNumAtoms():
        raise ValueError(
            "system.xml and topology.pdb atom counts differ: "
            f"{system.getNumParticles()} != {pdb.topology.getNumAtoms()}"
        )
    structure = pmd.openmm.load_topology(pdb.topology, system, xyz=pdb.positions)
    if getattr(structure, "unknown_functional", False):
        raise ValueError("ParmEd reported unsupported OpenMM force functional forms")
    restored_constrained_hydrogen_bonds = _restore_missing_constrained_hydrogen_bonds(
        structure, system
    )
    restored_constrained_bond_types = _restore_constrained_bond_types(
        structure, system
    )

    periodic = False
    for force_index in range(system.getNumForces()):
        force = system.getForce(force_index)
        if type(force).__name__ == "NonbondedForce":
            periodic = int(force.getNonbondedMethod()) not in {0, 1}
            break
    if not periodic:
        structure.box = None

    changeRadii(structure, radii_set).execute()
    full_atom_count = len(structure.atoms)
    full_prmtop = out_dir / "system.prmtop"
    structure.save(str(full_prmtop), overwrite=True)

    # ParmEd Structure carries internal graph/symmetry state that Python's
    # generic deepcopy does not preserve reliably.  Use ParmEd's own topology
    # copy operation so coordinates, bonded terms, and atom ordering remain
    # consistent before solvent stripping.
    complex_structure = structure.copy(pmd.Structure)
    ligand_residue_indices, ligand_atom_indices = _strip_preserving_ligand_selection(
        complex_structure, original_ligand_atoms, solvent_strip_mask
    )
    ligand_atom_count = len(ligand_atom_indices)
    complex_atom_count = len(complex_structure.atoms)
    if complex_atom_count <= 0:
        raise ValueError("solvent_strip_mask removed every atom")
    remaining_solvent_ions = _remaining_explicit_solvent_ions(complex_structure)
    if remaining_solvent_ions:
        raise _ExplicitSolventIonRemaining(
            "explicit water/ion residues remain after solvent stripping: "
            + ", ".join(remaining_solvent_ions)
            + ". Standard implicit-solvent MM/PBSA requires them to be removed."
        )
    # The full solvated topology remains periodic for trajectory processing,
    # but GB/PB endpoint energies must use nonperiodic solute topologies.
    complex_structure.box = None
    complex_prmtop = out_dir / "complex.prmtop"
    complex_pdb = out_dir / "complex.pdb"
    complex_structure.save(str(complex_prmtop), overwrite=True)
    complex_structure.save(str(complex_pdb), overwrite=True)

    receptor_pdb, ligand_pdb = _write_endpoint_pdbs(
        complex_pdb, ligand_atom_indices, out_dir
    )
    amber_residue_numbers = [index + 1 for index in ligand_residue_indices]
    ligand_mask = ":" + ",".join(str(value) for value in amber_residue_numbers)
    receptor_prmtop = out_dir / "receptor.prmtop"
    ligand_prmtop = out_dir / "ligand.prmtop"
    ante_log = out_dir / "ante_mmpbsa.log"
    command = [
        ante_executable,
        "-p", str(complex_prmtop),
        "-r", str(receptor_prmtop),
        "-l", str(ligand_prmtop),
        "-n", ligand_mask,
    ]
    try:
        proc = run_command(command, cwd=out_dir, timeout=timeout_seconds)
        ante_log.write_text((proc.stdout or "") + (proc.stderr or ""))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        stdout = getattr(exc, "stdout", "") or ""
        stderr = getattr(exc, "stderr", "") or ""
        ante_log.write_text(stdout + stderr + f"\n{type(exc).__name__}: {exc}\n")
        raise RuntimeError(
            "ante-MMPBSA.py failed: " + tail_for_agent(stderr or exc, log_path=str(ante_log))
        ) from exc

    topology_stats: dict[str, Any] = {}
    endpoint_parms: dict[str, Any] = {}
    for label, path in (
        ("complex", complex_prmtop),
        ("receptor", receptor_prmtop),
        ("ligand", ligand_prmtop),
    ):
        parm = pmd.load_file(str(path))
        endpoint_parms[label] = parm
        topology_stats[label] = {
            "atoms": len(parm.atoms),
            "residues": len(parm.residues),
            "net_charge_e": float(sum(atom.charge for atom in parm.atoms)),
            "radii_set": radii_set,
        }
    if topology_stats["complex"]["atoms"] != (
        topology_stats["receptor"]["atoms"] + topology_stats["ligand"]["atoms"]
    ):
        raise _TopologyPartitionMismatch(
            "complex atom count does not equal receptor + ligand"
        )
    partition_validation = _verify_topology_partition(
        endpoint_parms["complex"],
        endpoint_parms["receptor"],
        endpoint_parms["ligand"],
        ligand_residue_indices,
    )

    return {
        "system_prmtop": full_prmtop,
        "complex_prmtop": complex_prmtop,
        "complex_pdb": complex_pdb,
        "receptor_pdb": receptor_pdb,
        "ligand_pdb": ligand_pdb,
        "receptor_prmtop": receptor_prmtop,
        "ligand_prmtop": ligand_prmtop,
        "ante_log": ante_log,
        "full_atom_count": full_atom_count,
        "complex_atom_count": complex_atom_count,
        "solvent_atoms_stripped": full_atom_count - complex_atom_count,
        "ligand_atom_count": ligand_atom_count,
        "ligand_residue_indices_zero_based": ligand_residue_indices,
        "ligand_selection_mapping": {
            "selection_topology": "canonical_topology_pdb",
            "original_residue_indices_zero_based": original_ligand_residues,
            "original_atom_indices_zero_based": original_ligand_atoms,
            "complex_residue_indices_zero_based": ligand_residue_indices,
            "complex_atom_indices_zero_based": ligand_atom_indices,
        },
        "ligand_mask": ligand_mask,
        "topology_stats": topology_stats,
        "topology_derivation": "ante-MMPBSA.py partition of complex.prmtop",
        "topology_partition_validation": partition_validation,
        "periodic_system": periodic,
        "endpoint_topologies_periodic": False,
        "restored_constrained_bond_types": restored_constrained_bond_types,
        "restored_constrained_hydrogen_bonds": restored_constrained_hydrogen_bonds,
        "constrained_bond_type_strategy": (
            "zero_force_exact_constraint_distance"
            if restored_constrained_bond_types
            else None
        ),
    }


def _parse_delta_rows(per_frame_file: Path) -> list[dict[str, float]]:
    lines = per_frame_file.read_text().splitlines()
    try:
        marker = lines.index("DELTA Energy Terms")
    except ValueError as exc:
        raise ValueError("per-frame output has no DELTA Energy Terms section") from exc
    if marker + 2 > len(lines):
        raise ValueError("DELTA Energy Terms section is truncated")
    rows: list[dict[str, float]] = []
    reader = csv.DictReader(lines[marker + 1 :])
    for raw in reader:
        if not raw or not raw.get("Frame #"):
            break
        row: dict[str, float] = {}
        for key, value in raw.items():
            if key is None or value in (None, ""):
                continue
            row[key.strip()] = float(value)
        rows.append(row)
    if not rows:
        raise ValueError("DELTA Energy Terms section contains no frames")
    if "DELTA TOTAL" not in rows[0]:
        raise ValueError("DELTA Energy Terms section has no DELTA TOTAL column")
    return rows


def _write_summary_outputs(
    *,
    rows: list[dict[str, float]],
    out_dir: Path,
    output_name: str,
    method_metadata: dict[str, Any],
    topology_metadata: dict[str, Any],
    source_trajectories: list[str],
    protocol_warnings: Optional[list[str]] = None,
    sampling_diagnostics: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    component_names = [key for key in rows[0] if key != "Frame #"]
    component_stats: dict[str, dict[str, float]] = {}
    for name in component_names:
        values = np.asarray([row[name] for row in rows], dtype=np.float64)
        component_stats[name] = {
            "mean_kcal_mol": float(values.mean()),
            "frame_std_kcal_mol": float(values.std(ddof=0)),
            "naive_frame_sem_kcal_mol": float(
                values.std(ddof=0) / math.sqrt(values.size)
            ),
        }

    total = np.asarray([row["DELTA TOTAL"] for row in rows], dtype=np.float64)
    cumulative = np.cumsum(total) / np.arange(1, total.size + 1)
    clean_csv = out_dir / f"{output_name}_delta_per_frame.csv"
    with clean_csv.open("w", newline="") as handle:
        fieldnames = ["frame", *component_names, "cumulative_mean_delta_total"]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for index, (row, cumulative_value) in enumerate(zip(rows, cumulative), start=1):
            payload = {"frame": int(row.get("Frame #", index - 1))}
            payload.update({name: row[name] for name in component_names})
            payload["cumulative_mean_delta_total"] = float(cumulative_value)
            writer.writerow(payload)

    plot_path = out_dir / f"{output_name}_convergence.png"
    mpl_config = ensure_directory(out_dir / ".mplconfig")
    os.environ.setdefault("MPLCONFIGDIR", str(mpl_config))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    frames = np.arange(1, total.size + 1)
    ax.plot(frames, total, color="#8a8a8a", linewidth=1.0, label="per frame")
    ax.plot(frames, cumulative, color="#1f77b4", linewidth=2.0, label="cumulative mean")
    ax.set_xlabel("Analyzed frame")
    ax.set_ylabel("Entropy-free endpoint score (kcal/mol)")
    method_label = (
        "MM/GBSA" if method_metadata["solvation_method"] == "gb" else "MM/PBSA"
    )
    ax.set_title(f"{method_label} endpoint-score convergence")
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(plot_path, dpi=180)
    plt.close(fig)

    sampling = sampling_diagnostics or _sampling_diagnostics(total)
    reporting_checklist = {
        "solvation_method": method_metadata.get("solvation_method"),
        "gb_model": method_metadata.get("gb_model"),
        "igb": method_metadata.get("igb"),
        "radii_set": method_metadata.get("radii_set"),
        "salt_concentration_molar": method_metadata.get(
            "salt_concentration_molar"
        ),
        "internal_dielectric": method_metadata.get("internal_dielectric"),
        "external_dielectric": method_metadata.get("external_dielectric"),
        "pb_scale_angstrom": method_metadata.get("pb_scale_angstrom"),
        "n_frames": len(rows),
        "start_frame": method_metadata.get("start_frame"),
        "end_frame": method_metadata.get("end_frame"),
        "frame_interval_trajectory_frames": method_metadata.get("frame_interval"),
        "analyzed_snapshot_interval_ps": method_metadata.get(
            "analyzed_snapshot_interval_ps"
        ),
        "trajectory_protocol": method_metadata.get("trajectory_protocol"),
        "execution_mode": method_metadata.get("execution_mode"),
        "entropy_included": method_metadata.get("entropy_included"),
        "uncertainty_basis": "single_trajectory_frames_diagnostic_only",
        "independent_replicates": 1,
    }
    scientific_guardrails = {
        "runtime_manual_check_required": True,
        "model_radii_pair_validated": method_metadata.get("solvation_method")
        != "gb"
        or _GB_MODELS.get(str(method_metadata.get("gb_model")), (None, None))[1]
        == method_metadata.get("radii_set"),
        "topology_partition_verified": bool(
            (topology_metadata.get("topology_partition_validation") or {}).get(
                "verified"
            )
        ),
        "explicit_water_ions_absent": True,
        "trajectory_protocol": "single_trajectory",
        "single_trajectory_assumption_acknowledgement_required": True,
        "entropy_included": False,
        "absolute_binding_affinity_claim_supported": False,
        "independent_replicate_inference_supported": False,
        "cumulative_mean_review_required": True,
        "dielectric_sensitivity_established": False,
    }
    summary = {
        "schema_version": 2,
        "analysis_type": "mmpbsa",
        "method": method_metadata,
        "interpretation": _endpoint_interpretation(
            method_metadata["solvation_method"]
        ),
        "n_frames": len(rows),
        "n_replicates": 1,
        "metrics": {
            "delta_total_mean_kcal_mol": component_stats["DELTA TOTAL"]["mean_kcal_mol"],
            "delta_total_frame_std_kcal_mol": component_stats["DELTA TOTAL"][
                "frame_std_kcal_mol"
            ],
            "delta_total_naive_frame_sem_kcal_mol": component_stats[
                "DELTA TOTAL"
            ]["naive_frame_sem_kcal_mol"],
            "replicate_sem_kcal_mol": None,
            "components": component_stats,
        },
        "topology": topology_metadata,
        "source_trajectories": source_trajectories,
        "sampling_diagnostics": sampling,
        "reporting_checklist": reporting_checklist,
        "scientific_guardrails": scientific_guardrails,
        "protocol_warnings": list(protocol_warnings or []),
        "references": {
            "mmpbsa_py_2012": _MMPBSA_CITATION,
            "runtime_manual_check_required": True,
        },
        "limitations": [
            "Entropy is not included; DELTA TOTAL is an entropy-free endpoint score, not an absolute binding free energy.",
            "The naive frame SEM assumes independent frames even though MD snapshots are time-correlated; use independent-run aggregation for inferential SEM.",
            "Reliability depends on equilibrated and sufficiently sampled independent simulations.",
            "Single-trajectory MM/PBSA assumes binding does not cause major receptor or ligand conformational changes.",
            "A cumulative-mean plot is diagnostic only and must be reviewed; it does not prove convergence.",
            "This single run does not establish robustness to the internal dielectric constant.",
        ],
    }
    summary_path = out_dir / f"{output_name}_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    return {
        "summary": summary,
        "summary_file": summary_path,
        "delta_per_frame_file": clean_csv,
        "convergence_plot": plot_path,
        "sampling_diagnostics": sampling,
        "reporting_checklist": reporting_checklist,
        "scientific_guardrails": scientific_guardrails,
    }


def _resolve_node_inputs_for_mmpbsa(
    job_dir: str,
    node_id: str,
    actual_conditions: dict[str, Any],
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    from mdclaw._node import read_node, resolve_node_inputs, validate_node_execution_context

    node = read_node(job_dir, node_id)
    scope = (node.get("conditions") or {}).get("analysis_data_scope")
    actual_conditions["analysis_data_scope"] = scope
    validation = validate_node_execution_context(
        job_dir,
        node_id,
        "analyze",
        actual_conditions=actual_conditions,
    )
    if not validation.get("success"):
        return None, _failure(
            "node_execution_context_invalid",
            "MM/PBSA analyze node conditions or parents are invalid.",
            errors=list(validation.get("errors") or []),
            context={"blocking_codes": validation.get("blocking_codes", [])},
        )
    if scope not in {"segment", "production_chain"}:
        return None, _failure(
            code="mmpbsa_scope_unsupported",
            message="MM/PBSA supports analysis_data_scope segment or production_chain.",
        )
    parents = list(node.get("parent_node_ids") or [])
    if len(parents) != 1:
        return None, _failure(
            code="mmpbsa_scope_unsupported",
            message="MM/PBSA requires exactly one prod parent.",
        )
    parent = read_node(job_dir, parents[0])
    if parent.get("node_type") != "prod":
        return None, _failure(
            code="mmpbsa_scope_unsupported",
            message="MM/PBSA must be parented directly on a completed prod node.",
        )
    resolved = resolve_node_inputs(job_dir, node_id, "analyze")
    if resolved.get("input_resolution_errors"):
        return None, _failure(
            "mmpbsa_input_missing",
            "DAG could not resolve MM/PBSA inputs.",
            errors=list(resolved["input_resolution_errors"]),
        )
    trajectory_chain = list(resolved.get("trajectory_chain") or [])
    if scope == "segment" and trajectory_chain:
        trajectory_chain = [trajectory_chain[-1]]
    resolved["mmpbsa_trajectory_files"] = trajectory_chain
    return resolved, None


@node_tool(node_type="analyze")
@tool_parameter_examples(
    ligand_selection=["resname SUS", "resname LIG"],
    solvation_method=["gb", "pb"],
    gb_model=["HCT", "OBC2", "GBn2"],
    radii_set=["mbondi", "mbondi2", "mbondi3"],
)
def analyze_mmpbsa(
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
    trajectory_files: Optional[list[str]] = None,
    topology_pdb_file: Optional[str] = None,
    system_xml_file: Optional[str] = None,
    ligand_selection: str = "resname LIG",
    solvation_method: str = "gb",
    gb_model: str = "HCT",
    radii_set: Optional[str] = None,
    salt_concentration_molar: float = 0.0,
    internal_dielectric: float = 1.0,
    external_dielectric: float = 78.5,
    start_frame: int = 1,
    end_frame: Optional[int] = None,
    frame_interval: int = 1,
    solvent_strip_mask: str = _DEFAULT_STRIP_MASK,
    output_name: str = "mmpbsa",
    timeout_seconds: Optional[int] = None,
    _out_dir_override: Optional[str] = None,
) -> dict[str, Any]:
    """Run single-trajectory MM/GBSA or MM/PBSA with AmberTools.

    In node mode, the OpenMM XML topology triple and production trajectory
    chain are resolved from the DAG; explicit input paths must match those
    resolved artifacts, including trajectory order. ``ligand_selection`` uses mdtraj's
    selection language and must select complete, noncovalently bound residues.
    Entropy and per-residue decomposition are intentionally outside this first
    implementation.
    """
    result: dict[str, Any] = {
        "success": False,
        "analysis_type": "mmpbsa",
        "errors": [],
        "warnings": [
            "The 2012 MMPBSA.py paper is methodological background; verify "
            "settings against the manual for the AmberTools version actually run.",
            "Entropy is not included; interpret DELTA TOTAL as an entropy-free endpoint score, not an absolute binding free energy.",
            "The reported naive frame SEM assumes independent frames and is diagnostic only; use independent-run aggregation for inferential SEM.",
            "This is a single-trajectory calculation; it assumes binding does not cause major receptor or ligand conformational changes.",
            "This wrapper runs serial MMPBSA.py. MMPBSA.py.MPI setup and I/O do not scale ideally, so doubling ranks need not halve elapsed time.",
            "Review the cumulative-mean plot and independent replicates before making a convergence or ranking claim.",
        ],
    }
    try:
        method = _normalize_method(solvation_method)
        igb, normalized_gb_model, resolved_radii = _resolve_model_and_radii(
            method, gb_model, radii_set
        )
    except _RadiiModelMismatch as exc:
        return create_validation_error(
            "gb_model / radii_set",
            str(exc),
            code="mmpbsa_radii_model_mismatch",
        )
    except ValueError as exc:
        return create_validation_error(
            "solvation_method / gb_model / radii_set",
            str(exc),
            code="mmpbsa_method_unsupported",
        )
    if start_frame < 1 or frame_interval < 1 or (end_frame is not None and end_frame < start_frame):
        return create_validation_error(
            "frame range",
            "start_frame and frame_interval must be positive; end_frame must be >= start_frame",
            code="mmpbsa_input_missing",
        )
    if salt_concentration_molar < 0 or internal_dielectric <= 0 or external_dielectric <= 0:
        return create_validation_error(
            "solvent parameters",
            "salt concentration must be non-negative and dielectric constants positive",
            code="mmpbsa_input_missing",
        )
    if not output_name or Path(output_name).name != output_name:
        return create_validation_error(
            "output_name",
            "Use a non-empty filename stem without directory components.",
            code="mmpbsa_input_missing",
        )

    actual_conditions: dict[str, Any] = {
        "analysis_method": "mmpbsa",
        "ligand_selection": ligand_selection,
        "solvation_method": method,
        "gb_model": normalized_gb_model,
        "radii_set": resolved_radii,
        "salt_concentration_molar": float(salt_concentration_molar),
        "internal_dielectric": float(internal_dielectric),
        "external_dielectric": float(external_dielectric),
        "start_frame": int(start_frame),
        "end_frame": int(end_frame) if end_frame is not None else 9_999_999,
        "frame_interval": int(frame_interval),
        "solvent_strip_mask": solvent_strip_mask,
    }
    node_mode = bool(job_dir and node_id)
    if bool(job_dir) != bool(node_id):
        return create_validation_error(
            "job_dir / node_id",
            "Pass both for node mode, or neither for direct mode.",
            code="missing_node_context",
        )
    if node_mode:
        resolved, error = _resolve_node_inputs_for_mmpbsa(
            str(job_dir), str(node_id), actual_conditions
        )
        if error:
            return error
        assert resolved is not None
        canonical_inputs = {
            "trajectory_files": resolved.get("mmpbsa_trajectory_files") or [],
            "topology_pdb_file": resolved.get("topology_pdb_file"),
            "system_xml_file": resolved.get("system_xml_file"),
        }
        supplied_inputs = {
            "trajectory_files": trajectory_files,
            "topology_pdb_file": topology_pdb_file,
            "system_xml_file": system_xml_file,
        }
        for name, supplied in supplied_inputs.items():
            if supplied is None:
                continue
            expected = canonical_inputs[name]
            supplied_paths = supplied if name == "trajectory_files" else [supplied]
            expected_paths = expected if name == "trajectory_files" else [expected]
            if any(path is None for path in expected_paths) or [
                Path(path).expanduser().resolve() for path in supplied_paths
            ] != [Path(path).expanduser().resolve() for path in expected_paths]:
                return create_validation_error(
                    name,
                    "Explicit inputs cannot override DAG artifacts. Omit this "
                    "argument or use exactly the resolved path(s), in production "
                    "lineage order. To analyze another run, create a new analyze "
                    "node with the intended prod parent and scope.",
                    code="node_execution_context_invalid",
                )
        trajectory_files = canonical_inputs["trajectory_files"]
        topology_pdb_file = canonical_inputs["topology_pdb_file"]
        system_xml_file = canonical_inputs["system_xml_file"]
        out_dir = Path(job_dir) / "nodes" / str(node_id) / "artifacts"
    else:
        if _out_dir_override:
            out_dir = Path(_out_dir_override)
        else:
            out_dir = Path(os.getcwd()) / "mmpbsa_output"
    ensure_directory(out_dir)

    missing: list[str] = []
    if not trajectory_files:
        missing.append("trajectory_files")
    if not topology_pdb_file:
        missing.append("topology_pdb_file")
    if not system_xml_file:
        missing.append("system_xml_file")
    if missing:
        return create_validation_error(
            "inputs",
            "Missing " + ", ".join(missing),
            code="mmpbsa_input_missing",
        )
    trajectory_paths = [Path(path).expanduser().resolve() for path in trajectory_files or []]
    topology_path = Path(str(topology_pdb_file)).expanduser().resolve()
    system_path = Path(str(system_xml_file)).expanduser().resolve()
    absent = [str(path) for path in [*trajectory_paths, topology_path, system_path] if not path.is_file()]
    if absent:
        return create_validation_error(
            "inputs",
            "Input file(s) not found: " + ", ".join(absent),
            code="mmpbsa_input_missing",
        )
    mmpbsa_executable = shutil.which("MMPBSA.py")
    ante_executable = shutil.which("ante-MMPBSA.py")
    if not mmpbsa_executable or not ante_executable:
        return create_validation_error(
            "AmberTools",
            "MMPBSA.py and ante-MMPBSA.py are required.",
            code="mmpbsa_backend_unavailable",
        )
    runtime_metadata = _runtime_metadata(mmpbsa_executable)
    trajectory_sampling = _trajectory_sampling_metadata(
        trajectory_paths, frame_interval
    )

    timeout = int(timeout_seconds) if timeout_seconds is not None else get_timeout("mmpbsa")
    if timeout <= 0:
        return create_validation_error("timeout_seconds", "Must be positive")
    if node_mode:
        from mdclaw._node import begin_node

        begin_node(str(job_dir), str(node_id))

    method_metadata = {
        "backend": "AmberTools MMPBSA.py",
        "energy_backend": "sander" if method == "gb" else "pbsa",
        "solvation_method": method,
        "gb_model": normalized_gb_model if method == "gb" else None,
        "igb": igb,
        "radii_set": resolved_radii,
        "salt_concentration_molar": float(salt_concentration_molar),
        "internal_dielectric": float(internal_dielectric),
        "external_dielectric": float(external_dielectric),
        "ligand_selection": ligand_selection,
        "start_frame": int(start_frame),
        "end_frame": int(end_frame) if end_frame is not None else None,
        "frame_interval": int(frame_interval),
        "analyzed_snapshot_interval_ps": trajectory_sampling[
            "analyzed_snapshot_interval_ps"
        ],
        "source_output_frequency_ps_by_trajectory": trajectory_sampling[
            "source_output_frequency_ps_by_trajectory"
        ],
        "trajectory_protocol": "single_trajectory",
        "execution_mode": "serial",
        "entropy_included": False,
        "decomposition_included": False,
        "pb_scale_angstrom": 2.0 if method == "pb" else None,
        "intermediate_files_retained": bool(
            end_frame is not None and int(end_frame) == int(start_frame)
        ),
        "runtime": runtime_metadata,
        "reference": _MMPBSA_CITATION,
    }
    if not trajectory_sampling["physical_interval_resolved"]:
        result["warnings"].append(
            "The physical time between analyzed snapshots could not be resolved "
            "from production metadata; report it explicitly rather than treating "
            "frame_interval as a time unit."
        )
    try:
        topology_metadata = _prepare_amber_topologies(
            system_xml_file=system_path,
            topology_pdb_file=topology_path,
            out_dir=out_dir,
            ligand_selection=ligand_selection,
            radii_set=resolved_radii,
            solvent_strip_mask=solvent_strip_mask,
            ante_executable=ante_executable,
            timeout_seconds=timeout,
        )
        if topology_metadata["restored_constrained_bond_types"]:
            result["warnings"].append(
                "OpenMM constrained bonds absent from HarmonicBondForce were "
                "represented as zero-force Amber bond terms at the exact "
                "constraint distance; this relies on bonded-term cancellation "
                "in single-trajectory MM/PBSA."
            )
        ligand_charge = float(
            topology_metadata["topology_stats"]["ligand"]["net_charge_e"]
        )
        result["warnings"].append(
            "Only one internal dielectric value is evaluated in this node; "
            "sensitivity to epsin/indi is not established."
        )
        if abs(ligand_charge) >= 0.25:
            result["warnings"].append(
                f"The ligand net charge is {ligand_charge:.4g} e. Repeat the "
                "comparison with internal dielectric values 1, 2, and 4 before "
                "drawing a strong ranking conclusion."
            )
        if method == "pb":
            result["warnings"].append(
                "PB is not automatically more accurate than GB. Validate the "
                "protocol with GB first and treat PB as a recorded sensitivity "
                "or confirmation calculation."
            )
        one_frame_protocol_check = bool(
            end_frame is not None and int(end_frame) == int(start_frame)
        )
        if not one_frame_protocol_check:
            result["warnings"].append(
                "Use a separate one-frame protocol-check node before a long "
                "analysis and inspect complex.pdb, receptor.pdb, and ligand.pdb."
            )
        input_path = out_dir / f"{output_name}.in"
        is_solvated = topology_metadata["solvent_atoms_stripped"] > 0
        _write_mmpbsa_input(
            input_path,
            method=method,
            igb=igb,
            salt_concentration_molar=salt_concentration_molar,
            internal_dielectric=internal_dielectric,
            external_dielectric=external_dielectric,
            start_frame=start_frame,
            end_frame=end_frame,
            frame_interval=frame_interval,
            strip_mask=solvent_strip_mask if is_solvated else None,
            keep_files=2 if one_frame_protocol_check else 0,
            pb_scale=2.0,
        )
        raw_results = out_dir / "FINAL_RESULTS_MMPBSA.dat"
        raw_per_frame = out_dir / f"{output_name}_all_terms.csv"
        work_dir = ensure_directory(out_dir / "work")
        command = [
            mmpbsa_executable,
            "-O",
            "-i", str(input_path),
            "-cp", str(topology_metadata["complex_prmtop"]),
            "-rp", str(topology_metadata["receptor_prmtop"]),
            "-lp", str(topology_metadata["ligand_prmtop"]),
            "-y", *[str(path) for path in trajectory_paths],
            "-o", str(raw_results),
            "-eo", str(raw_per_frame),
        ]
        if is_solvated:
            command.extend(["-sp", str(topology_metadata["system_prmtop"])])
        stdout_log = out_dir / "mmpbsa.stdout.log"
        stderr_log = out_dir / "mmpbsa.stderr.log"
        dielectric_mdin: Optional[Path] = None
        try:
            setup_stdout = ""
            setup_stderr = ""
            if method == "gb":
                make_proc = run_command(
                    [*command, "-make-mdins"], cwd=work_dir, timeout=timeout
                )
                setup_stdout = make_proc.stdout or ""
                setup_stderr = make_proc.stderr or ""
                generated_mdin = work_dir / "_MMPBSA_gb.mdin"
                if not generated_mdin.is_file():
                    raise FileNotFoundError(
                        "MMPBSA.py -make-mdins did not produce _MMPBSA_gb.mdin"
                    )
                _set_sander_gb_dielectrics(
                    generated_mdin,
                    internal_dielectric=internal_dielectric,
                    external_dielectric=external_dielectric,
                )
                dielectric_mdin = out_dir / f"{output_name}_gb_sander.mdin"
                shutil.copyfile(generated_mdin, dielectric_mdin)
                command.append("-use-mdins")
            proc = run_command(command, cwd=work_dir, timeout=timeout)
            stdout_log.write_text(setup_stdout + (proc.stdout or ""))
            stderr_log.write_text(setup_stderr + (proc.stderr or ""))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stdout = getattr(exc, "stdout", "") or ""
            stderr = getattr(exc, "stderr", "") or ""
            stdout_log.write_text(stdout)
            stderr_log.write_text(stderr + f"\n{type(exc).__name__}: {exc}\n")
            raise RuntimeError(
                tail_for_agent(stderr or exc, log_path=str(stderr_log))
            ) from exc
        if not raw_results.is_file() or not raw_per_frame.is_file():
            raise FileNotFoundError("MMPBSA.py did not produce its result files")
        rows = _parse_delta_rows(raw_per_frame)
        sampling_diagnostics = _sampling_diagnostics(
            np.asarray([row["DELTA TOTAL"] for row in rows], dtype=np.float64)
        )
        if (
            sampling_diagnostics.get("autocorrelation_assessed")
            and float(
                sampling_diagnostics.get("statistical_inefficiency_frames", 1.0)
            )
            >= 1.5
        ):
            result["warnings"].append(
                "DELTA TOTAL shows appreciable positive frame autocorrelation "
                f"(estimated statistical inefficiency "
                f"{sampling_diagnostics['statistical_inefficiency_frames']:.3g}); "
                "the naive frame SEM is too optimistic. Increase the sampling "
                "interval and use independent replicates."
            )
        derived = _write_summary_outputs(
            rows=rows,
            out_dir=out_dir,
            output_name=output_name,
            method_metadata=method_metadata,
            topology_metadata={
                key: value
                for key, value in topology_metadata.items()
                if not isinstance(value, Path)
            },
            source_trajectories=[str(path) for path in trajectory_paths],
            protocol_warnings=result["warnings"],
            sampling_diagnostics=sampling_diagnostics,
        )
        summary = derived["summary"]
        result.update(
            {
                "success": True,
                "code": "ok",
                "n_frames": summary["n_frames"],
                "n_replicates": 1,
                "delta_total_mean_kcal_mol": summary["metrics"]["delta_total_mean_kcal_mol"],
                "delta_total_frame_std_kcal_mol": summary["metrics"][
                    "delta_total_frame_std_kcal_mol"
                ],
                "delta_total_naive_frame_sem_kcal_mol": summary["metrics"][
                    "delta_total_naive_frame_sem_kcal_mol"
                ],
                "replicate_sem_kcal_mol": None,
                "sampling_diagnostics": summary["sampling_diagnostics"],
                "reporting_checklist": summary["reporting_checklist"],
                "scientific_guardrails": summary["scientific_guardrails"],
                "interpretation": summary["interpretation"],
                "summary_file": str(derived["summary_file"]),
                "delta_per_frame_file": str(derived["delta_per_frame_file"]),
                "convergence_plot": str(derived["convergence_plot"]),
                "raw_results": str(raw_results),
                "raw_per_frame": str(raw_per_frame),
                "input_file": str(input_path),
                "dielectric_mdin": (
                    str(dielectric_mdin) if dielectric_mdin is not None else None
                ),
                "system_prmtop": str(topology_metadata["system_prmtop"]),
                "complex_prmtop": str(topology_metadata["complex_prmtop"]),
                "complex_pdb": str(topology_metadata["complex_pdb"]),
                "receptor_pdb": str(topology_metadata["receptor_pdb"]),
                "ligand_pdb": str(topology_metadata["ligand_pdb"]),
                "receptor_prmtop": str(topology_metadata["receptor_prmtop"]),
                "ligand_prmtop": str(topology_metadata["ligand_prmtop"]),
                "ante_log": str(topology_metadata["ante_log"]),
                "stdout_log": str(stdout_log),
                "stderr_log": str(stderr_log),
                "topology": summary["topology"],
                "method": method_metadata,
            }
        )
    except _ExplicitSolventIonRemaining as exc:
        result.update(
            _failure(
                code="mmpbsa_explicit_solvent_remaining",
                message=str(exc),
                warnings=result["warnings"],
            )
        )
    except _TopologyPartitionMismatch as exc:
        result.update(
            _failure(
                code="mmpbsa_topology_partition_mismatch",
                message=str(exc),
                warnings=result["warnings"],
            )
        )
    except LookupError as exc:
        result.update(_failure(
            code="mmpbsa_ligand_selection_empty",
            message=str(exc),
            warnings=result["warnings"],
        ))
    except ArithmeticError as exc:
        result.update(
            _failure(
                code="mmpbsa_ligand_selection_partial_residue",
                message=str(exc),
                warnings=result["warnings"],
            )
        )
    except RuntimeError as exc:
        text = str(exc)
        code = (
            "mmpbsa_covalent_ligand_unsupported"
            if "covalently bonded" in text
            else "mmpbsa_execution_failed"
        )
        result.update(_failure(code, text, warnings=result["warnings"]))
    except (ValueError, OSError) as exc:
        message = str(exc)
        if "atom counts differ" in message:
            code = "mmpbsa_trajectory_topology_mismatch"
        elif "DELTA Energy Terms" in message or "result files" in message:
            code = "mmpbsa_output_parse_failed"
        else:
            code = "mmpbsa_topology_conversion_failed"
        result.update(_failure(code, str(exc), warnings=result["warnings"]))
    except Exception as exc:  # noqa: BLE001
        result.update(
            _failure(
                "mmpbsa_execution_failed",
                f"analyze_mmpbsa failed: {type(exc).__name__}: {exc}",
                warnings=result["warnings"],
            )
        )

    if node_mode:
        from mdclaw._node import complete_node, fail_node

        if result.get("success"):
            artifacts = {
                "mmpbsa_summary": _rel_to_node_root(result["summary_file"], out_dir),
                "mmpbsa_delta_per_frame": _rel_to_node_root(result["delta_per_frame_file"], out_dir),
                "mmpbsa_convergence_plot": _rel_to_node_root(result["convergence_plot"], out_dir),
                "mmpbsa_raw_results": _rel_to_node_root(result["raw_results"], out_dir),
                "mmpbsa_raw_per_frame": _rel_to_node_root(result["raw_per_frame"], out_dir),
                "mmpbsa_input": _rel_to_node_root(result["input_file"], out_dir),
                "mmpbsa_system_prmtop": _rel_to_node_root(result["system_prmtop"], out_dir),
                "complex_prmtop": _rel_to_node_root(result["complex_prmtop"], out_dir),
                "mmpbsa_complex_pdb": _rel_to_node_root(result["complex_pdb"], out_dir),
                "mmpbsa_receptor_pdb": _rel_to_node_root(result["receptor_pdb"], out_dir),
                "mmpbsa_ligand_pdb": _rel_to_node_root(result["ligand_pdb"], out_dir),
                "receptor_prmtop": _rel_to_node_root(result["receptor_prmtop"], out_dir),
                "ligand_prmtop": _rel_to_node_root(result["ligand_prmtop"], out_dir),
                "ante_mmpbsa_log": _rel_to_node_root(result["ante_log"], out_dir),
                "mmpbsa_stdout_log": _rel_to_node_root(result["stdout_log"], out_dir),
                "mmpbsa_stderr_log": _rel_to_node_root(result["stderr_log"], out_dir),
            }
            if result.get("dielectric_mdin"):
                artifacts["mmpbsa_dielectric_mdin"] = _rel_to_node_root(
                    result["dielectric_mdin"], out_dir
                )
            metrics = {
                "delta_total_mean_kcal_mol": result["delta_total_mean_kcal_mol"],
                "delta_total_frame_std_kcal_mol": result[
                    "delta_total_frame_std_kcal_mol"
                ],
                "delta_total_naive_frame_sem_kcal_mol": result[
                    "delta_total_naive_frame_sem_kcal_mol"
                ],
                "replicate_sem_kcal_mol": None,
                "n_frames": result["n_frames"],
                "n_replicates": 1,
            }
            complete_node(
                str(job_dir),
                str(node_id),
                artifacts=artifacts,
                metadata={
                    "tool": "analyze_mmpbsa",
                    "analysis_type": "mmpbsa",
                    "summary": "AmberTools single-trajectory entropy-free endpoint score.",
                    "metrics": metrics,
                    "interpretation": result["interpretation"],
                    "method": result["method"],
                    "topology": result["topology"],
                    "source_trajectories": [str(path) for path in trajectory_paths],
                    "sampling_diagnostics": result["sampling_diagnostics"],
                    "reporting_checklist": result["reporting_checklist"],
                    "scientific_guardrails": result["scientific_guardrails"],
                },
                warnings=result.get("warnings") or None,
            )
        else:
            fail_node(
                str(job_dir),
                str(node_id),
                errors=result.get("errors") or [result.get("message", "MM/PBSA failed")],
                warnings=result.get("warnings") or None,
                code=result.get("code"),
            )
    return result
