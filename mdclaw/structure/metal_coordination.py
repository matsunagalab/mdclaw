"""Did a metal site keep its coordination? A report after topo, min and eq.

Compares the first shell of every retained bare multivalent metal ion in a
stage's exported PDB with the structure prep delivered (``merged_pdb``). The
force field never fails on a collapsed site: on lanmodulin (8FNS, Nd3+) a
glutamate that does not coordinate in the crystal had replaced both waters
after the topology build, and every later restraint held it there. This is a
report and a warning, never a failure.

Separate from ``metal_site.py`` on purpose: that module's element list decides
which cysteines become thiolates, and Mg, Ca and the lanthanides must not enter
that decision. Here a metal is any bare ion the force field gives +2 or more.

Compare the donors of each coordinating residue as a multiset. Swapping the
labels of two equivalent carboxylate oxygens preserves the contact, but losing
one oxygen from a bidentate contact changes it. Solvation and topology preserve
the solute residue order, so residues are matched by position.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from mdclaw._common import setup_logger
from mdclaw.chemistry_constants import INSPECTED_PROTEIN_RESNAMES
from mdclaw.structure.crystal_waters import METAL_WATER_ANGSTROM, SHELL_LIMIT, is_water_block, multivalent_metal

logger = setup_logger(__name__)

SHELL_ANGSTROM = METAL_WATER_ANGSTROM
_DONOR_ELEMENTS = frozenset({"O", "N", "S", "SE"})


def _protein_nitrogen_donors(resname: str, atom_names: set[str]) -> set[str]:
    """Exclude amide, indole and cationic N. Keep neutral lysine and free His N."""
    if resname == "LYN":
        return {"NZ"}
    if resname not in {"HIS", "NHIS", "CHIS", "HID", "HIE", "HSD", "HSE"}:
        return set()
    # OpenMM can write the generic HIS label. Use the ring hydrogens too,
    # and retain the tautomer information if the writer omitted hydrogens.
    donors = set()
    if resname not in {"HID", "HSD"} and "HD1" not in atom_names:
        donors.add("ND1")
    if resname not in {"HIE", "HSE"} and "HE2" not in atom_names:
        donors.add("NE2")
    return donors


def _read(pdb_file: str | Path) -> dict:
    """Residues of an exported PDB, waters apart, and the unit cell."""
    import numpy as np

    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    lines = Path(pdb_file).read_text(errors="ignore").splitlines()
    residues: list[dict] = []
    waters: list[dict] = []
    for ordinal, block in enumerate(_pdb_residue_blocks(lines)):
        first = lines[block[0]].ljust(80)
        resname = first[17:21].strip()
        is_water = is_water_block(lines, block)
        atoms = []
        for index in block:
            line = lines[index].ljust(80)
            name = line[12:16].strip()
            element = (line[76:78].strip() or name.lstrip("0123456789")[:1]).upper()
            if element in ("H", "D", "EP") or (is_water and element != "O"):
                continue
            atoms.append((name, element, (float(line[30:38]), float(line[38:46]), float(line[46:54]))))
        residue = {
            "ordinal": ordinal, "resname": resname, "atoms": atoms,
            "label": f"{resname} {first[21].strip()}:{first[22:27].strip()}",
            "size": len(block)}
        if resname.upper() in INSPECTED_PROTEIN_RESNAMES:
            names = {lines[i][12:16].strip() for i in block}
            residue["donor_nitrogens"] = _protein_nitrogen_donors(resname.upper(), names)
            residue["equivalent_oxygens"] = _equivalent_oxygens(resname.upper(), names)
        (waters if is_water else residues).append(residue)
    cell = None
    for line in lines:
        if line.startswith("CRYST1"):
            import math

            a, b, c = (float(line[i:i + 9]) for i in (6, 15, 24))
            alpha, beta, gamma = (math.radians(float(line[i:i + 7])) for i in (33, 40, 47))
            if min(a, b, c) > 2.0:      # "1.000 1.000 1.000" means no cell
                cx = c * math.cos(beta)
                cy = c * (math.cos(alpha) - math.cos(beta) * math.cos(gamma)) / math.sin(gamma)
                cell = np.array([[a, 0, 0], [b * math.cos(gamma), b * math.sin(gamma), 0],
                                 [cx, cy, math.sqrt(max(c * c - cx * cx - cy * cy, 0.0))]])
            break
    return {"residues": residues, "waters": waters, "cell": cell}


def _distances(points: Any, xyz: Any, cell: Any) -> Any:
    import numpy as np

    delta = np.asarray(points, dtype=float).reshape(-1, 3) - np.asarray(xyz, dtype=float)
    if cell is not None:
        for axis in (2, 1, 0):
            delta = delta - np.outer(np.round(delta[:, axis] / cell[axis][axis]), cell[axis])
    return np.linalg.norm(delta, axis=1)


def _shells(structure: dict, n_solute: int) -> dict[int, dict]:
    """First shell of each multivalent metal among the first ``n_solute`` residues."""
    residues = structure["residues"][:n_solute]
    owners, names, points, elements = [], [], [], []
    for position, residue in enumerate(residues):
        for name, element, xyz in residue["atoms"]:
            if element not in _DONOR_ELEMENTS:
                continue
            if element == "N" and "donor_nitrogens" in residue and name not in residue["donor_nitrogens"]:
                continue
            owners.append(position)
            elements.append(element)
            names.append(name)
            points.append(xyz)
    water_owner = [w["ordinal"] for w in structure["waters"] for _atom in w["atoms"]]
    water_points = [atom[2] for w in structure["waters"] for atom in w["atoms"]]
    out: dict[int, dict] = {}
    for position, residue in enumerate(residues):
        if residue["size"] != 1 or not residue["atoms"] or not multivalent_metal(residue["resname"]):
            continue
        centre = residue["atoms"][0][2]
        protein_oxygens = 0
        in_shell: dict[int, list[str]] = {}
        distances = _distances(points, centre, structure["cell"])
        for owner, name, element, distance in zip(owners, names, elements, distances):
            if distance <= SHELL_LIMIT:
                in_shell.setdefault(owner, []).append(name)
                if element == "O" and residues[owner]["resname"].upper() in INSPECTED_PROTEIN_RESNAMES:
                    protein_oxygens += 1
        water_distance = _distances(water_points, centre, structure["cell"])
        out[position] = {
            "protein_oxygens": protein_oxygens, "in_shell": in_shell,
            "waters": [o for o, d in zip(water_owner, water_distance) if d <= SHELL_LIMIT],
        }
    return out


def has_multivalent_metal(pdb_file: str | Path) -> bool:
    return any(line.startswith(("ATOM  ", "HETATM")) and multivalent_metal(line[17:21])
               for line in Path(pdb_file).read_text(errors="ignore").splitlines())


def _equivalent_oxygens(resname: str, names: set[str]) -> dict[str, str]:
    """Only the two oxygens of a deprotonated carboxylate are interchangeable."""
    equivalent = {}
    if resname.endswith("ASP") and names.isdisjoint({"HD1", "HD2"}):
        equivalent.update(OD1="OD", OD2="OD")
    elif resname.endswith("GLU") and names.isdisjoint({"HE1", "HE2"}):
        equivalent.update(OE1="OE", OE2="OE")
    if names.intersection({"OXT", "OT2"}) and names.isdisjoint({"HXT", "HOXT", "HOT2"}):
        equivalent.update(O="OXT", OXT="OXT", OT1="OXT", OT2="OXT")
    return equivalent


def _same_donors(a: dict, b: dict, prev: list[str], now: list[str]) -> bool:
    # Compare in the same naming scheme on both sides. A writer may drop
    # hydrogens or normalize ASH/GLH, so either file can rule out symmetry.
    common = a.get("equivalent_oxygens", {}).items() & b.get("equivalent_oxygens", {}).items()
    equivalent = dict(common)
    return sorted(equivalent.get(n, n) for n in prev) == sorted(equivalent.get(n, n) for n in now)


def compare_metal_sites(reference_pdb: str | Path, current_pdb: str | Path,
                        *, waters_expected: bool = True) -> dict:
    """Compare each metal's first shell in ``current_pdb`` with the prepared structure.

    ``waters_expected=False`` when the reference's waters were left out on
    purpose; their absence is then not a loss.
    """
    reference, current = _read(reference_pdb), _read(current_pdb)
    n_solute = len(reference["residues"])
    report: dict[str, Any] = {"status": "compared", "shell_angstrom": SHELL_ANGSTROM, "sites": []}

    def heavy_names(residue: dict) -> list[str]:
        return sorted(atom[0] for atom in residue["atoms"])

    paired = list(zip(reference["residues"], current["residues"]))
    # Ion atoms are renamed to their template (ND -> Nd), glycans to GLYCAM.
    differing = sum(1 for a, b in paired if a["size"] > 1 and heavy_names(a) != heavy_names(b))
    if len(paired) < n_solute or differing > max(2, 0.05 * n_solute):
        report["status"] = "not_comparable"
        report["reason"] = "the solute's residue order differs from the prepared structure"
        return report

    before, after = _shells(reference, n_solute), _shells(current, n_solute)
    # A prepared water can bridge two sites, transfer to another site, or
    # enter the first shell for the first time. Bulk water follows the prep
    # prefix and must never stand in for a missing crystal water.
    crystal = {w["ordinal"] for w in reference["waters"]} if waters_expected else set()
    for position, old in before.items():
        new = after.get(position)
        label = reference["residues"][position]["label"]
        if new is None or (multivalent_metal(paired[position][0]["resname"])
                           != multivalent_metal(paired[position][1]["resname"])):
            report["status"] = "not_comparable"
            report["reason"] = f"{label} was not found where the prepared structure has it"
            return report

        def spelled(owners: Any) -> list[str]:
            return [reference["residues"][o]["label"] for o in sorted(owners)]

        lost = old["in_shell"].keys() - new["in_shell"].keys()
        gained = new["in_shell"].keys() - old["in_shell"].keys()
        changes = []
        for owner in sorted(old["in_shell"].keys() & new["in_shell"].keys()):
            prev, now = old["in_shell"][owner], new["in_shell"][owner]
            a, b = paired[owner]
            if not _same_donors(a, b, prev, now):
                changes.append({"residue": a["label"], "prepared": sorted(prev), "current": sorted(now)})
        original = crystal.intersection(old["waters"])
        present = crystal.intersection(new["waters"])
        missing = sorted(original - present)
        added = sorted(present - original)
        site = {
            "metal": label,
            "solute_donor_atoms": {"prepared": sum(map(len, old["in_shell"].values())),
                                   "current": sum(map(len, new["in_shell"].values()))},
            "waters": {"prepared": len(old["waters"]), "current": len(new["waters"])},
            "protein_oxygens": {"prepared": old["protein_oxygens"], "current": new["protein_oxygens"]},
            "crystal_waters_in_shell": len(present),
            "crystal_water_residue_indices_lost": missing,
            "crystal_water_residue_indices_gained": added,
            "donors": [f"{reference['residues'][o]['label']} {'/'.join(names)}"
                       for o, names in sorted(new["in_shell"].items())],
            "donor_residues_gained": spelled(gained),
            "donor_residues_lost": spelled(lost),
            "donor_atom_changes": changes,
            "waters_lost": len(missing),
            "waters_gained": len(added),
        }
        site["changed"] = bool(gained or lost or changes or missing or added)
        report["sites"].append(site)
    return report


def record_metal_coordination(result: dict, current_pdb: Optional[str], *,
                              job_dir: Optional[str], node_id: Optional[str]) -> None:
    """Put ``metal_coordination`` on a finished stage's result and warn about a changed site.

    Node mode only: the reference is the prep ancestor's ``merged_pdb``.
    Advisory, so nothing here may fail the stage.
    """
    if not (job_dir and node_id and current_pdb):
        return
    try:
        from mdclaw._node import _find_ancestor_node_id, _read_metadata_field, find_ancestor_artifact

        reference = find_ancestor_artifact(job_dir, node_id, "prep", "merged_pdb")
        if not reference or not has_multivalent_metal(reference):
            return
        # A solv, or a topo that dropped the waters itself, says so in its metadata.
        dropped = bool((result.get("crystal_waters") or {}).get("dropped"))
        for node_type in ("solv", "topo"):
            ancestor = _find_ancestor_node_id(job_dir, node_id, node_type)
            recorded = _read_metadata_field(job_dir, ancestor, "crystal_waters") if ancestor else None
            dropped = dropped or bool(isinstance(recorded, dict) and recorded.get("dropped"))
        report = compare_metal_sites(reference, current_pdb, waters_expected=not dropped)
    except Exception as exc:  # noqa: BLE001 - advisory only
        logger.warning("Metal coordination was not checked: %s: %s", type(exc).__name__, exc)
        report = {"status": "not_comparable", "reason": str(exc), "sites": []}
    result["metal_coordination"] = report
    if report["status"] != "compared":
        result.setdefault("warnings", []).append("Metal coordination was not checked: " + report["reason"])
        return
    code = "metal_site_coordination_changed"
    for site in report["sites"]:
        if not site["changed"]:
            continue
        changes = []
        if site["donor_residues_gained"]:
            changes.append("gained " + ", ".join(site["donor_residues_gained"]))
        if site["donor_residues_lost"]:
            changes.append("lost " + ", ".join(site["donor_residues_lost"]))
        for donor in site["donor_atom_changes"]:
            changes.append(f"{donor['residue']} donors changed from "
                           f"{'/'.join(donor['prepared'])} to {'/'.join(donor['current'])}")
        if site["waters_lost"]:
            changes.append(f"lost {site['waters_lost']} of {site['waters']['prepared']} crystal water(s)")
        if site["waters_gained"]:
            changes.append(f"gained {site['waters_gained']} crystal water(s)")
        result.setdefault("warnings", []).append(
            f"{code}: {site['metal']} {'; '.join(changes)} compared with the prepared structure "
            f"(shell {SHELL_ANGSTROM} A). Check the site before reading anything from it.")
        result.setdefault("warning_records", []).append({"code": code, **site})
