"""Crystal waters: which ones prep keeps, and how later stages recognise them.

A bare metal ion bound in a crystal often has waters in its first shell. Prep
used to drop them, so the site started with a hole; the initial minimization
then pulled side chains into it (lanmodulin 8FNS, 4 Nd3+: 7+2 / 7+2 / 7+2 / 8+2
protein + water oxygens in the crystal, 8+0 at every site after topology).

``prepare_complex`` writes the kept waters into ``merged.pdb`` as the last
chain(s), named ``WAT`` like packmol-memgen's own water: cpptraj's
``prepareforleap nowat`` (glycoproteins) strips ``HOH`` and keeps ``WAT``. What
was kept is recorded in ``crystal_waters.json`` next to the other prep
artifacts. A water in a solute file is accepted downstream only when that
record names it.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Optional

from mdclaw.chemistry_constants import (
    BARE_ION_CHARGES,
    is_water_residue,
    standard_bare_ion_name,
    water_resnames,
)

from mdclaw.structure.source_io import read_source_structure, solute_altlocs

KEEP_WATERS_MODES = ("none", "metal-site", "all")
DEFAULT_KEEP_WATERS = "metal-site"
CRYSTAL_WATERS_FILE = "crystal_waters.json"
KEPT_WATER_RESNAME = "WAT"

# First-shell cutoff for a metal-oxygen contact. Ln3+ / Ca2+ waters sit at
# 2.3-2.6 A and the second shell starts beyond 3.7 A.
METAL_WATER_ANGSTROM = 3.2
# Subtracting PDB coordinates can put a distance exactly on the cutoff
# a few ulps to either side. Keep inclusive and strict tests consistent.
DISTANCE_EPSILON = 1e-9
SHELL_LIMIT = METAL_WATER_ANGSTROM + DISTANCE_EPSILON
# Water oxygen to a prepared heavy atom / hydrogen / bare ion. Ordinary
# hydrogen bonds are 2.6-3.0 A (O...O) and 1.6-2.0 A (H...O).
CLASH_HEAVY_ANGSTROM = 2.2
CLASH_HYDROGEN_ANGSTROM = 1.2
CLASH_ION_ANGSTROM = 1.5
# Two water oxygens closer than this are alternatives of one site.
DUPLICATE_WATER_ANGSTROM = 2.2
# Slack when asking whether a water's nearest residue was retained: side-chain
# flips and rebuilt atoms move a contact by a few tenths of an angstrom.
OWNER_SLACK_ANGSTROM = 0.5
# Entries listed in results and node metadata; the artifact lists all of them.
MAX_LISTED = 50


def multivalent_metal(resname: str) -> Optional[str]:
    """The force-field template name of a bare ion of charge +2 or more, else None."""
    canonical = standard_bare_ion_name(resname)
    if canonical is None or BARE_ION_CHARGES.get(canonical, 0) < 2:
        return None
    return canonical


def is_water_block(lines, block) -> bool:
    """Classify a whole PDB residue, including four-column OpenMM aliases."""

    def element(line):
        symbol = line[76:78].strip()
        if symbol:
            return symbol
        # Unspecified extra points have no chemical element. Resolve the
        # leading atom letter just as for an O/H record, treating unknown
        # symbols as X independently of the virtual site's particular name.
        import gemmi

        name = line[12:16].strip().strip("0123456789").upper()
        return gemmi.Element(name[:1]).name if name else "X"

    return is_water_residue(lines[block[0]][17:21], (element(lines[i]) for i in block))


def _water_key(line: str) -> tuple[str, str, str]:
    padded = line.ljust(27)
    return padded[21], padded[22:26].strip(), padded[26].strip()


# ---------------------------------------------------------------------------
# Which mode applies
# ---------------------------------------------------------------------------


class _RouteProgressError(ValueError):
    """A materialized job must provide a readable index before prep can choose a route."""


def planned_route_without_waters(job_dir: Optional[str]) -> Optional[str]:
    """The recorded plan of this job, when its route cannot carry crystal waters.

    ``membrane`` / ``implicit`` / ``vacuum`` come from the job's recorded
    ``solvent_regime``; ``fep`` from a study plan whose steps for this job
    sample lambda windows. ``None`` when nothing is recorded.
    """
    if not job_dir:
        return None
    from mdclaw.node.progress import _load_progress_v3

    job = Path(job_dir).resolve()
    try:
        progress = _load_progress_v3(job / "progress.json")
    except ValueError as exc:
        raise _RouteProgressError(str(exc)) from exc
    if progress is None:
        # Inferring a default before the job is created is allowed. Once
        # the DAG exists, a missing index must not turn a dry route wet.
        if not (job / "nodes").is_dir():
            return None
        raise _RouteProgressError(f"Missing progress.json for {job}")
    params = progress.get("params", {})
    if not isinstance(params, dict):
        raise _RouteProgressError(f"Invalid params in {job / 'progress.json'}")
    regime = str(params.get("solvent_regime") or "")
    route = regime if regime in ("membrane", "implicit", "vacuum") else None
    # A copied study must use its own plan, even if the old absolute
    # path still exists. Standalone legacy jobs may have no linked plan.
    study = params.get("study_dir")
    if job.parent.name == "jobs" and (job.parent.parent / "study.json").is_file():
        study = job.parent.parent
    if not study:
        return route
    from mdclaw.study._base import _study_plan_path
    from mdclaw.study.plans import get_study_plan

    plan_id = params.get("study_plan_id")
    path = _study_plan_path(study, plan_id)
    if not path.is_file() and not plan_id:
        return route
    stored = get_study_plan(str(study), plan_id=plan_id)
    if not stored["success"]:
        errors = " ".join(stored["errors"])
        raise ValueError(f"Cannot determine the solvent route from the study plan at {path}. {errors}")
    # A cached regime determines precedence, but cannot validate its linked plan.
    if route:
        return route
    plan = stored["plan"]["plan"]
    # Custom plans may give a step count. Only a list of job steps can
    # identify a free-energy route.
    steps = plan.get("workflow_steps")
    if not isinstance(steps, list):
        return None
    for step in steps:
        if (isinstance(step, dict) and step.get("node_type") == "fep"
                and step.get("job_id") in (None, params.get("study_job_id") or job.name)):
            return "fep"
    return None


_ROUTE_NAMES = {
    "implicit": "implicit solvent", "vacuum": "a vacuum system",
    "membrane": "membrane embedding", "fep": "a free-energy (FEP / ABFE) topology",
}


def normalize_keep_waters(value):
    """Use the same spelling for a CLI value and a scalar DAG condition."""
    if isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    return value.strip().lower().replace("_", "-") if isinstance(value, str) else value


def resolve_keep_waters(requested: Optional[str], *, solvent_type: Optional[str],
                        job_dir: Optional[str], node_id: Optional[str] = None) -> dict:
    """``{"mode", "source", "note"}`` or a refusal (``{"refusal": {...}}``).

    ``requested`` is ``None`` when the caller did not ask: the default then
    steps aside for a route that cannot carry the waters, with a note. A
    request for waters on such a route is refused instead.
    """
    from mdclaw.node.failure import preflight_recovery

    mode = normalize_keep_waters(requested)
    if mode is not None and mode not in KEEP_WATERS_MODES:
        from mdclaw._common import create_choice_error

        error = create_choice_error("keep_waters", requested, KEEP_WATERS_MODES)
        error.update(preflight_recovery(job_dir, node_id, "Use --keep-waters none, metal-site or all."))
        return {"refusal": error}
    try:
        planned = planned_route_without_waters(job_dir)
    except ValueError as exc:
        record = "the job's progress.json" if isinstance(exc, _RouteProgressError) else "the study plan"
        return {"refusal": {
            "code": "study_plan_invalid", "message": str(exc), "errors": [str(exc)],
            **preflight_recovery(job_dir, node_id, f"Restore {record} before running prepare_complex."),
        }}
    dry = ("implicit", "vacuum")
    fixed_solvent = fixed_mode = None
    declared = {}
    if job_dir and node_id:
        from mdclaw.node.io import _read_node_json, _values_match

        # This step infers arguments for the execution guard. It can run
        # before the node exists, in which case no conditions are fixed.
        declared = (_read_node_json(job_dir, node_id) or {}).get("conditions") or {}
        fixed_solvent = next((s for s in (*dry, "explicit") if _values_match(declared.get("solvent_type"), s)), None)
        fixed_mode = normalize_keep_waters(declared.get("keep_waters"))
        if fixed_mode not in KEEP_WATERS_MODES:
            fixed_mode = None
    # Only dry routes name a prep solvent directly. FEP and membrane
    # describe later stages and must never be used as --solvent-type.
    planned_solvent = planned if planned in dry else None
    solvent_type = solvent_type or planned_solvent or "explicit"
    route = planned or (fixed_solvent if fixed_solvent in dry else None) or (
        solvent_type if solvent_type in dry else None)
    if route is None:
        return {"mode": mode or DEFAULT_KEEP_WATERS, "source": "argument" if mode else "default",
                "solvent_type": solvent_type, "note": None}
    from mdclaw.node.failure import condition_recovery

    # Only a plan or fixed solvent makes the dry route unavoidable. A
    # mistaken dry invocation can still satisfy fixed retention in explicit
    # solvent. Check the whole correction against both immutable conditions.
    solvent = planned_solvent or fixed_solvent or solvent_type
    if not planned and fixed_solvent not in dry and fixed_mode in ("all", "metal-site"):
        solvent = "explicit"
    keep = (fixed_mode or mode or DEFAULT_KEEP_WATERS) if not planned and solvent == "explicit" else "none"
    action = f"Run prepare_complex --solvent-type {solvent} --keep-waters {keep}"
    action += " and report the omitted waters." if keep == "none" else "."
    recovery = {"next_action": action}
    if declared:
        recovery = condition_recovery(
            job_dir, node_id, ("solvent_type", "keep_waters"), action,
            corrected={"solvent_type": solvent, "keep_waters": keep})
    if recovery.get("retry_same_node") is False:
        message = (f"The fixed prep conditions conflict with {_ROUTE_NAMES[route]}, "
                   f"which requires --solvent-type {solvent} --keep-waters {keep}.")
    elif keep != "none" or (fixed_solvent and fixed_solvent != solvent_type):
        message = (f"The requested preparation does not satisfy the node conditions. "
                   f"{_ROUTE_NAMES[route]} cannot carry crystal waters.")
    elif mode in (None, "none"):
        return {"mode": "none", "source": "argument" if mode else f"default for {route}",
                "route": route, "solvent_type": solvent_type,
                "note": None if mode else (
                    f"Crystal waters are not kept: {_ROUTE_NAMES[route]} does not support them.")}
    else:
        message = (f"--keep-waters {mode} was requested, but this preparation is for "
                   f"{_ROUTE_NAMES[route]}, which cannot carry crystal waters yet.")
    return {"refusal": {
        "code": "crystal_waters_route_unsupported", "message": message, "errors": [message],
        "context": {"field": "keep_waters", "requested": mode, "route": route},
        **recovery,
    }}


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def read_source_pdb(path: Path, *, split_chain_on_ter: bool = False):
    """Give Gemmi unambiguous residue and chain columns for extended water names.

    Gemmi treats column 21 as part of a two-character chain. After parsing,
    TIP3 with a blank chain and TIP on chain 3 would be indistinguishable.
    Substitute unused three-column names only for recognized water blocks
    and restore them before inspecting chains or recording their identities.
    """
    from itertools import product
    from string import ascii_uppercase, digits

    import gemmi

    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    aliases = {name for name in water_resnames() if len(name) == 4}
    if path.suffix.lower() not in (".pdb", ".ent"):
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    content = path.read_bytes()
    upper = content.upper()
    if not any(name.encode() in upper for name in aliases):
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    # Keep byte offsets even for files with non-ASCII comments.
    lines = [line.decode("latin-1") for line in content.splitlines(keepends=True)]
    blocks = _pdb_residue_blocks(lines)
    used = {lines[block[0]][17:20] for block in blocks}
    tokens = ("".join(chars) for chars in product(digits + ascii_uppercase, repeat=3))
    replacements = {}
    for block in blocks:
        name = lines[block[0]][17:21].upper()
        if name not in aliases or not is_water_block(lines, block):
            continue
        if name not in replacements:
            token = next((t for t in tokens if t not in used), None)
            if token is None:
                raise ValueError(f"No unused three-column PDB residue name to represent water {name}.")
            replacements[name] = token
        for i in block:
            lines[i] = lines[i][:17] + replacements[name] + " " + lines[i][21:]
    if not replacements:
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    structure = gemmi.read_pdb_string("".join(lines).encode("latin-1"), split_chain_on_ter=split_chain_on_ter)
    if structure.name == "string":
        structure.name = path.stem
    original = {token: name for name, token in replacements.items()}
    for model in structure:
        for chain in model:
            for residue in chain:
                if residue.name in original:
                    residue.name = original[residue.name]
    return structure


def _quality_value(column, row: int) -> Optional[float]:
    """Read the deposited number, without inventing a value for unknown quality."""
    import gemmi

    if not column:
        return None
    # CIF permits a parenthesized standard uncertainty after the number.
    value = gemmi.cif.as_string(column[row - 1]).partition("(")[0]
    if not value:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _position_quality(position: dict) -> tuple[float, float]:
    """Known positive occupancy wins. At equal occupancy prefer measured, lower B."""
    occ, b = position["occupancy"], position["b_iso"]
    return (-occ if occ is not None else 0.0, b if b is not None else math.inf)


def _read_deposit(structure_file: str | Path) -> tuple[list[dict], list[tuple[float, float, float]]]:
    """``(waters, non-water heavy-atom positions)`` of the model prep reads (the first).

    Keep all oxygen positions of a water together until the distance and
    clash checks. The solute follows the same alternate locations as split.
    """
    import gemmi

    structure, block = read_source_structure(Path(structure_file), preserve_partitions=True, index_rows=True)
    if block is not None:
        occupancy = block.find_values("_atom_site.occupancy")
        b_iso = block.find_values("_atom_site.B_iso_or_equiv")
    # Use the very same PDB writer as split_molecules. Python round() and
    # Gemmi disagree at half-milliangstrom ties. Project a copy of the first
    # model so PDB chain length limits never change the author identities.
    model = structure[0]
    projection = gemmi.Structure()
    projection.add_model(model)
    for chain in projection[0]:
        chain.name = "A"
    coords = iter(
        (float(line[30:38]), float(line[38:46]), float(line[46:54]))
        for line in projection.make_minimal_pdb().splitlines()
        if line.startswith(("ATOM  ", "HETATM"))
    )
    waters: list[dict] = []
    deposited: list[tuple[float, float, float]] = []
    for chain in model:
        for residue in chain:
            atoms = [(a, next(coords)) for a in residue]
            name = residue.name.strip().upper()
            if not is_water_residue(name, (a.element.name for a, _ in atoms)):
                # Match split_molecules. An unused B conformer on a retained
                # chain is not an omitted component (8FNS waters 301 and 305).
                selected_altlocs = solute_altlocs(residue)
                deposited.extend(xyz for a, xyz in atoms
                                 if not a.element.is_hydrogen and a.altloc in selected_altlocs)
                continue
            # A single residue can still contain several water sites. Each
            # blank oxygen or repeated altloc starts a new set of alternatives.
            groups: list[dict] = []
            for atom, xyz in atoms:
                if atom.element.name != "O":
                    continue
                alt = atom.altloc.strip("\0 ")
                if not groups or not alt or "" in groups[-1] or alt in groups[-1]:
                    groups.append({})
                groups[-1][alt] = {
                    "altloc": alt, "xyz": xyz,
                    "occupancy": atom.occ if block is None else _quality_value(occupancy, atom.serial),
                    "b_iso": atom.b_iso if block is None else _quality_value(b_iso, atom.serial),
                }
            for positions in groups:
                waters.append({
                    "author_chain": chain.name,
                    "resnum": residue.seqid.num,
                    "icode": str(residue.seqid.icode or "").strip(),
                    "resname": name,
                    "positions": list(positions.values()),
                })
    # Disambiguate before filtering so even excluded sites retain stable IDs.
    keys = [(w["author_chain"], w["resnum"], w["icode"]) for w in waters]
    counts = Counter(keys)
    for index, (water, key) in enumerate(zip(waters, keys)):
        if water["resnum"] is None or counts[key] > 1:
            water["source_water_index"] = index
    return waters, deposited


def _read_solute(pdb_files: Iterable[str | Path]) -> dict[str, list]:
    """Prepared atoms by the role they play for a water: heavy, hydrogen, ion, metal."""
    from mdclaw.chemistry_constants import is_standard_bare_ion_resname
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    atoms: dict[str, list] = {"heavy": [], "hydrogen": [], "ion": [], "metal": []}
    for pdb_file in pdb_files:
        lines = Path(pdb_file).read_text(errors="ignore").splitlines()
        for block in _pdb_residue_blocks(lines):
            first = lines[block[0]].ljust(80)
            if is_water_block(lines, block):
                continue
            resname = first[17:21].strip()
            for index in block:
                line = lines[index].ljust(80)
                xyz = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
                element = line[76:78].strip().upper() or line[12:16].strip()[:1].upper()
                if len(block) == 1 and (is_standard_bare_ion_resname(resname) or multivalent_metal(resname)):
                    atoms["ion"].append(xyz)
                    if multivalent_metal(resname):
                        atoms["metal"].append({
                            "resname": resname, "chain": first[21].strip(),
                            "resnum": first[22:26].strip(), "icode": first[26].strip(),
                            "file": str(pdb_file), "xyz": xyz})
                elif element in ("H", "D"):
                    atoms["hydrogen"].append(xyz)
                else:
                    atoms["heavy"].append(xyz)
    return atoms


def _nearest(points: Any, xyz: Any) -> float:
    import numpy as np

    return float(np.sqrt(((points - xyz) ** 2).sum(axis=1).min())) if len(points) else float("inf")


def _clash(xyz: Any, heavy: Any, hydrogen: Any, ion: Any) -> Optional[float]:
    """The offending distance when a water oxygen sits on a prepared atom, else None."""
    for points, cutoff in ((heavy, CLASH_HEAVY_ANGSTROM), (hydrogen, CLASH_HYDROGEN_ANGSTROM),
                           (ion, CLASH_ION_ANGSTROM)):
        distance = _nearest(points, xyz)
        if distance < cutoff - DISTANCE_EPSILON:
            return distance
    return None


def _water_hydrogens(oxygen: Any, metals: Any, heavy: Any, hydrogen: Any) -> Any:
    """Two hydrogens (0.957 A, 104.5 deg) for one oxygen.

    A metal-bound water points its bisector away from the metal(s) and only
    turns about that axis; any other water also tries every direction. Of the
    candidates the one whose closest contact is widest is taken.
    """
    import numpy as np

    near_metals = metals[np.linalg.norm(metals - oxygen, axis=1) <= SHELL_LIMIT] if len(metals) else metals
    axis = None
    if len(near_metals):
        away = oxygen - near_metals
        axis = (away / np.linalg.norm(away, axis=1)[:, None]).sum(axis=0)
        if np.linalg.norm(axis) < 0.2:      # bridging, metals on opposite sides
            axis = np.cross(away[0], np.eye(3)[np.argmin(np.abs(away[0]))])
    if axis is not None:
        axes = [axis / np.linalg.norm(axis)]
    else:
        k = np.arange(48) + 0.5
        z, phi = 1 - 2 * k / 48, np.pi * (1 + 5 ** 0.5) * k
        r = np.sqrt(1 - z ** 2)
        axes = list(np.stack([r * np.cos(phi), r * np.sin(phi), z], axis=1))
    # Hydrogens are allowed closer to each other than to nothing at all, so
    # the two kinds are compared after shifting the hydrogen distances.
    near_heavy = heavy[((heavy - oxygen) ** 2).sum(axis=1) < 25.0] if len(heavy) else heavy
    near_h = hydrogen[((hydrogen - oxygen) ** 2).sum(axis=1) < 25.0] if len(hydrogen) else hydrogen
    best, best_score = None, -np.inf
    for u in axes:
        v0 = np.cross(u, np.eye(3)[np.argmin(np.abs(u))])
        v0 /= np.linalg.norm(v0)
        w0 = np.cross(u, v0)
        for angle in np.arange(12) * np.pi / 12:
            v = np.cos(angle) * v0 + np.sin(angle) * w0
            pair = np.stack([oxygen + 0.586 * u + 0.757 * v, oxygen + 0.586 * u - 0.757 * v])
            score = min(min(_nearest(near_heavy, h), _nearest(near_h, h) + 0.3) for h in pair)
            if score > best_score:
                best, best_score = pair, score
    return best


def _cycle_winner(remaining: set[int], preferred: list[set[int]], conflicts: list[set[int]]) -> int:
    """Break a tie inside a preference cycle with no higher-priority outside contender."""
    def visit(start: int, seen: set[int], *, reverse: bool) -> None:
        stack = [start]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            neighbours = preferred[node] if reverse else conflicts[node] - preferred[node]
            stack.extend(neighbours & remaining)

    # Traverse from winners to losers. The last traversal root lies in a
    # source strongly connected component: any other component able to
    # reach it would have visited it earlier or started a later traversal.
    seen: set[int] = set()
    for node in sorted(remaining):
        if node not in seen:
            root = node
            visit(root, seen, reverse=False)
    # Following preferences back from that root now visits only its cycle.
    cycle: set[int] = set()
    visit(root, cycle, reverse=True)
    return min(cycle)


def _nonoverlapping_positions(candidates: list[list[dict]]) -> dict[int, dict]:
    """Resolve competing oxygen positions before discarding any viable water.

    Within a residue the higher quality altloc wins. Between residues a
    metal contact wins first, then quality. A position can eliminate its
    neighbours only after all the positions preferred to it have lost.
    """
    import numpy as np

    # Altlocs within each residue are already ordered by occupancy and B.
    ranked = sorted(
        ("metal" not in pos, *_position_quality(pos), i, j)
        for i, group in enumerate(candidates) for j, pos in enumerate(group)
        if "reason" not in pos
    )
    xyz = np.asarray([candidates[i][j]["xyz"] for *_, i, j in ranked])
    conflicts = [set() for _ in ranked]
    preferred = [set() for _ in ranked]
    by_water: dict[int, list[int]] = {}
    for n, (*_, i, j) in enumerate(ranked):
        # Earlier positions outrank this one at overlapping sites, except
        # that alternative positions of the same water compete by quality
        # even when far apart or on different sides of the shell boundary.
        distances = np.linalg.norm(xyz[:n] - xyz[n], axis=1)
        nearby = np.flatnonzero(distances < DUPLICATE_WATER_ANGSTROM - DISTANCE_EPSILON)
        alternatives = by_water.setdefault(i, [])
        for k in set(nearby.tolist()).union(alternatives):
            conflicts[n].add(k)
            conflicts[k].add(n)
            if ranked[k][-2] == i and ranked[k][-1] > j:
                preferred[k].add(n)
            else:
                preferred[n].add(k)
        alternatives.append(n)

    accepted = {}
    remaining = set(range(len(ranked)))
    while remaining:
        ready = [n for n in remaining if preferred[n].isdisjoint(remaining)]
        # A mixed intra/inter-residue preference cycle has no outright
        # winner. Break that tie by the same global metal/quality ordering.
        for n in ready or [_cycle_winner(remaining, preferred, conflicts)]:
            *_, i, j = ranked[n]
            accepted[i] = candidates[i][j]
            remaining.remove(n)
            remaining.difference_update(conflicts[n])
    return accepted


def select_crystal_waters(structure_file: str | Path, solute_files: Iterable[str | Path],
                          *, mode: str) -> dict:
    """Choose the crystal waters of ``structure_file`` that go with the prepared solute.

    Returns ``{"kept", "dropped", "found", "not_selected"}``. ``kept`` entries
    carry the oxygen and hydrogen positions. ``dropped`` names the waters the
    mode asked for and that were not kept, each with a ``reason``. A water is
    chosen by its distance to retained atoms, never by its chain: deposits
    often put waters in a chain of their own.
    """
    import numpy as np

    waters, deposited = _read_deposit(structure_file)
    result: dict[str, Any] = {"kept": [], "dropped": [], "found": len(waters), "not_selected": 0,
                              "not_selected_ids": []}
    solute = _read_solute(solute_files) if waters and mode != "none" else None
    if not solute or (mode == "metal-site" and not solute["metal"]) or not (solute["heavy"] or solute["ion"]):
        result["not_selected_ids"] = [describe_water(w) for w in waters]
        result["not_selected"] = len(waters)
        return result
    heavy, hydrogen, ion = (np.array(solute[k], dtype=float).reshape(-1, 3)
                            for k in ("heavy", "hydrogen", "ion"))
    metals = solute["metal"]
    metal_xyz = np.array([m["xyz"] for m in metals], dtype=float).reshape(-1, 3)
    retained = np.vstack([heavy, ion])
    deposited_xyz = np.array(deposited, dtype=float).reshape(-1, 3)

    chosen = []
    for water in waters:
        positions = water.pop("positions")
        occupied = [p for p in positions if p["occupancy"] is None or p["occupancy"] > 0]
        if not occupied:
            result["dropped"].append({**water, **positions[0], "reason": "zero_occupancy"})
            continue
        # Rank only positions eligible for this mode. A low B factor breaks
        # occupancy ties, then the altloc label makes exact ties deterministic.
        candidates = []
        for pos in sorted(occupied, key=lambda p: (*_position_quality(p), p["altloc"])):
            candidate = {**water, **pos}
            if len(metals):
                distances = np.linalg.norm(metal_xyz - pos["xyz"], axis=1)
                nearest = int(distances.argmin())
                if distances[nearest] <= SHELL_LIMIT:
                    candidate["metal"] = {k: metals[nearest][k] for k in ("resname", "chain", "resnum", "icode", "file")}
                    candidate["metal_distance_angstrom"] = round(float(distances[nearest]), 2)
            if "metal" in candidate or mode == "all":
                candidates.append(candidate)
        if not candidates:
            result["not_selected_ids"].append(describe_water(water))
            result["not_selected"] += 1
            continue
        chosen.append(candidates)
    # Static exclusions apply independently of other deposited waters.
    for group in chosen:
        for water in group:
            xyz = np.asarray(water["xyz"])
            if ("metal" not in water
                    and _nearest(deposited_xyz, xyz) < _nearest(retained, xyz) - OWNER_SLACK_ANGSTROM - DISTANCE_EPSILON):
                water["reason"] = "belongs_to_unselected_component"
            elif (clash := _clash(xyz, heavy, hydrogen, ion)) is not None:
                water["reason"] = "clashes_with_prepared_solute"
                water["clash_angstrom"] = round(clash, 2)

    accepted = _nonoverlapping_positions(chosen)
    for i, group in enumerate(chosen):
        if i not in accepted:
            group[0].setdefault("reason", "alternative_position_of_a_kept_water")
            result["dropped"].append(group[0])

    # Keep the deposit order among equal-occupancy sites for residue numbering
    # and hydrogen placement, independently of the B-factor clash tie-break.
    result["kept"] = [accepted[i] for i in sorted(accepted)]
    result["kept"].sort(key=lambda w: ("metal" not in w, _position_quality(w)[0]))
    oxygens = np.array([w["xyz"] for w in result["kept"]], dtype=float).reshape(-1, 3)
    placed: list = []
    for index, water in enumerate(result["kept"]):
        others = np.vstack([heavy, ion, np.delete(oxygens, index, axis=0)])
        near_h = np.vstack([hydrogen, np.array(placed, dtype=float).reshape(-1, 3)])
        pair = _water_hydrogens(oxygens[index], metal_xyz, others, near_h)
        placed.extend(pair)
        water["hydrogens"] = [tuple(float(v) for v in h) for h in pair]
    return result


def write_waters_pdb(kept: list[dict], output_file: str | Path) -> None:
    """Write kept waters as residues 1..N, a new chain every 9999 (the PDB field)."""
    lines, serial = [], 0
    for index, water in enumerate(kept):
        chain = chr(ord("A") + index // 9999)
        if index and index % 9999 == 0:
            lines.append("TER")
        for name, element, xyz in (("O", "O", water["xyz"]), ("H1", "H", water["hydrogens"][0]),
                                   ("H2", "H", water["hydrogens"][1])):
            serial += 1
            lines.append(
                f"HETATM{(serial - 1) % 99999 + 1:5d}  {name:<3s} {KEPT_WATER_RESNAME:<3s} {chain}"
                f"{index % 9999 + 1:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}"
                f"  1.00  0.00          {element:>2s}")
    Path(output_file).write_text("\n".join([*lines, "TER", "END", ""]))


def source_water_id(entry: dict) -> str:
    number = entry["resnum"]
    if number is None:
        number = f"site-{entry['source_water_index'] + 1}"
    identity = f"{entry['author_chain']}:{number}{entry['icode']}"
    if entry["resnum"] is not None and "source_water_index" in entry:
        identity += f"@site-{entry['source_water_index'] + 1}"
    return identity


def describe_water(entry: dict) -> str:
    text = f"{entry['resname']} {source_water_id(entry)}"
    metal = entry.get("metal")
    if metal:
        text += f" ({entry['metal_distance_angstrom']} A from {metal['resname']} {metal['chain']}:{metal['resnum']})"
    return text


def summarize(block: dict) -> dict:
    """The record as results and node metadata carry it: long lists cut, counts kept."""
    short = dict(block)
    for key in ("kept", "dropped", "not_selected_ids"):
        entries = block.get(key) or []
        if len(entries) > MAX_LISTED:
            short[key] = entries[:MAX_LISTED]
            short[f"{key}_truncated"] = True
    return short


# ---------------------------------------------------------------------------
# Recognising kept waters downstream
# ---------------------------------------------------------------------------


def variant_output_path(directory: Path, stem: str, *, node_mode: bool) -> Path:
    """Allocate a direct variant's PDB and record together, as prep does for merge directories."""
    path = directory / f"{stem}.pdb"
    if not node_mode:
        index = 1
        while path.exists() or path.with_suffix(".crystal_waters.json").exists():
            index += 1
            path = directory / f"{stem}_{index}.pdb"
    return path.resolve()


