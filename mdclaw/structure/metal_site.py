"""Metal sites, and the protonation they force on the side chains around them.

Protonation here came from pdb2pqr/propka alone, which does not know a metal is
present.  Measured on RCSB 6W9C / 6WRH / 4OW0 (2026-08-22), that leaves a
four-cysteine structural zinc with a single thiolate: propka happens to depress
one cysteine's pKa far enough and the other three stay neutral.  A neutral thiol
has no reason to stay on a +2 ion, and it does not -- across 1 ns of production
the three unbound sulfurs sit 5 to 12 A from the zinc while the one thiolate
holds at 2.03 +/- 0.06 A.

The reference simulations make the same mistake in a milder form: MDDB's own
``topology.prmtop`` for all three projects deprotonates two of the four and
holds the other two at 2.05 A while the rest leave.

What this module does is deliberately narrow.  A cysteine ligating a metal is a
thiolate -- that is not a judgement call for Zn, Fe, Cu, Cd or Hg -- so those
are assigned.  A histidine is assigned only when the deposit leaves no doubt
which ring nitrogen binds: that nitrogen cannot also carry a proton, so NE2
bound means HID and ND1 bound means HIE.  When it is in doubt (both nitrogens
similarly far, a ring carbon nearest, a histidine bridging two metals) it is
reported with the reason and left alone.  Anything else is reported and never
assigned.

Assigning the thiolates is necessary and not sufficient.  A nonbonded 12-6 ion
holds as many ligands as its charge attracts and cannot impose tetrahedral
geometry; keeping a site intact needs a bonded model (MCPB.py, or published
ZAFF parameters).  This module does not attempt one.

The same blindness moves side chains: pdb2pqr flips rings and amides to improve
hydrogen bonds, and on 2CBA it turned the zinc-bound His94 so that a carbon
faced the metal.  ``restore_metal_side_chains`` puts bound side chains back and
``displaced_metal_ligands`` checks the result against the deposit.
"""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

sys.path.append(os.path.dirname(os.path.dirname(__file__)))
from mdclaw._common import setup_logger  # noqa: E402
from mdclaw.chemistry_constants import HYDROXIDE_RESNAME, WATER_NAMES  # noqa: E402

logger = setup_logger(__name__)

# Metals whose coordination sphere decides the protonation around it.
METAL_ELEMENTS = frozenset({
    "ZN", "FE", "CU", "NI", "CO", "MN", "CD", "HG", "PT", "AU", "AG", "MO", "W",
})

# Longest metal-ligand separation that still counts as coordination.  Zn-S is
# 2.3 A, but deposited sites are not that tidy: in 6W9C the same Cys4 zinc
# measures 2.19/2.53/3.21 A in chain A and 2.48/2.85/2.57 A in chain C, so a
# 3.0 A limit splits one site into coordinated and not.
METAL_LIGAND_ANGSTROM = 3.5

# A site has to be established before the loose limit is allowed to extend it.
# 3.5 A on its own would call any metal with one cysteine 3.4 A away a site and
# deprotonate that cysteine; requiring one contact at coordination distance and
# two ligands in total keeps the loose limit for what it is for -- the distorted
# outer ligand of a real site, 3.21 A in 6W9C chain A.
METAL_CORE_ANGSTROM = 2.9
MINIMUM_SITE_LIGANDS = 2

# Side-chain donors, by residue.  Backbone nitrogen is excluded on purpose: it
# is never a metal ligand in a protein, and counting it turns one zinc into a
# dozen "ligands" made of the amide nitrogens of the surrounding loop.
SIDECHAIN_DONORS = {
    "CYS": ("SG",), "CYM": ("SG",), "CYX": ("SG",),
    "HIS": ("ND1", "NE2"), "HID": ("ND1", "NE2"), "HIE": ("ND1", "NE2"),
    "HIP": ("ND1", "NE2"),
    "ASP": ("OD1", "OD2"), "GLU": ("OE1", "OE2"),
    "MET": ("SD",), "SER": ("OG",), "THR": ("OG1",), "TYR": ("OH",),
    "ASN": ("OD1",), "GLN": ("OE1",), "LYS": ("NZ",),
}

# A metal-bound cysteine is a thiolate.
THIOLATE_STATE = "CYM"

