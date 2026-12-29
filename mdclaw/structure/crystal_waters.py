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

import heapq
import json
import shlex
from pathlib import Path
from typing import Any, Iterable, Optional

from mdclaw.chemistry_constants import (
    BARE_ION_CHARGES,
    WATER_NAMES,
)

KEEP_WATERS_MODES = ("none", "metal-site", "all")
DEFAULT_KEEP_WATERS = "metal-site"
CRYSTAL_WATERS_FILE = "crystal_waters.json"
KEPT_WATER_RESNAME = "WAT"

# First-shell cutoff for a metal-oxygen contact. Ln3+ / Ca2+ waters sit at
# 2.3-2.6 A and the second shell starts beyond 3.7 A.
METAL_WATER_ANGSTROM = 3.2
# Include exactly 3.200 Å after subtraction of rounded PDB coordinates.
SHELL_LIMIT = METAL_WATER_ANGSTROM + 1e-9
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
    from mdclaw.amber.content_detection import _standard_bare_ion_resname

    canonical = _standard_bare_ion_resname(resname)
    if canonical is None or BARE_ION_CHARGES.get(canonical, 0) < 2:
        return None
    return canonical


def _is_water_line(line: str) -> bool:
    return line[17:21].strip().upper() in WATER_NAMES


def _water_key(line: str) -> tuple[str, str, str]:
    padded = line.ljust(27)
    return padded[21], padded[22:26].strip(), padded[26].strip()


# ---------------------------------------------------------------------------
# Which mode applies
# ---------------------------------------------------------------------------


def planned_route_without_waters(job_dir: Optional[str]) -> Optional[str]:
    """The recorded plan of this job, when its route cannot carry crystal waters.

    ``membrane`` / ``implicit`` / ``vacuum`` come from the job's recorded
    ``solvent_regime``; ``fep`` from a study plan whose steps for this job
    sample lambda windows. ``None`` when nothing is recorded.
    """
    if not job_dir:
        return None
    try:
        params = json.loads((Path(job_dir) / "progress.json").read_text()).get("params") or {}
    except (OSError, ValueError):
        return None
    regime = str(params.get("solvent_regime") or "")
    if regime in ("membrane", "implicit", "vacuum"):
        return regime
    if not params.get("study_dir"):
        return None
    from mdclaw.study.plans import get_study_plan

    plan_id = params.get("study_plan_id")
    stored = get_study_plan(str(params["study_dir"]), plan_id=None if plan_id == "active" else plan_id)
    plan = ((stored.get("plan") or {}).get("plan") or {}) if stored.get("success") else {}
    # Custom plans may give a step count. Only a list of job steps can
    # identify a free-energy route.
    steps = plan.get("workflow_steps")
    if not isinstance(steps, list):
        return None
    for step in steps:
        if (isinstance(step, dict) and step.get("node_type") == "fep"
                and step.get("job_id") in (None, params.get("study_job_id"))):
            return "fep"
    return None


_ROUTE_NAMES = {
    "implicit": "implicit solvent", "vacuum": "a vacuum system",
    "membrane": "membrane embedding", "fep": "a free-energy (FEP / ABFE) topology",
}