def _direct_water_record_path(pdb_file):
    pdb = Path(pdb_file).resolve()
    sidecar = pdb.with_suffix(".crystal_waters.json")
    if sidecar.is_file():
        return sidecar
    parent = pdb.parent
    # New derived DAG bundles carry the PDB name and digest inside the
    # record. They remain usable outside the original node directory.
    shared = parent / CRYSTAL_WATERS_FILE
    if shared.is_file():
        from mdclaw._common import sha256_file

        record = json.loads(shared.read_text())
        if "output_pdb_sha256" in record:
            if record.get("output_file") == pdb.name or record["output_pdb_sha256"] == sha256_file(pdb):
                return shared
            return None
        if pdb.name == "merged.pdb":
            return shared
        # Legacy variants used a common name. Bind it by the node manifest
        # or, in a copied single-PDB bundle, the validated water identities.
        manifest = parent.parent / "node.json"
        if parent.name == "artifacts" and manifest.is_file():
            artifacts = json.loads(manifest.read_text()).get("artifacts") or {}
            if artifacts.get("merged_pdb") == f"artifacts/{pdb.name}" and artifacts.get("crystal_waters"):
                return parent.parent / artifacts["crystal_waters"]
        elif list(parent.glob("*.pdb")) == [pdb]:
            return shared
    if pdb.name == "merged.pdb" and parent.name.split("_")[0] == "merge":
        legacy = parent.parent / CRYSTAL_WATERS_FILE
        # A shared record predating per-merge directories cannot identify
        # a later water-free merge_N. Never inherit its retained waters.
        if legacy.is_file() and (parent.name == "merge" or water_residue_indices(pdb)):
            return legacy
    return None