HISTIDINE_NAMES = frozenset({"HIS", "HID", "HIE", "HIP", "HSD", "HSE", "HSP"})
# The bound nitrogen has no proton, so the other one carries it.
HISTIDINE_STATE_BY_DONOR = {"NE2": "HID", "ND1": "HIE"}
# States that would put a proton on the bound nitrogen.
HISTIDINE_CONFLICTS = {"NE2": frozenset({"HIE", "HIP"}), "ND1": frozenset({"HID", "HIP"})}

# How much nearer the binding nitrogen must be than the other.  In a ring that
# points a nitrogen at the metal the far one is about 2 A further away.
HISTIDINE_MARGIN_ANGSTROM = 1.0

# A metal-ligand distance may change by this much during preparation.  Bound
# side chains are put back on their deposited coordinates, so more than rounding
# means the ligand really moved.
METAL_LIGAND_SHIFT_ANGSTROM = 0.1

METAL_WATER_STATES = ("water", "hydroxide")

_BACKBONE_ATOMS = frozenset({
    "N", "CA", "C", "O", "OXT", "H", "HN", "H1", "H2", "H3", "HA", "HA2", "HA3"})


def _binding_nitrogen(metal_pos, ring: dict) -> tuple:
    """``(atom, None)`` for the nitrogen that binds, else ``(None, why not)``.

    A ring with no atom at coordination distance does not bind: ``(None, None)``.
    """
    distances = {name: metal_pos.dist(pos) for name, pos in ring.items()}
    if not distances or min(distances.values()) > METAL_CORE_ANGSTROM:
        return None, None
    nitrogens = sorted((distances[name], name) for name in ("ND1", "NE2") if name in distances)
    if len(nitrogens) < 2:
        return None, "the ring is incomplete in the input"
    (near, name), (far, _) = nitrogens
    carbons = [distances[atom] for atom in ("CG", "CD2", "CE1") if atom in distances]
    if carbons and min(carbons) < near:
        return None, "a ring carbon is nearer the metal than either nitrogen; the ring may be deposited flipped"
    if far - near < HISTIDINE_MARGIN_ANGSTROM:
        return None, f"both ring nitrogens are similarly near ({near:.2f} and {far:.2f} A)"
    return name, None


def detect_metal_sites(structure_path: Path,
                       cutoff: float = METAL_LIGAND_ANGSTROM,
                       select_chains=None) -> list[dict]:
    """Every metal ion and the side chains that ligate it.

    Read-only.  Each site carries its ligands, the protonation states this
    module is willing to assign, and the ligands it is deliberately leaving
    alone so a caller can surface them for confirmation.

    ``select_chains`` drops sites and ligands outside the selection, because a
    deposit's other copies are not in the system being built: 6W9C carries three
    of them plus a second zinc shared between all three at Cys270, and without
    the filter every copy's cysteines would be assigned.
    """
    selected = set(select_chains) if select_chains is not None else None
    try:
        import gemmi
    except ImportError:
        logger.warning(
            "gemmi is unavailable, so metal sites cannot be detected; metal-bound "
            "cysteines will keep whatever state pdb2pqr assigns them")
        return []

    sites: list[dict] = []
    try:
        suffix = Path(structure_path).suffix.lower()
        if suffix == ".cif":
            doc = gemmi.cif.read(str(structure_path))
            structure = gemmi.make_structure_from_block(doc[0])
        else:
            structure = gemmi.read_pdb(str(structure_path))
        model = structure[0]

        donors = []
        rings = {}
        for chain in model:
            for residue in chain:
                if selected is not None and chain.name not in selected:
                    continue
                icode = str(residue.seqid.icode or "").strip()
                for name in SIDECHAIN_DONORS.get(residue.name.strip().upper(), ()):
                    atom = residue.find_atom(name, "*")
                    if atom is not None:
                        donors.append((chain.name, residue.seqid.num,
                                       residue.name.strip().upper(), name, atom.pos, icode))
                if residue.name.strip().upper() in HISTIDINE_NAMES:
                    ring = {name: residue.find_atom(name, "*")
                            for name in ("CG", "ND1", "CD2", "CE1", "NE2")}
                    rings[(chain.name, residue.seqid.num, icode)] = {
                        name: atom.pos for name, atom in ring.items() if atom is not None}

        for chain in model:
            for residue in chain:
                if selected is not None and chain.name not in selected:
                    continue
                for atom in residue:
                    element = (atom.element.name or "").strip().upper()
                    if element not in METAL_ELEMENTS:
                        continue
                    ligands = []
                    for donor_chain, resnum, resname, name, pos, icode in donors:
                        distance = atom.pos.dist(pos)
                        if distance <= cutoff:
                            ligand = {
                                "chain": donor_chain, "resnum": resnum, "icode": icode,
                                "resname": resname, "atom": name,
                                "distance_angstrom": round(distance, 2),
                            }
                            ring = rings.get((donor_chain, resnum, icode))
                            if ring is not None:
                                bound, why = _binding_nitrogen(atom.pos, ring)
                                ligand["binding_nitrogen"] = bound
                                if why:
                                    ligand["undecided"] = why
                            ligands.append(ligand)
                    if not ligands:
                        continue
                    ligands.sort(key=lambda item: item["distance_angstrom"])
                    sites.append(_classify(
                        element, chain.name, residue.seqid.num, ligands,
                        resname=residue.name.strip().upper(),
                        icode=str(residue.seqid.icode or "").strip(),
                    ))
                    sites[-1]["position"] = [round(atom.pos.x, 3), round(atom.pos.y, 3),
                                             round(atom.pos.z, 3)]
        _withdraw_bridging_histidines(sites)
    except Exception as exc:                                        # noqa: BLE001
        logger.warning(
            f"Metal site detection failed on {structure_path}: {type(exc).__name__}: "
            f"{exc}; metal-bound cysteines will keep whatever state pdb2pqr assigns")
        return []
    return sites