def resolve_keep_waters(requested: Optional[str], *, solvent_type: Optional[str],
                        job_dir: Optional[str]) -> dict:
    """``{"mode", "source", "note"}`` or a refusal (``{"refusal": {...}}``).

    ``requested`` is ``None`` when the caller did not ask: the default then
    steps aside for a route that cannot carry the waters, with a note. A
    request for waters on such a route is refused instead.
    """
    mode = None if requested is None else str(requested).strip().lower().replace("_", "-")
    if mode is not None and mode not in KEEP_WATERS_MODES:
        from mdclaw._common import create_choice_error

        error = create_choice_error("keep_waters", requested, KEEP_WATERS_MODES)
        error["next_action"] = "Retry the pending node with --keep-waters none, metal-site or all."
        return {"refusal": error}
    route = solvent_type if solvent_type in ("implicit", "vacuum") else planned_route_without_waters(job_dir)
    if route is None:
        return {"mode": mode or DEFAULT_KEEP_WATERS, "source": "argument" if mode else "default",
                "note": None}
    if mode in (None, "none"):
        return {"mode": "none", "source": "argument" if mode else f"default for {route}",
                "route": route,
                "note": None if mode else (
                    f"Crystal waters are not kept: {_ROUTE_NAMES[route]} does not support them.")}
    message = (f"--keep-waters {mode} was requested, but this preparation is for "
               f"{_ROUTE_NAMES[route]}, which cannot carry crystal waters yet.")
    return {"refusal": {
        "code": "crystal_waters_route_unsupported", "message": message, "errors": [message],
        "context": {"field": "keep_waters", "requested": mode, "route": route},
        "next_action": ("Run the same (still pending) node again with --keep-waters none, and report "
                        "the missing structural waters as a limitation of the model."),
    }}


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _read_deposit(structure_file: str | Path) -> tuple[list[dict], list[tuple[float, float, float]]]:
    """``(waters, non-water heavy-atom positions)`` of the model prep reads (the first).

    Keep all oxygen positions of a water together until the distance and
    clash checks. The solute follows the same alternate locations as split.
    """
    import gemmi

    def pdb_xyz(atom):
        # The prepared solute and the final WAT oxygens are written as
        # 8.3 PDB fields. Use that same coordinate frame for every distance.
        return tuple(round(v, 3) for v in (atom.pos.x, atom.pos.y, atom.pos.z))

    path = Path(structure_file)
    if path.suffix.lower() in (".cif", ".mmcif"):
        structure = gemmi.make_structure_from_block(gemmi.cif.read(str(path))[0])
    else:
        structure = gemmi.read_pdb(str(path))
    waters: list[dict] = []
    deposited: list[tuple[float, float, float]] = []
    for chain in structure[0]:
        for residue in chain:
            name = residue.name.strip().upper()
            if name in WATER_NAMES:
                oxygens = [atom for atom in residue if atom.element.name == "O"]
                if not oxygens:
                    continue
                waters.append({
                    "author_chain": chain.name,
                    "resnum": residue.seqid.num,
                    "icode": str(residue.seqid.icode or "").strip(),
                    "resname": name,
                    "positions": [{
                        "altloc": atom.altloc.strip("\0 "),
                        "occupancy": round(float(atom.occ), 6),
                        "b_iso": round(float(atom.b_iso), 4),
                        "xyz": pdb_xyz(atom),
                    } for atom in oxygens],
                })
            else:
                # Match split_molecules. An unused B conformer on a retained
                # chain is not an omitted component (8FNS waters 301 and 305).
                deposited.extend(pdb_xyz(a) for a in residue
                                 if not a.element.is_hydrogen and a.altloc in ("\0", " ", "", "A"))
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
            if _is_water_line(first):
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
        if distance < cutoff:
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
        occupied = [p for p in positions if p["occupancy"] > 0]
        if not occupied:
            result["dropped"].append({**water, **positions[0], "reason": "zero_occupancy"})
            continue
        # Rank only positions eligible for this mode. A low B factor breaks
        # occupancy ties, then the altloc label makes exact ties deterministic.
        candidates = []
        for pos in sorted(occupied, key=lambda p: (-p["occupancy"], p["b_iso"], p["altloc"])):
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
    # Each residue offers its best remaining position. If it loses a clash,
    # its next position competes with all other residues on its own merits.
    def priority(i, j):
        pos = chosen[i][j]
        return ("metal" not in pos, -pos["occupancy"], pos["b_iso"], i, j)

    queue = [priority(i, 0) for i in range(len(chosen))]
    heapq.heapify(queue)
    accepted: dict[int, dict] = {}
    kept_xyz: list = []
    while queue:
        *_, i, j = heapq.heappop(queue)
        water = chosen[i][j]
        xyz = np.array(water["xyz"])
        if ("metal" not in water
                and _nearest(deposited_xyz, xyz) < _nearest(retained, xyz) - OWNER_SLACK_ANGSTROM):
            water["reason"] = "belongs_to_unselected_component"
        elif kept_xyz and _nearest(np.array(kept_xyz), xyz) < DUPLICATE_WATER_ANGSTROM:
            water["reason"] = "alternative_position_of_a_kept_water"
        elif (clash := _clash(xyz, heavy, hydrogen, ion)) is not None:
            water["reason"] = "clashes_with_prepared_solute"
            water["clash_angstrom"] = round(clash, 2)
        else:
            kept_xyz.append(water["xyz"])
            accepted[i] = water
            continue
        if j + 1 < len(chosen[i]):
            heapq.heappush(queue, priority(i, j + 1))
        else:
            # One exclusion per deposited water, with the best candidate's reason.
            result["dropped"].append(chosen[i][0])

    # Keep the deposit order among equal-occupancy sites for residue numbering
    # and hydrogen placement, independently of the B-factor clash tie-break.
    result["kept"] = [accepted[i] for i in sorted(accepted)]
    result["kept"].sort(key=lambda w: ("metal" not in w, -w["occupancy"]))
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