def _record_error(reason) -> dict:
    message = f"Cannot verify prepared crystal waters: {reason}"
    return {"success": False, "code": "crystal_water_record_invalid",
            "message": message, "errors": [message], "error_type": "ValidationError",
            "next_action": "Restore the PDB with its matching prep or solvation record, or branch a new prep "
                           "and use its artifacts together."}


def _validate_water_record(record: dict) -> None:
    """Check the fields used by derived prep tools before they start a node."""
    if not isinstance(record, dict):
        raise ValueError("expected a crystal water record")
    if record.get("mode_source") not in ("argument", "default", *(f"default for {r}" for r in _ROUTE_NAMES)):
        raise ValueError("missing or invalid mode_source")
    for key in ("kept", "dropped"):
        entries = record.get(key)
        count = record.get(f"{key}_count")
        if (not isinstance(entries, list) or type(count) is not int or count != len(entries)
                or not all(isinstance(item, dict) for item in entries)):
            raise ValueError(f"missing or inconsistent {key} list or count")
    if not isinstance(record.get("not_selected_ids", []), list):
        raise ValueError("invalid not_selected_ids")
    for water in record["kept"]:
        if (not all(isinstance(water.get(k), str) for k in ("resname", "author_chain", "icode", "merged_chain"))
                or not isinstance(water.get("merged_resnum"), int)
                or not (type(water.get("resnum")) is int or (
                    "resnum" in water and water["resnum"] is None and "source_water_index" in water))
                or ("source_water_index" in water and
                    (type(water["source_water_index"]) is not int or water["source_water_index"] < 0))):
            raise ValueError("incomplete water identity")
        if "metal" in water:
            metal = water["metal"]
            if (not isinstance(metal, dict) or not isinstance(metal.get("resname"), str)
                    or not isinstance(metal.get("chain"), str) or not isinstance(metal.get("resnum"), (str, int))
                    or not isinstance(water.get("metal_distance_angstrom"), (int, float))):
                raise ValueError("incomplete metal contact")