def _classify(element: str, chain: str, resnum: int, ligands: list[dict],
              resname: str = "", icode: str = "") -> dict:
    """Split a site's ligands into the ones we assign and the ones we report."""
    established = (len(ligands) >= MINIMUM_SITE_LIGANDS
                   and ligands[0]["distance_angstrom"] <= METAL_CORE_ANGSTROM)
    assigned, deferred, seen = [], [], set()
    for ligand in ligands:
        key = (ligand["chain"], ligand["resnum"], ligand.get("icode", ""))
        if key in seen:                      # His offers two nitrogens; one site
            continue
        seen.add(key)
        reason = f"ligates {element}{resnum} at {ligand['distance_angstrom']} A"
        # CYX is already spoken for: it holds a disulfide, and turning it into a
        # thiolate would silently break that bond.
        if established and ligand["resname"] in ("CYS", "CYM"):
            assigned.append({
                "chain": ligand["chain"], "resnum": str(ligand["resnum"]),
                "icode": ligand.get("icode", ""),
                "state": THIOLATE_STATE,
                "reason": reason,
            })
        elif established and ligand.get("binding_nitrogen"):
            assigned.append({
                "chain": ligand["chain"], "resnum": str(ligand["resnum"]),
                "icode": ligand.get("icode", ""),
                "state": HISTIDINE_STATE_BY_DONOR[ligand["binding_nitrogen"]],
                "binding_nitrogen": ligand["binding_nitrogen"],
                "reason": f"{ligand['binding_nitrogen']} {reason}",
            })
        else:
            deferred.append(ligand)

    cysteines = sum(1 for state in assigned if state["state"] == THIOLATE_STATE)
    others = len(seen) - cysteines
    if others == 0 and cysteines >= 2:
        motif = f"{element}-Cys{cysteines}"
    elif cysteines >= 1:
        motif = f"{element}-Cys{cysteines}+{others} other"
    else:
        motif = f"{element}-{others} non-cysteine ligand(s)"

    return {
        "established": established,
        "element": element,
        # The residue name, not the element: a site written as FE2 or ZN2 has an
        # element of FE or ZN, and the split writes the residue name.
        "resname": resname or element,
        "icode": icode,
        "chain": chain,
        "resnum": resnum,
        "label": f"{element} {chain}{resnum}",
        "motif": motif,
        "ligands": ligands,
        "protonation_states": assigned,
        "deferred_ligands": deferred,
    }