def describe_water(entry: dict) -> str:
    text = f"{entry['resname']} {entry['author_chain']}:{entry['resnum']}{entry['icode']}"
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
    # Direct prep writes its record alongside merged.pdb. Node artifacts and
    # older direct outputs can also have the record above merge[_N].
    parent = pdb.parent
    # A caller can pass a completed DAG child's PDB directly to a library
    # function. Bind the shared artifact name to this node's merged PDB only.
    if parent.name == "artifacts" and (parent.parent / "node.json").is_file():
        node = json.loads((parent.parent / "node.json").read_text())
        artifacts = node.get("artifacts") or {}
        if artifacts.get("merged_pdb") == f"artifacts/{pdb.name}" and artifacts.get("crystal_waters"):
            return parent.parent / artifacts["crystal_waters"]
    if pdb.name == "merged.pdb":
        candidates = [parent / CRYSTAL_WATERS_FILE]
        if parent.name.split("_")[0] == "merge":
            candidates.append(parent.parent / CRYSTAL_WATERS_FILE)
        return next((path for path in candidates if path.is_file()), None)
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
                or not isinstance(water.get("resnum"), int) or not isinstance(water.get("merged_resnum"), int)):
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
            if prep and (not merged or Path(pdb_file).resolve() != Path(merged).resolve()):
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
        water = [b for b in _pdb_residue_blocks(lines) if _is_water_line(lines[b[0]])]
        if not path:
            return {"refusal": _record_error("water without a prep record")} if water else {}
        _validate_water_record(record)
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
            if _is_water_line(lines[block[0]]) and (keys is None or _water_key(lines[block[0]]) in keys)]


def drop_residues(source: str | Path, output: str | Path, indices: Iterable[int]) -> None:
    """Copy a PDB without the water residues at these positions."""
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    lines = Path(source).read_text(errors="ignore").splitlines()
    blocks = _pdb_residue_blocks(lines)
    gone: set[int] = set()
    for i in indices:
        if not _is_water_line(lines[blocks[i][0]]):
            raise ValueError(f"residue {i} of {source} is not water")
        gone.update(blocks[i])
    Path(output).write_text("\n".join(line for i, line in enumerate(lines) if i not in gone) + "\n")


def kept_waters_unsupported(tool: str, count: int, *, job_dir: Optional[str],
                            node_id: Optional[str]) -> dict:
    """Refusal of a tool that cannot carry kept waters; one flag on the same node fixes it."""
    message = (f"The prepared structure carries {count} kept crystal water(s), which {tool} does not "
               "support yet.")
    context = ""
    if job_dir and node_id:
        context = f"--job-dir {shlex.quote(str(job_dir))} --node-id {shlex.quote(str(node_id))} "
    return {
        "code": "crystal_waters_tool_unsupported",
        "message": message,
        "next_action": (f"Run the same (still pending) node again with --drop-crystal-waters added to your "
                        f"other options: mdclaw {context}{tool} --drop-crystal-waters ... It leaves them out, "
                        "as prepare_complex --keep-waters none does."),
        "hints": ["Report the missing structural waters as a limitation of the model."],
        "context": {"tool": tool, "crystal_waters": count},
    }


def _solvated_count(pdb: Path, block: dict, statistics: Optional[dict] = None) -> int:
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
        actual = set(water_residue_indices(pdb))
        if count > len(actual) or statistics.get("bulk_waters", len(actual) - count) != len(actual) - count:
            raise ValueError("solv water counts differ from the PDB")
        if "residue_indices" in block:
            indices = block["residue_indices"]
            if (not isinstance(indices, list) or len(indices) != count
                    or any(type(i) is not int or i not in actual for i in indices)
                    or len(set(indices)) != count):
                raise ValueError("invalid crystal water residue positions on solv")
    return count