def prepared_water_record(pdb_file, job_dir, node_id, *, require_record=False) -> dict:
    """Check the nearest prep record against its own PDB before starting work."""
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    try:
        if job_dir and node_id:
            from mdclaw._node import _find_ancestor_node_id, _read_artifact_from_node

            # Resolve the PDB and record from one prep, even if it has no
            # record. Never pair an explicit override with a different prep.
            prep = _find_ancestor_node_id(job_dir, node_id, "prep")
            merged = _read_artifact_from_node(job_dir, prep, "merged_pdb") if prep else None
            if not prep:
                return {"refusal": {
                    "success": False, "code": "input_resolution_blocked", "error_type": "ValidationError",
                    "message": "A prepared PDB requires a completed prep ancestor in node mode.",
                    "next_action": "Create a child of a completed prep that provides merged_pdb.",
                    "retry_same_node": False,
                }}
            if not merged or Path(pdb_file).resolve() != Path(merged).resolve():
                message = f"The input PDB must be the merged_pdb of the nearest prep node ({prep})."
                return {"refusal": {
                    "success": False, "code": "input_resolution_blocked", "error_type": "ValidationError",
                    "message": message, "errors": [message],
                    "next_action": "Omit --pdb-file to use the parent prep, or create a child of the intended prep.",
                }}
            path = _read_artifact_from_node(job_dir, prep, "crystal_waters") if prep else None
            require_record = True
        else:
            path = _direct_water_record_path(pdb_file)
        if not path and not require_record:
            return {}
        record = json.loads(Path(path).read_text()) if path else {}
        lines = Path(pdb_file).read_text().splitlines()
        water = [b for b in _pdb_residue_blocks(lines) if is_water_block(lines, b)]
        if not path:
            return {"refusal": _record_error("water without a prep record")} if water else {}
        _validate_water_record(record)
        if "output_pdb_sha256" in record:
            from mdclaw._common import sha256_file

            if record["output_pdb_sha256"] != sha256_file(pdb_file):
                raise ValueError("prepared PDB differs from its crystal water record")
        kept = record["kept"]
        if len(kept) != len(water):
            raise ValueError("water count differs from prep")
        for entry, block in zip(kept, water):
            key = (entry["merged_chain"], str(entry["merged_resnum"]), "")
            oxygen = lines[block[0]]
            if _water_key(oxygen) != key or [lines[i][12:16].strip() for i in block] != ["O", "H1", "H2"]:
                raise ValueError(f"wrong identity or incomplete water at {key}")
            xyz = [float(oxygen[i:i+8]) for i in (30, 38, 46)]
            if xyz != entry["oxygen_xyz_angstrom"]:
                raise ValueError(f"oxygen coordinates differ from prep at {key}")
        return record
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"refusal": _record_error(exc)}