def _withdraw_bridging_histidines(sites: list[dict]) -> None:
    """A histidine with a metal on each nitrogen has no neutral tautomer to assign."""
    bound: dict = {}
    for site in sites:
        for ligand in site["ligands"]:
            if ligand.get("binding_nitrogen"):
                key = (ligand["chain"], str(ligand["resnum"]), ligand.get("icode", ""))
                bound.setdefault(key, set()).add(ligand["binding_nitrogen"])
    bridging = {key for key, atoms in bound.items() if len(atoms) > 1}
    if not bridging:
        return
    for site in sites:
        kept = []
        for state in site["protonation_states"]:
            key = (state["chain"], state["resnum"], state.get("icode", ""))
            if state["state"] == THIOLATE_STATE or key not in bridging:
                kept.append(state)
                continue
            for ligand in site["ligands"]:
                if (ligand["chain"], str(ligand["resnum"]), ligand.get("icode", "")) == key:
                    ligand["binding_nitrogen"] = None
                    ligand["undecided"] = "it bridges two metals, one on each ring nitrogen"
                    site["deferred_ligands"].append(ligand)
                    break
        site["protonation_states"] = kept


def protonation_states_for_metal_sites(sites: list[dict]) -> list[dict]:
    """Flatten the assignments, one per residue, deduplicated across sites."""
    out, seen = [], set()
    for site in sites:
        for state in site["protonation_states"]:
            key = (state["chain"], state["resnum"], state.get("icode", ""))
            if key in seen:
                continue
            seen.add(key)
            out.append(state)
    return out


def describe_sites(sites: list[dict]) -> list[str]:
    """One human-readable line per site, for logs and confirmation reports."""
    lines = []
    for site in sites:
        ligands = ", ".join(
            f"{item['chain']}:{item['resname']}{item['resnum']}:{item['atom']} "
            f"{item['distance_angstrom']} A" for item in site["ligands"])
        line = f"{site['label']} ({site['motif']}): {ligands}"
        if site["deferred_ligands"]:
            names = ", ".join(
                f"{item['chain']}:{item['resname']}{item['resnum']}"
                + (f" ({item['undecided']})" if item.get("undecided") else "")
                for item in site["deferred_ligands"])
            line += f" -- protonation left to pdb2pqr for {names}"
        lines.append(line)
    return lines


def undecided_histidines(sites: list[dict]) -> list[str]:
    """Histidines on an established site whose tautomer the deposit does not settle."""
    return [
        f"{item['chain']}:{item['resname']}{item['resnum']}{item.get('icode', '')} on "
        f"{site['label']}: {item['undecided']}"
        for site in sites if site["established"]
        for item in site["deferred_ligands"]
        if item.get("undecided")
    ]


def protonation_conflicts(sites: list[dict], requested: list[dict]) -> list[dict]:
    """Requested histidine states that put a proton on the metal-bound nitrogen."""
    bound = {
        (str(state["chain"]).strip(), str(state["resnum"]), str(state.get("icode") or "")):
            (state, site)
        for site in sites for state in site["protonation_states"]
        if state.get("binding_nitrogen")
    }
    conflicts = []
    for record in requested or []:
        key = (str(record["chain"]).strip(), str(record["resnum"]),
               str(record.get("icode") or ""))
        if key not in bound:
            continue
        state, site = bound[key]
        if record["state"] in HISTIDINE_CONFLICTS[state["binding_nitrogen"]]:
            conflicts.append({
                "residue": ":".join(part for part in key if part),
                "requested": record["state"], "required": state["state"],
                "binding_nitrogen": state["binding_nitrogen"], "metal": site["label"],
            })
    return conflicts


def metal_ligand_residues(sites: list[dict]) -> list[dict]:
    """The residues of every established site, one record each."""
    out: dict = {}
    for site in sites:
        if site["established"]:
            for item in site["ligands"]:
                key = (item["chain"], str(item["resnum"]), item.get("icode", ""))
                out.setdefault(key, {"chain": key[0], "resnum": key[1], "icode": key[2]})
    return list(out.values())


def _pdb_key(line: str) -> tuple:
    return line[21].strip(), line[22:26].strip(), line[26].strip()


def _pdb_xyz(line: str) -> tuple:
    return float(line[30:38]), float(line[38:46]), float(line[46:54])