def _direct_solvated_count(pdb: Path) -> Optional[int]:
    """Identify a solvation bundle even after it moves. None means an unrelated PDB."""
    from mdclaw._common import sha256_file

    metadata = pdb.parent / "solvation_metadata.json"
    if not metadata.is_file():
        return None
    info = json.loads(metadata.read_text())
    if not isinstance(info, dict) or not isinstance(info.get("output_file"), str) or not info["output_file"]:
        raise ValueError("missing output_file in solvation_metadata.json")
    same_name = Path(info["output_file"]).name == pdb.name
    if "output_pdb_sha256" in info:
        if info["output_pdb_sha256"] != sha256_file(pdb):
            if same_name:
                raise ValueError("solvated PDB differs from solvation_metadata.json")
            return None
    elif not same_name:
        # Older bundles recorded an absolute path. Only the output basename
        # is portable, so also cross-check the counts and residue positions.
        return None
    if "crystal_waters" not in info and "output_pdb_sha256" in info:
        raise ValueError("missing crystal water record on solv")
    return _solvated_count(pdb, info.get("crystal_waters", {"count": 0}), info.get("statistics"))


def topology_water_record(pdb_file, job_dir, node_id) -> dict:
    """Resolve the actual input stage before interpreting waters in a topology PDB.

    A solvated box has a retained count and bulk solvent. Only an unsolvated
    prep may have its default waters removed to build a nonperiodic system.
    """
    try:
        pdb = Path(pdb_file).resolve()
        if job_dir and node_id:
            from mdclaw._node import _find_ancestor_node_id, _read_artifact_from_node, _read_metadata_field

            solv = _find_ancestor_node_id(job_dir, node_id, "solv")
            if solv:
                block = _read_metadata_field(job_dir, solv, "crystal_waters")
                if block is not None:
                    return {"solvated": True, "count": _solvated_count(pdb, block)}
                # Legacy solv nodes omitted zero counts. Compare the nearest
                # prep record with its own PDB, never with the bulk solvent.
                prep = _find_ancestor_node_id(job_dir, node_id, "prep")
                merged = _read_artifact_from_node(job_dir, prep, "merged_pdb") if prep else None
                if not merged:
                    if prep and _read_artifact_from_node(job_dir, prep, "crystal_waters"):
                        raise ValueError("missing prepared PDB for crystal water record")
                    return {"solvated": True, "count": 0}
                record = prepared_water_record(merged, job_dir, node_id, require_record=True)
                if "refusal" in record:
                    return record
                return {"solvated": True, "count": len(record.get("kept", []))}
        else:
            count = _direct_solvated_count(pdb)
            if count is not None:
                return {"solvated": True, "count": count}
        return prepared_water_record(pdb, job_dir, node_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"refusal": _record_error(exc)}


def topology_water_count(pdb_file: Path, job_dir, node_id) -> int:
    """Count recorded waters only. Bulk waters may repeat the same PDB ids."""
    record = topology_water_record(pdb_file, job_dir, node_id)
    if "refusal" in record:
        raise ValueError(record["refusal"]["message"])
    return record["count"] if record.get("solvated") else len(record.get("kept", []))


def dry_topology_refusal(record: dict) -> Optional[dict]:
    """A late change to GB or vacuum may drop default waters only before solvation."""
    if "refusal" in record:
        return record["refusal"]
    if record.get("solvated"):
        message = "A solvated box cannot be used as input for an implicit or vacuum topology."
        code = "crystal_waters_route_unsupported" if record["count"] else "implicit_solvent_explicit_box_conflict"
        return {"success": False, "code": code, "message": message, "errors": [message],
                "error_type": "ValidationError",
                "next_action": "Build a periodic explicit topology from this box, or branch directly from "
                               "prepare_complex --keep-waters none and skip solv for implicit solvent or vacuum."}
    if record.get("mode_source") != "argument" or not record.get("kept"):
        return None
    message = "Explicitly retained crystal waters require an explicit solvent box."
    return {"success": False, "code": "crystal_waters_route_unsupported",
            "message": message, "errors": [message],
            "next_action": "Leave this node pending. Branch a new prep with --keep-waters none "
                           "and build a new topology from it, or solvate the original prep first."}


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
    indices = {_water_key(lines[b[0]]): i for i, b in enumerate(blocks) if _is_water_line(lines[b[0]])}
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
    child.write_text(json.dumps(record, indent=2))
    result.update(crystal_waters_file=str(child), crystal_waters=summarize(record))
    return {"crystal_waters": f"artifacts/{child.name}"}