def recorded_water_keys(record: dict) -> set[tuple[str, str, str]]:
    return {(w["merged_chain"], str(w["merged_resnum"]), "") for w in record.get("kept", [])}


def water_residue_indices(pdb_file: str | Path, keys: Optional[set] = None) -> list[int]:
    """0-based residue positions of the waters in a PDB (only those in ``keys`` if given)."""
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    lines = Path(pdb_file).read_text(errors="ignore").splitlines()
    return [i for i, block in enumerate(_pdb_residue_blocks(lines))
            if is_water_block(lines, block) and (keys is None or _water_key(lines[block[0]]) in keys)]


def drop_residues(source: str | Path, output: str | Path,
                  indices: Optional[Iterable[int]] = None) -> tuple[int, int]:
    """Drop selected waters (all if omitted) and return residue and atom counts."""
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    lines = Path(source).read_text().splitlines(keepends=True)
    blocks = _pdb_residue_blocks(lines)
    gone: set[int] = set()
    count = 0
    candidates = range(len(blocks)) if indices is None else set(indices)
    for i in candidates:
        if not is_water_block(lines, blocks[i]):
            if indices is not None:
                raise ValueError(f"residue {i} of {source} is not water")
            continue
        gone.update(blocks[i])
        count += 1
    if gone or Path(output) != Path(source):
        Path(output).write_text("".join(line for i, line in enumerate(lines) if i not in gone))
    return count, len(gone)