def _record_keys(record: dict) -> set:
    """A residue's key as written, and with the chain cut to PDB's one column."""
    chain = str(record["chain"]).strip()
    rest = (str(record["resnum"]).strip(), str(record.get("icode") or "").strip())
    return {(chain, *rest), (chain[:1], *rest)}


def restore_metal_side_chains(pdb_file: Path, reference_file: Path,
                              residues: list[dict]) -> list[dict]:
    """Put metal-bound side chains back where ``reference_file`` has them.

    ``pdb_file`` is rewritten in place.  A side chain that moved gets its heavy
    atoms back and loses its hydrogens, which were placed for the wrong
    orientation; the caller rebuilds them.  Returns one record per restored
    residue, with how far it had moved.  Untouched residues are not rewritten.
    """
    wanted = set().union(*(_record_keys(item) for item in residues)) if residues else set()
    if not wanted:
        return []

    def is_atom(line):
        return line.startswith(("ATOM", "HETATM"))

    def is_side_heavy(line):
        name = line[12:16].strip().upper()
        element = line[76:78].strip().upper() if len(line) >= 78 else ""
        hydrogen = element in ("H", "D") if element else name.lstrip("0123456789")[:1] in ("H", "D")
        return name not in _BACKBONE_ATOMS and not hydrogen

    reference = {}
    for line in Path(reference_file).read_text(errors="ignore").splitlines():
        if is_atom(line) and _pdb_key(line) in wanted and is_side_heavy(line):
            reference.setdefault((_pdb_key(line), line[12:16].strip()), line[30:54])

    lines = Path(pdb_file).read_text(errors="ignore").splitlines()
    moved, names = {}, {}
    for line in lines:
        if not is_atom(line) or not is_side_heavy(line):
            continue
        original = reference.get((_pdb_key(line), line[12:16].strip()))
        if original is None:
            continue
        was = [float(original[start:start + 8]) for start in (0, 8, 16)]
        shift = sum((a - b) ** 2 for a, b in zip(was, _pdb_xyz(line))) ** 0.5
        if shift > 0.01:
            key = _pdb_key(line)
            moved[key] = max(shift, moved.get(key, 0.0))
            names[key] = line[17:20].strip()
    if not moved:
        return []

    out = []
    for line in lines:
        if is_atom(line) and _pdb_key(line) in moved:
            name = line[12:16].strip()
            if is_side_heavy(line):
                original = reference.get((_pdb_key(line), name))
                if original is not None:
                    line = line[:30] + original + line[54:]
            elif name.upper() not in _BACKBONE_ATOMS:
                continue
        out.append(line)
    Path(pdb_file).write_text("\n".join(out) + "\n")
    return [{"chain": key[0], "resnum": key[1], "icode": key[2], "resname": names[key],
             "moved_angstrom": round(shift, 2)} for key, shift in moved.items()]


def displaced_metal_ligands(sites: list[dict], prepared_files: list,
                            tolerance: float = METAL_LIGAND_SHIFT_ANGSTROM) -> list[dict]:
    """Ligands whose distance to the metal no longer matches the deposit."""
    sites = [site for site in sites if site["established"] and site.get("position")]
    if not sites:
        return []
    atoms = {}
    for path in prepared_files:
        for line in Path(path).read_text(errors="ignore").splitlines():
            if line.startswith(("ATOM", "HETATM")):
                atoms.setdefault((_pdb_key(line), line[12:16].strip()), _pdb_xyz(line))
    displaced = []
    for site in sites:
        for item in site["ligands"]:
            found = [atoms[(key, item["atom"])] for key in _record_keys(item)
                     if (key, item["atom"]) in atoms]
            if not found:
                continue
            distance = min(sum((a - b) ** 2 for a, b in zip(xyz, site["position"])) ** 0.5
                           for xyz in found)
            if abs(distance - item["distance_angstrom"]) > tolerance:
                displaced.append({
                    "metal": site["label"], "chain": item["chain"], "resnum": item["resnum"],
                    "resname": item["resname"], "atom": item["atom"],
                    "input_angstrom": item["distance_angstrom"],
                    "prepared_angstrom": round(distance, 2),
                })
    return displaced