def kept_waters_unsupported(tool: str, count: int, *, job_dir: Optional[str],
                            node_id: Optional[str]) -> dict:
    """Omission can be requested on this node unless its conditions forbid it."""
    from mdclaw.node.failure import condition_recovery

    message = (f"The prepared structure carries {count} kept crystal water(s), which {tool} does not "
               "support yet.")
    recovery = condition_recovery(
        job_dir, node_id, "drop_crystal_waters",
        f"Run {tool} with --drop-crystal-waters added to the other options to omit these waters.")
    return {
        "code": "crystal_waters_tool_unsupported",
        "message": message,
        **recovery,
        "hints": ["Report the missing structural waters as a limitation of the model."],
        "context": {"tool": tool, "crystal_waters": count},
    }


def _solvated_count(block: dict, statistics: Optional[dict], actual: set[int]) -> int:
    """Validate the same solv record for DAG and standalone topology inputs."""
    if not isinstance(block, dict) or type(block.get("count")) is not int or block["count"] < 0:
        raise ValueError("missing or invalid crystal water count on solv")
    count = block["count"]
    if statistics is None:
        statistics = {}
    if not isinstance(statistics, dict):
        raise ValueError("invalid solvation statistics")
    for reported in (statistics.get("crystal_waters", count), block.get("recorded_by_prep", count)):
        if type(reported) is not int or reported != count:
            raise ValueError("inconsistent crystal water counts on solv")
    if count or "residue_indices" in block or "bulk_waters" in statistics:
        if count > len(actual) or statistics.get("bulk_waters", len(actual) - count) != len(actual) - count:
            raise ValueError("solv water counts differ from the PDB")
        if "residue_indices" in block:
            indices = block["residue_indices"]
            if (not isinstance(indices, list) or len(indices) != count
                    or any(type(i) is not int or i not in actual for i in indices)
                    or len(set(indices)) != count):
                raise ValueError("invalid crystal water residue positions on solv")
    return count


def _solvation_bundle(pdb: Path) -> Optional[dict]:
    """Return the matching portable water or membrane bundle, if present."""
    from mdclaw._common import sha256_file

    matched = None
    for filename in ("solvation_metadata.json", "membrane_metadata.json"):
        path = pdb.parent / filename
        if not path.is_file():
            continue
        info = json.loads(path.read_text())
        if not isinstance(info, dict) or not isinstance(info.get("output_file"), str) or not info["output_file"]:
            raise ValueError(f"missing output_file in {filename}")
        same_name = Path(info["output_file"]).name == pdb.name
        if "output_pdb_sha256" in info:
            if info["output_pdb_sha256"] != sha256_file(pdb):
                if same_name:
                    raise ValueError(f"solvated PDB differs from {filename}")
                continue
            if "crystal_waters" not in info:
                raise ValueError(f"missing crystal water record in {filename}")
        elif not same_name:
            continue
        # Failed identity checks can leave a parseable PDB beside a failure
        # report. Only trust a matching bundle. Legacy records omit success.
        if info.get("success", True) is not True:
            reason = info.get("code") or "unsuccessful solvation"
            raise ValueError(f"{filename} reports {reason}. Repeat solvation before building a topology")
        if matched is not None:
            raise ValueError("multiple matching solvation records")
        if filename == "membrane_metadata.json":
            info["is_membrane"] = True
        matched = info
    return matched


def _checked_solvation(pdb: Path, bundle, job_dir, node_id, solv) -> dict:
    """Cross-check all available accounts of the same box, including explicit zeroes."""
    from mdclaw._node import _find_ancestor_node_id, _read_artifact_from_node, _read_metadata_field

    records = []
    is_membrane = bool(solv and _read_metadata_field(job_dir, solv, "is_membrane"))
    if bundle is not None:
        parameters = bundle.get("parameters") or {}
        if not isinstance(parameters, dict):
            raise ValueError("invalid solvation parameters")
        is_membrane = is_membrane or bool(bundle.get("is_membrane") or parameters.get("is_membrane"))
        records.append((bundle.get("crystal_waters", {"count": 0}), bundle.get("statistics")))
    if solv:
        block = _read_metadata_field(job_dir, solv, "crystal_waters")
        if block is not None:
            records.append((block, None))

    # Both records describe the same potentially large PDB. Scan it once.
    actual = set(water_residue_indices(pdb)) if records else set()
    counts = {_solvated_count(block, statistics, actual) for block, statistics in records}
    indices = {tuple(block["residue_indices"]) for block, _ in records if "residue_indices" in block}
    dropped = {block["dropped"] for block, _ in records if "dropped" in block}
    if solv:
        # Compare prep with its own PDB. Bulk water reuses residue identifiers.
        prep = _find_ancestor_node_id(job_dir, node_id, "prep")
        merged = _read_artifact_from_node(job_dir, prep, "merged_pdb") if prep else None
        if merged:
            record = prepared_water_record(merged, job_dir, node_id, require_record=True)
            if "refusal" in record:
                return record
            expected = len(record.get("kept", []))
            if dropped:
                if not is_membrane or dropped != {expected}:
                    raise ValueError("inconsistent membrane crystal water removal")
                expected = 0
            counts.add(expected)
        elif prep and _read_artifact_from_node(job_dir, prep, "crystal_waters"):
            raise ValueError("missing prepared PDB for crystal water record")
    if len(counts) > 1 or len(indices) > 1:
        raise ValueError("conflicting crystal water records for this solvated box")
    result = {"solvated": True, "count": next(iter(counts), 0)}
    if is_membrane:
        result["is_membrane"] = True
    if bundle:
        if "box_dimensions" in bundle:
            result["box_dimensions"] = bundle["box_dimensions"]
        from mdclaw.forcefield_catalog import normalize_water

        models = set()
        for model in (parameters.get("water_model"), bundle.get("water_model")):
            if model is None:
                continue
            if not isinstance(model, str) or not model.strip():
                raise ValueError("the solvation bundle water_model must be a nonempty string")
            models.add(normalize_water(model) or model)
        if len(models) > 1:
            raise ValueError("conflicting water models in the solvation bundle")
        if models:
            result["water_model"] = models.pop()
    return result