def find_metal_waters(structure_path: Path, sites: list[dict]) -> list[dict]:
    """Crystal waters within coordination distance of ``sites``' metals.

    Read-only; one record per water, nearest metal first, with the nearby heavy
    atoms its hydrogens should avoid.
    """
    sites = [site for site in sites if site.get("position")]
    if not sites:
        return []
    import gemmi

    path = str(structure_path)
    structure = (gemmi.make_structure_from_block(gemmi.cif.read(path)[0])
                 if Path(path).suffix.lower() == ".cif" else gemmi.read_pdb(path))
    heavy, waters = [], {}
    for chain in structure[0]:
        for residue in chain:
            is_water = residue.name.strip().upper() in WATER_NAMES
            for atom in residue:
                if atom.element in (gemmi.Element("H"), gemmi.Element("D")):
                    continue
                xyz = (atom.pos.x, atom.pos.y, atom.pos.z)
                if not is_water:
                    heavy.append(xyz)
                    continue
                for site in sites:
                    distance = math.dist(xyz, site["position"])
                    if distance > METAL_CORE_ANGSTROM:
                        continue
                    record = {
                        "metal": site["label"], "metal_resnum": str(site["resnum"]),
                        "chain": chain.name,
                        "resnum": residue.seqid.num,
                        "icode": str(residue.seqid.icode or "").strip(),
                        "distance_angstrom": round(distance, 2),
                        "position": [round(value, 3) for value in xyz],
                        "metal_position": site["position"],
                        "occupancy": atom.occ,
                    }
                    key = (record["chain"], record["resnum"], record["icode"])
                    # Alternate positions are one water: the fuller one is it.
                    if key not in waters or atom.occ > waters[key]["occupancy"]:
                        waters[key] = record
    for record in waters.values():
        record["neighbours"] = [
            xyz for xyz in heavy
            if math.dist(xyz, record["position"]) < 4.0 and xyz != tuple(record["metal_position"])]
    return sorted(waters.values(), key=lambda record: (record["metal"], record["distance_angstrom"]))


def _hydrogens_facing_away(oxygen, metal, neighbours, state: str) -> list:
    """Hydrogen positions pointing off the metal, turned clear of the neighbours."""
    import numpy as np

    oxygen = np.array(oxygen, dtype=float)
    away = oxygen - np.array(metal, dtype=float)
    away /= np.linalg.norm(away)
    side = np.cross(away, [1.0, 0.0, 0.0] if abs(away[0]) < 0.9 else [0.0, 1.0, 0.0])
    side /= np.linalg.norm(side)
    other = np.cross(away, side)
    # TIP3P geometry for water; a bent M-O-H for hydroxide.
    tilt = np.radians(104.52 / 2 if state == "water" else 65.0)
    signs = (1.0, -1.0) if state == "water" else (1.0,)
    best, best_gap = None, -1.0
    for turn in np.radians(np.arange(0, 360, 10)):
        across = np.cos(turn) * side + np.sin(turn) * other
        hydrogens = [oxygen + 0.9572 * (np.cos(tilt) * away + sign * np.sin(tilt) * across)
                     for sign in signs]
        gap = min((float(np.linalg.norm(hydrogen - np.array(xyz)))
                   for hydrogen in hydrogens for xyz in neighbours), default=0.0)
        if gap > best_gap:
            best, best_gap = hydrogens, gap
    return best


def write_metal_water(record: dict, path: Path, state: str = "water") -> None:
    """Write one metal-bound water (HOH) or hydroxide (OH) with its hydrogens."""
    hydrogens = _hydrogens_facing_away(
        record["position"], record["metal_position"], record["neighbours"], state)
    resname, names = ("HOH", ("H1", "H2")) if state == "water" else (HYDROXIDE_RESNAME, ("HO",))
    lines = []
    for serial, (name, xyz) in enumerate(zip(("O", *names), (record["position"], *hydrogens)), 1):
        lines.append(
            f"HETATM{serial:5d}  {name:<3s} {resname:>3s} {str(record['chain'])[:1]}"
            f"{record['resnum']:4d}{record['icode'] or ' '}   "
            f"{xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}  1.00  0.00          {name[0]:>2s}")
    Path(path).write_text("\n".join(lines) + "\nEND\n")