def topology_water_record(pdb_file, job_dir, node_id) -> dict:
    """Resolve the input stage and reconcile portable metadata with its DAG."""
    try:
        pdb = Path(pdb_file).resolve()
        solv = None
        if job_dir and node_id:
            from mdclaw._node import _find_ancestor_node_id

            solv = _find_ancestor_node_id(job_dir, node_id, "solv")
        bundle = _solvation_bundle(pdb)
        if solv or bundle is not None:
            return _checked_solvation(pdb, bundle, job_dir, node_id, solv)
        return prepared_water_record(pdb, job_dir, node_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"refusal": _record_error(exc)}


def topology_water_count(pdb_file: Path, job_dir, node_id) -> int:
    """Count recorded waters only. Bulk waters may repeat the same PDB ids."""
    return retained_water_count(topology_water_record(pdb_file, job_dir, node_id))


def retained_water_count(record: dict) -> int:
    """Use the retained subset of a box or the retained list of a prep."""
    if "refusal" in record:
        raise ValueError(record["refusal"]["message"])
    return record["count"] if record.get("solvated") else len(record.get("kept", []))


def membrane_topology_refusal(record: dict, *, job_dir, node_id, is_membrane=False) -> Optional[dict]:
    """A builder can select a membrane, but cannot undo the box's membrane origin."""
    if "refusal" in record:
        return record["refusal"]
    if not (is_membrane or record.get("is_membrane")) or not retained_water_count(record):
        return None

    message = "A membrane topology cannot contain retained crystal waters."
    action = ("Rebuild the membrane from the prepared structure with embed_in_membrane "
              "--drop-crystal-waters, then build the topology from the new box.")
    recovery = {"next_action": action}
    if job_dir and node_id:
        from mdclaw._node import _find_ancestor_node_id
        from mdclaw.node.failure import _branch_recovery

        prep = _find_ancestor_node_id(job_dir, node_id, "prep")
        if prep:
            recovery = _branch_recovery(job_dir, "solv", [prep], action)
    return {"success": False, "code": "crystal_waters_route_unsupported",
            "error_type": "ValidationError", "message": message, "errors": [message], **recovery}


def dry_topology_refusal(record: dict, *, job_dir: Optional[str] = None,
                         node_id: Optional[str] = None, dry_options: tuple[str, ...] = ()) -> Optional[dict]:
    """A late change to GB or vacuum may drop default waters only before solvation."""
    if "refusal" in record:
        return record["refusal"]
    if record.get("solvated"):
        from mdclaw.node.failure import condition_recovery

        message = "A solvated box cannot be used as input for an implicit or vacuum topology."
        code = "crystal_waters_route_unsupported" if record["count"] else "implicit_solvent_explicit_box_conflict"
        return {"success": False, "code": code, "message": message, "errors": [message],
                "error_type": "ValidationError",
                **condition_recovery(
                    job_dir, node_id, dry_options,
                    "Build a periodic explicit topology from this box, or branch directly from "
                    "prepare_complex --keep-waters none and skip solv for implicit solvent or vacuum.")}
    if record.get("mode_source") != "argument" or not record.get("kept"):
        return None
    from mdclaw.node.failure import prep_branch_recovery

    message = "Explicitly retained crystal waters require an explicit solvent box."
    return {"success": False, "code": "crystal_waters_route_unsupported",
            "message": message, "errors": [message],
            **prep_branch_recovery(
                job_dir, node_id, "Run a new prep with --keep-waters none, repeat any derived prep steps "
                "and build a new topology from it, or solvate the original prep first.")}


def derive_water_record(result: dict, record: dict, output: Path, directory: Path, *,
                        node_id, extraction: Optional[str] = None) -> dict:
    """Track the parent's prepared waters across a prep edit or fragment extraction.

    Each child writes its own record, even when no water survives. The fragment
    legs deliberately exclude all waters. Substitutions keep their original
    coordinates unless a rebuilt atom now overlaps the oxygen.
    """
    import numpy as np

    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    if not record.get("kept"):
        return {}
    lines = output.read_text().splitlines()
    blocks = _pdb_residue_blocks(lines)
    indices = {_water_key(lines[b[0]]): i for i, b in enumerate(blocks) if is_water_block(lines, b)}
    atoms = _read_solute([output])
    heavy, hydrogen, ion = (np.asarray(atoms[k], dtype=float).reshape(-1, 3)
                            for k in ("heavy", "hydrogen", "ion"))
    kept, dropped, clashes = [], [], []
    for water in record["kept"]:
        key = (water["merged_chain"], str(water["merged_resnum"]), "")
        if extraction:
            reason = extraction
        elif key not in indices:
            reason = "missing_after_edit"
        else:
            distance = _clash(np.asarray(water["oxygen_xyz_angstrom"]), heavy, hydrogen, ion)
            if distance is None:
                kept.append(water)
                continue
            reason = "clashes_with_prepared_solute"
            water["clash_angstrom"] = round(distance, 2)
            clashes.append(indices[key])
        dropped.append({**water, "reason": reason})
    if clashes:
        drop_residues(output, output, clashes)
    if dropped:
        result.setdefault("warnings", []).append(
            f"Excluded {len(dropped)} crystal water(s) ({', '.join(sorted({w['reason'] for w in dropped}))}): "
            + ", ".join(describe_water(w) for w in dropped[:6]))
    record["kept"] = kept
    record["dropped"].extend(dropped)
    record.update(kept_count=len(kept), dropped_count=len(record["dropped"]), dropped_in_step=len(dropped))
    child = directory / CRYSTAL_WATERS_FILE if node_id else output.with_suffix(".crystal_waters.json")
    from mdclaw._common import sha256_file

    # Bind every generation to its own final output, after any clash removal.
    record.update(output_file=output.name, output_pdb_sha256=sha256_file(output))
    child.write_text(json.dumps(record, indent=2))
    result.update(crystal_waters_file=str(child), crystal_waters=summarize(record))
    return {"crystal_waters": f"artifacts/{child.name}"}
