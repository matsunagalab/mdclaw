"""ZAFF, the zinc Amber force field: a bonded model for ten zinc sites.

A plain zinc ion is one charged sphere.  It lets go of its ligands, or turns
four-coordinate sites into six-coordinate ones.  ZAFF (Peters et al. 2010, doi
10.1021/ct1002626) replaces the site: covalent zinc-ligand bonds and angles, and
charges fitted for the zinc and its ligand residues together.

Three rules this module keeps:

* Exact match or refusal.  A site is one of the ten published ones or it is
  refused; there is no nearest match.
* Nothing outside the site changes.  ``ZAFF.frcmod`` redefines Amber's own atom
  types (``O2``, ``N2``, ``N3``), and loaded as published it alters every Asp and
  Glu of the protein.  Every type the file defines gets a private name here.
* The files are the user's.  Their page says "All materials copyrighted by
  authors", so MDClaw ships no parameters; it checks the files by SHA-256.

The site table, reference geometry and matching need no ZAFF files and no
OpenMM, so refusals come before the topology node begins.
"""

from __future__ import annotations

import hashlib
import math
import os
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path
from typing import Any, Optional

from mdclaw.chemistry_constants import HYDROXIDE_RESNAME

ZAFF_ENV = "MDCLAW_ZAFF_DIR"
ZAFF_URL = "https://ambermd.org/tutorials/advanced/tutorial20/ZAFF.php"
ZAFF_CITATION = "Peters et al. 2010, J. Chem. Theory Comput., doi:10.1021/ct1002626"
ZAFF_SHA256 = {
    "ZAFF.prep": "eefd39e5a4db122813accf40df27669379a91f5ed89b7f35aba5528aa84225a5",
    "ZAFF.frcmod": "3492d30e3cb8bfa389fd332f595a5faa30fb1d20b1ad431e0a0c9614a67da275",
}
ZAFF_FORCEFIELD = "ff14SB"
ZAFF_WATER = "tip3p"
ZAFF_MAX_TIMESTEP_FS = 2.0

# What has been simulated, beyond the energy check every site passed.
# Runs and numbers: docs/memo.md, 2026-12-28.
_ONE_RUN = "simulated in MDClaw, 1 x 3 ns at 2 fs: ligands, distances and angles held"
VALIDATION: dict[int, str] = {
    **{number: _ONE_RUN for number in (1, 2, 3, 4, 5, 7, 9)},
    6: "simulated in MDClaw, 3 x 3 ns at 2 fs: ligands, distances and angles held",
    8: "simulated in MDClaw, 1 x 3 ns at 2 fs: ligands held, but the angles leave the crystal "
       "geometry (Asp-Zn-Asp 119 to 159 degrees; the published value is 155.5)",
}

# Said at every build with that site.
SITE_WARNINGS: dict[int, str] = {
    8: "ZAFF site 8 (two His, two Asp) does not keep its crystal geometry: the published "
       "parameters open the Asp-Zn-Asp angle from about 119 to 159 degrees. Do not interpret the "
       "geometry of this site; compare with --metal-model ion if it matters.",
}

# Site: the zinc residue, then (ligand kind, ZAFF residue) in published order,
# the summed charge, and the structure it was built from.
SITES: dict[int, dict[str, Any]] = {
    1: {"zinc": "ZN1", "ligands": [("CYM", "CY1")] * 4, "charge": -2, "source": "1A5T"},
    2: {"zinc": "ZN2", "ligands": [("CYM", "CY2")] * 3 + [("HIE", "HE1")], "charge": -1,
        "source": "1A73"},
    3: {"zinc": "ZN3", "ligands": [("CYM", "CY3")] * 3 + [("HID", "HD1")], "charge": -1,
        "source": "2GIV"},
    4: {"zinc": "ZN4", "ligands": [("CYM", "CY4")] * 2 + [("HID", "HD2")] * 2, "charge": 0,
        "source": "1A1F"},
    5: {"zinc": "ZN5", "ligands": [("CYM", "CY5")] + [("HID", "HD3")] * 3, "charge": 1,
        "source": "1CK7"},
    6: {"zinc": "ZN6", "ligands": [("HID", "HD4"), ("HID", "HD5"), ("HIE", "HE2"),
                                   ("HOH", "WT1")], "charge": 2, "source": "1CA2"},
    7: {"zinc": "ZN7", "ligands": [("HID", "HD6"), ("HID", "HD7"), ("HIE", "HE3"),
                                   ("OH", "OH1")], "charge": 1, "source": "1CA2"},
    8: {"zinc": "ZN8", "ligands": [("HIE", "HE4")] * 2 + [("ASP", "AP1")] * 2, "charge": 0,
        "source": "1U0A"},
    9: {"zinc": "ZN9", "ligands": [("HID", "HD8"), ("HID", "HD9"), ("HIE", "HE5"),
                                   ("ASP", "AP2")], "charge": 1, "source": "2USN"},
    10: {"zinc": "Z10", "ligands": [("HID", "HDD")] * 4, "charge": 2, "source": "1PB0"},
}
# Where a site gives its two HID different parameters, only the arrangement says
# which is which.  Zinc, then the binding atoms in the order of ``ligands``.
_CARBONIC_ANHYDRASE = [
    (-6.788, -1.621, 15.381), (-7.528, -0.707, 13.770), (-6.001, -3.468, 14.754),
    (-8.127, -2.175, 16.625), (-5.366, -0.357, 16.238)]            # 1CA2
REFERENCE_GEOMETRY = {
    6: _CARBONIC_ANHYDRASE,
    7: _CARBONIC_ANHYDRASE,
    9: [(29.706, 43.243, 38.749), (29.976, 44.205, 36.944), (29.513, 44.799, 40.124),
        (30.912, 41.687, 39.152), (28.024, 42.267, 38.472)],       # 2USN
}
REFERENCE_RMSD_ANGSTROM = 1.0
REFERENCE_MARGIN_ANGSTROM = 0.5

COORDINATION_ANGSTROM = 2.9
# A second carboxylate oxygen this near makes the ligand bidentate.
BIDENTATE_ANGSTROM = 2.5
# Without a prep record, how near a water must be to count as bound.
UNRECORDED_WATER_ANGSTROM = 2.5
RELAXED_DISTANCE_TOLERANCE_ANGSTROM = 0.4

_WATER = {"HOH", "WAT", "H2O", "TIP3", "TP3", "DOD"}
_HISTIDINE = {"HIS", "HID", "HIE", "HIP", "HSD", "HSE", "HSP"}
_TERMINAL_ATOMS = {"OXT", "H1", "H2", "H3"}
_KCAL = 4.184


class ZaffError(ValueError):
    """A refusal with its stable code and the step that resolves it."""

    def __init__(self, code: str, message: str, next_action: str,
                 context: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.next_action = next_action
        self.context = context or {}


# --- the user's files ---------------------------------------------------------


def locate_files(zaff_dir: Optional[str] = None) -> dict[str, Path]:
    """The two ZAFF files, present and byte-identical to the published ones."""
    folder = zaff_dir or os.environ.get(ZAFF_ENV)
    get = (f"Download ZAFF.prep and ZAFF.frcmod from {ZAFF_URL} into one folder, unmodified, "
           f"and pass --zaff-dir <folder> (or set {ZAFF_ENV}). Then run the same (still "
           "pending) node again.")
    if not folder:
        raise ZaffError(code="zaff_files_missing", message="The ZAFF zinc model needs the published ZAFF "
                        "files, which MDClaw does not distribute.", next_action=get)
    paths = {name: Path(folder).expanduser() / name for name in ZAFF_SHA256}
    missing = [name for name, path in paths.items() if not path.is_file()]
    if missing:
        raise ZaffError(code="zaff_files_missing", message=f"{', '.join(missing)} not found in {folder}", next_action=get)
    changed = [name for name, path in paths.items()
               if hashlib.sha256(path.read_bytes()).hexdigest() != ZAFF_SHA256[name]]
    if changed:
        raise ZaffError(code="zaff_files_mismatch", message=f"{', '.join(changed)} in {folder} differs from "
                        "the published file (SHA-256)", next_action=get)
    return paths


def read_prep(path: Path) -> dict[str, dict]:
    """Residues of an Amber prep file: ``{name: {"atoms", "bonds"}}``.

    ``atoms`` are ``(name, type, charge)``; ``bonds`` are index pairs into them.
    """
    residues: dict[str, dict] = {}
    lines = path.read_text(errors="ignore").splitlines()
    index = 0
    while index < len(lines):
        fields = lines[index].split()
        if len(fields) != 3 or fields[1:] != ["INT", "1"]:
            index += 1
            continue
        name = fields[0]
        index += 3                                  # INT, CORR and cutoff lines
        atoms, bonds, serials = [], [], {}
        section = "atoms"
        while lines[index].strip() != "DONE":
            fields = lines[index].split()
            index += 1
            if not fields:
                continue
            if fields[0] in ("LOOP", "IMPROPER"):
                section = fields[0]
            elif section == "atoms":
                if fields[2] == "DU":
                    continue
                serials[int(fields[0])] = len(atoms)
                if int(fields[4]) in serials:
                    bonds.append((serials[int(fields[4])], len(atoms)))
                atoms.append((fields[1], fields[2], float(fields[10])))
            elif section == "LOOP":
                position = {atom[0]: k for k, atom in enumerate(atoms)}
                bonds.append((position[fields[0]], position[fields[1]]))
        residues[name] = {"atoms": atoms, "bonds": bonds}
    return residues


def read_frcmod(path: Path) -> dict[str, list]:
    """Terms of an Amber frcmod file, split into type names and numbers."""
    widths = {"BOND": 2, "ANGL": 3, "DIHE": 4, "IMPR": 4}
    terms: dict[str, list] = {key: [] for key in ("MASS", "BOND", "ANGL", "DIHE", "IMPR", "NONB")}
    section = None
    for line in path.read_text(errors="ignore").splitlines()[1:]:
        if line.strip()[:4] in terms and len(line.split()) == 1:
            section = line.strip()[:4]
        elif line.strip() and section in ("MASS", "NONB"):
            fields = line.split()
            terms[section].append((fields[0], [float(value) for value in fields[1:]]))
        elif line.strip() and section:
            cut = 3 * widths[section] - 1
            types = tuple(part.strip() for part in line[:cut].split("-"))
            terms[section].append((types, [float(value) for value in line[cut:].split()]))
    return terms


# --- conversion to OpenMM ------------------------------------------------------


def forcefield_xml(paths: dict[str, Path], site_ids: list[int]) -> str:
    """An OpenMM ForceField XML holding the residues of ``site_ids``.

    Types the frcmod defines become ``zaff-<type>``; the other atoms use ff14SB's
    own types, so their interactions stay the force field's.
    """
    residues = read_prep(paths["ZAFF.prep"])
    terms = read_frcmod(paths["ZAFF.frcmod"])
    mass = {name: values[0] for name, values in terms["MASS"]}
    # Site 8's free aspartate oxygen is typed O2, which the file's own O2 line
    # (a hydroxide, site 7) would turn into a water oxygen. It stays Amber's
    # carboxylate oxygen, with the terms the file gives it next to D1.
    free = "O2(carboxylate)"
    residues["AP1"]["atoms"] = [
        (atom, free if kind == "O2" else kind, charge)
        for atom, kind, charge in residues["AP1"]["atoms"]]
    for section in ("BOND", "ANGL", "DIHE", "IMPR"):
        terms[section] += [
            (tuple(free if name == "O2" else name for name in types), values)
            for types, values in terms[section] if "O2" in types and "D1" in types]
    # ff14SB has no water hydrogen; its type here carries no van der Waals.
    private = set(mass) | {"HW"}

    def cls(name: str) -> str:
        if name == "X":
            return ""
        if name == free:
            return "protein-O2"
        return f"zaff-{name}" if name in private else f"protein-{name}"

    element = {32.06: "S", 14.01: "N", 16.0: "O", 65.4: "Zn"}
    out = ["<ForceField>", " <AtomTypes>"]
    for name in sorted(private):
        value = mass.get(name, 1.008)
        out.append(f'  <Type name="zaff-{name}" class="zaff-{name}" '
                   f'element="{element.get(value, "H")}" mass="{value}"/>')
    out += [" </AtomTypes>", " <Residues>"]
    donors = {donor for site in SITES.values() for donor in _donor_types(site, residues, mass)}
    for name in dict.fromkeys(
            name for site_id in site_ids
            for name in (SITES[site_id]["zinc"], *(t for _, t in SITES[site_id]["ligands"]))):
        atoms, bonds = residues[name]["atoms"], residues[name]["bonds"]
        out.append(f'  <Residue name="ZAFF-{name}">')
        out += [f'   <Atom name="{atom}" type="{cls(kind)}" charge="{charge}"/>'
                for atom, kind, charge in atoms]
        # A water's H-H line is tleap's rigid-water marker, not a bond.
        out += [f'   <Bond atomName1="{atoms[a][0]}" atomName2="{atoms[b][0]}"/>'
                for a, b in bonds if {atoms[a][1], atoms[b][1]} != {"HW"}]
        for atom, kind, _charge in atoms:
            if kind == "ZN":
                out += [f'   <ExternalBond atomName="{atom}"/>'] * 4
            elif (name, atom) in donors or (atom in ("N", "C") and len(atoms) > 3):
                out.append(f'   <ExternalBond atomName="{atom}"/>')
        out.append("  </Residue>")
    out += [" </Residues>", " <HarmonicBondForce>"]
    for types, (k, length, *_) in terms["BOND"]:
        out.append(f'  <Bond {_classes(types, cls)} length="{length / 10:.6f}" '
                   f'k="{2 * k * _KCAL * 100:.6f}"/>')
    out += [" </HarmonicBondForce>", " <HarmonicAngleForce>"]
    for types, (k, angle, *_) in terms["ANGL"]:
        out.append(f'  <Angle {_classes(types, cls)} angle="{math.radians(angle):.9f}" '
                   f'k="{2 * k * _KCAL:.6f}"/>')
    out += [" </HarmonicAngleForce>", ' <PeriodicTorsionForce ordering="amber">']
    for types, (paths_count, k, phase, period, *_) in terms["DIHE"]:
        out.append(f'  <Proper {_classes(types, cls)} periodicity1="{abs(int(period))}" '
                   f'phase1="{math.radians(phase):.9f}" k1="{k / paths_count * _KCAL:.6f}"/>')
    for types, (k, phase, period, *_) in terms["IMPR"]:
        # Amber lists the central atom third, OpenMM first.
        ordered = (types[2], types[0], types[1], types[3])
        out.append(f'  <Improper {_classes(ordered, cls)} periodicity1="{abs(int(period))}" '
                   f'phase1="{math.radians(phase):.9f}" k1="{k * _KCAL:.6f}"/>')
    out += [" </PeriodicTorsionForce>",
            ' <NonbondedForce coulomb14scale="0.8333333333333334" lj14scale="0.5">',
            '  <UseAttributeFromResidue name="charge"/>']
    for name, (half_rmin, epsilon, *_) in [*terms["NONB"], ("HW", (0.0, 0.0))]:
        sigma = half_rmin * 2 / 2 ** (1 / 6) / 10 or 0.1
        out.append(f'  <Atom type="zaff-{name}" sigma="{sigma:.12f}" '
                   f'epsilon="{epsilon * _KCAL:.8f}"/>')
    out += [" </NonbondedForce>", "</ForceField>"]
    return "\n".join(out)


def load_templates(forcefield: Any, xml: str) -> None:
    """Add the ZAFF templates to an OpenMM ForceField, for explicit use only.

    OpenMM tries every template it knows on every residue, and a disulfide
    cysteine has the same graph as a zinc-bound one.  Taken off the list of
    candidates, a ZAFF template applies only to a residue assigned to it.
    """
    from io import StringIO

    forcefield.loadFile(StringIO(xml))
    for candidates in forcefield._templateSignatures.values():
        candidates[:] = [item for item in candidates if not item.name.startswith("ZAFF-")]


def _classes(types: tuple, cls) -> str:
    return " ".join(f'class{k}="{cls(name)}"' for k, name in enumerate(types, 1))


def _donor_types_by_name(paths: dict[str, Path]) -> dict[str, str]:
    """The zinc-binding atom of every ligand residue, for building with tleap."""
    residues = read_prep(paths["ZAFF.prep"])
    mass = {name: 0.0 for name, _ in read_frcmod(paths["ZAFF.frcmod"])["MASS"]}
    return dict(pair for site in SITES.values() for pair in _donor_types(site, residues, mass))


def _donor_types(site: dict, residues: dict, mass: dict) -> set[tuple[str, str]]:
    """``(residue, atom)`` that binds the zinc: the atom whose type ZAFF defines."""
    out = set()
    for _kind, name in site["ligands"]:
        special = [atom for atom, kind, _ in residues[name]["atoms"] if kind in mass]
        # Both AP2 oxygens carry D2, and AP1's free one the clashing O2.  Their
        # own reference structures bind through OD2.
        out.add((name, "OD2" if "OD2" in special else special[0]))
    return out


# --- matching ------------------------------------------------------------------


def _read_residues(pdb_path: Path) -> list[dict]:
    residues: list[dict] = []
    key = None
    for line in Path(pdb_path).read_text(errors="ignore").splitlines():
        if line.startswith("TER"):
            key = None
        if not line.startswith(("ATOM", "HETATM")):
            continue
        this = line[17:27]
        if this != key:
            key = this
            residues.append({"resname": line[17:21].strip().upper(), "chain": line[21].strip(),
                             "resnum": line[22:26].strip(), "icode": line[26].strip(),
                             "atoms": {}})
        residues[-1]["atoms"][line[12:16].strip().upper()] = (
            float(line[30:38]), float(line[38:46]), float(line[46:54]))
    return residues


def _label(residue: dict) -> str:
    return f"{residue['chain']}:{residue['resname']}{residue['resnum']}{residue['icode']}"


def _kind(residue: dict, atom: str) -> str:
    """What the ligand is to ZAFF, or a description no site has."""
    name, atoms = residue["resname"], set(residue["atoms"])
    if name in _WATER:
        return "HOH"
    if name == "OH":
        return "OH"
    if atoms & _TERMINAL_ATOMS:
        return f"chain-terminal {name}"
    if name in ("CYS", "CYM", "CYX") and atom == "SG":
        return "CYS with its proton" if "HG" in atoms else "CYM"
    if name in _HISTIDINE:
        state = {(True, False): "HID", (False, True): "HIE"}.get(
            ("HD1" in atoms, "HE2" in atoms), "HIP")
        return state if (state, atom) in (("HID", "NE2"), ("HIE", "ND1")) else f"{state} via {atom}"
    if name in ("ASP", "ASH") and atom in ("OD1", "OD2"):
        return "protonated ASP" if atoms & {"HD1", "HD2"} else "ASP"
    return f"{name} {atom}"


def _coordination(zinc: dict, residues: list[dict], waters: Optional[list[dict]]) -> list[dict]:
    """The zinc's ligands, one record per residue, by its nearest N, O or S."""
    centre = zinc["atoms"]["ZN"]
    recorded = None if waters is None else [
        float(item["distance_angstrom"]) for item in waters
        if str(item.get("metal_resnum")) == zinc["resnum"]]
    ligands = []
    for residue in residues:
        if residue is zinc:
            continue
        near = sorted((math.dist(xyz, centre), atom) for atom, xyz in residue["atoms"].items()
                      if atom[0] in "NOS" and abs(xyz[0] - centre[0]) <= COORDINATION_ANGSTROM)
        near = [item for item in near if item[0] <= COORDINATION_ANGSTROM]
        if not near:
            continue
        distance, atom = near[0]
        if residue["resname"] in _WATER:
            # Solvation may pack a bulk water this close; only a kept one is a ligand.
            kept = (distance <= UNRECORDED_WATER_ANGSTROM if recorded is None
                    else any(abs(distance - value) <= 0.05 for value in recorded))
            if not kept:
                continue
        kind = _kind(residue, atom)
        if kind == "ASP" and len(near) > 1 and near[1][0] < BIDENTATE_ANGSTROM:
            kind = "ASP through both oxygens"
        ligands.append({"residue": residue, "atom": atom, "distance": distance, "kind": kind})
    return ligands


def superposition_rmsd(points, reference) -> float:
    """RMSD of two equally long point lists after the best rotation (no mirror)."""
    import numpy as np

    a = np.array(points, dtype=float)
    b = np.array(reference, dtype=float)
    a, b = a - a.mean(0), b - b.mean(0)
    u, _s, vt = np.linalg.svd(a.T @ b)
    flip = np.diag([1.0, 1.0, np.sign(np.linalg.det(u @ vt))])
    return float(np.sqrt((((a @ (u @ flip @ vt)) - b) ** 2).sum() / len(a)))


def parse_site_requests(values: Optional[list[str]]) -> dict[str, dict]:
    """``CHAIN:RESNUM=SITE``, ``=ion``, or ``=SITE/HIS,HIS`` (published order)."""
    requests = {}
    for value in values or []:
        zinc, _, choice = str(value).partition("=")
        site, _, order = choice.partition("/")
        valid = ":" in zinc and (site == "ion" and not order
                                 or site.isdigit() and int(site) in SITES)
        names = [item.strip() for item in order.split(",") if item.strip()]
        if not valid or (order and len(names) != 2):
            raise ZaffError(
                code="zaff_site_unsupported", message=f"--zaff-site {value!r} is not CHAIN:RESNUM=SITE",
                next_action="Write --zaff-site as CHAIN:RESNUM=SITE with SITE 1 to 10 or 'ion' (for example "
                "B:262=6), or B:262=6/94,96 to name the two histidines in the published order. "
                "Then run the same (still pending) node again.")
        requests[zinc.strip()] = {"ion": site == "ion", "site": None if site == "ion" else int(site),
                                  "order": names}
    return requests


def match_sites(pdb_path: Path, *, waters: Optional[list[dict]] = None,
                requests: Optional[list[str]] = None) -> dict:
    """Match every zinc in ``pdb_path`` to a published site, or refuse.

    ``waters`` is the prep node's ``metal_waters`` record (``[]`` when it kept
    none, ``None`` outside a job). Returns ``{"sites": [...], "ions": [...]}``;
    each ligand of a site carries its ZAFF residue, binding atom and position.
    """
    wanted = parse_site_requests(requests)
    residues = _read_residues(pdb_path)
    zincs = [item for item in residues if item["resname"] == "ZN" and "ZN" in item["atoms"]]
    known = {f"{item['chain']}:{item['resnum']}{item['icode']}" for item in zincs}
    unknown = sorted(set(wanted) - known)
    if unknown or not zincs:
        raise ZaffError(
            code="zaff_site_unsupported",
            message=f"--zaff-site names {', '.join(unknown)}, but the zincs here are "
            f"{', '.join(sorted(known))}" if zincs else "This structure holds no zinc ion",
            next_action="Name a zinc that is in the topology input, or drop --zaff-site. Without a zinc, "
            "drop --metal-model zaff. Then run the same (still pending) node again.")

    sites, ions, owner = [], [], {}
    for zinc in zincs:
        key = f"{zinc['chain']}:{zinc['resnum']}{zinc['icode']}"
        request = wanted.get(key, {})
        ligands = _coordination(zinc, residues, waters)
        if request.get("ion"):
            ions.append({"zinc": key, "reason": "requested"})
            continue
        if len(ligands) < 2 and not request:
            ions.append({"zinc": key, "reason": f"held by {len(ligands)} ligand(s); not a site"})
            continue
        site = _match_one(key, zinc, ligands, request)
        for ligand in site["ligands"]:
            other = owner.setdefault(ligand["residue"], key)
            if other != key:
                raise ZaffError(
                    code="zaff_site_unsupported",
                    message=f"{ligand['residue']} binds both {other} and {key}; ZAFF has no shared ligand",
                    next_action=_keep_as_ion(key))
        sites.append(site)
    if not sites:
        raise ZaffError(
            code="zaff_site_unsupported", message="No zinc here is a ZAFF site: "
            + "; ".join(f"{item['zinc']} {item['reason']}" for item in ions),
            next_action="Drop --metal-model zaff to build with the plain ion, then run the same (still "
            "pending) node again.")
    return {"sites": sites, "ions": ions}


def _keep_as_ion(key: str) -> str:
    return (f"Pass --zaff-site {key}=ion to keep this zinc as a plain ion, or drop --metal-model "
            "zaff. A plain ion may lose its ligands during MD: say so when reporting. Then run "
            "the same (still pending) node again.")


def _match_one(key: str, zinc: dict, ligands: list[dict], request: dict) -> dict:
    found = Counter(item["kind"] for item in ligands)
    text = ", ".join(f"{_label(item['residue'])} {item['atom']} ({item['kind']}, "
                     f"{item['distance']:.2f} A)" for item in ligands) or "none"
    context = {"zinc": key, "ligands": text}
    if found == Counter({"HID": 2, "HIE": 1}):
        raise ZaffError(
            code="zaff_water_required",
            message=f"Zinc {key} is held by three histidines ({text}). ZAFF sites 6 and 7 need the "
            "fourth ligand, the metal-bound water or hydroxide.",
            next_action="Prepare again with --keep-metal-waters (a new prep node, then solv and topo); add "
            "--metal-water-state hydroxide only if the site is known to hold a hydroxide.", context=context)
    site_id = next((number for number, site in SITES.items()
                    if Counter(kind for kind, _ in site["ligands"]) == found), None)
    if site_id is None:
        raise ZaffError(code="zaff_site_unsupported",
                        message=f"Zinc {key} matches none of the ten ZAFF sites; its ligands are: {text}",
                        next_action=_keep_as_ion(key), context=context)
    if request.get("site") not in (None, site_id):
        raise ZaffError(
            code="zaff_site_unsupported",
            message=f"--zaff-site asks for site {request['site']} at {key}, but its ligands ({text}) are "
            f"those of site {site_id}",
            next_action=f"Drop --zaff-site {key}, or correct the preparation if the ligands are wrong. Then "
            "run the same (still pending) node again.", context=context)

    site = SITES[site_id]
    order, rmsd = _order_ligands(key, zinc, ligands, site_id, request.get("order") or [])
    return {
        "zinc": key, "site_id": site_id, "zinc_template": site["zinc"],
        "zinc_position": zinc["atoms"]["ZN"], "charge": site["charge"], "source": site["source"],
        "reference_rmsd_angstrom": rmsd,
        "ligands": [
            {"residue": _label(item["residue"]), "atom": item["atom"], "template": template,
             "position": item["residue"]["atoms"][item["atom"]],
             "distance_angstrom": round(item["distance"], 2)}
            for item, (_kind_name, template) in zip(order, site["ligands"])],
    }


def _order_ligands(key, zinc, ligands, site_id, named) -> tuple[list[dict], Optional[float]]:
    """Ligands in the published order; the two-HID sites are settled by shape."""
    site = SITES[site_id]
    pool = sorted(ligands, key=lambda item: item["distance"])
    order = []
    for kind, _template in site["ligands"]:
        pick = next(item for item in pool if item["kind"] == kind)
        pool.remove(pick)
        order.append(pick)
    if site_id not in REFERENCE_GEOMETRY:
        return order, None
    ranked = []
    for first, second in permutations(order[:2]):
        candidate = [first, second, *order[2:]]
        points = [zinc["atoms"]["ZN"],
                  *(item["residue"]["atoms"][item["atom"]] for item in candidate)]
        ranked.append((superposition_rmsd(points, REFERENCE_GEOMETRY[site_id]), candidate))
    ranked.sort(key=lambda item: item[0])
    numbers = [item["residue"]["resnum"] for item in ranked[0][1][:2]]
    if named:
        for rmsd, candidate in ranked:
            if [item["residue"]["resnum"] for item in candidate[:2]] == named:
                return candidate, round(rmsd, 2)
        raise ZaffError(
            code="zaff_site_ambiguous", message=f"--zaff-site names {','.join(named)}, but the two HID ligands "
            f"of {key} are {', '.join(numbers)}",
            next_action=f"Write --zaff-site {key}={site_id}/{','.join(numbers)} or the other order, then run "
            "the same (still pending) node again.")
    (best, candidate), (other, _) = ranked
    if best > REFERENCE_RMSD_ANGSTROM or other - best < REFERENCE_MARGIN_ANGSTROM:
        raise ZaffError(
            code="zaff_site_ambiguous",
            message=f"Site {site_id} gives its two HID different parameters, and the arrangement at {key} "
            f"does not settle which is which (RMSD to {site['source']}: {best:.2f} A for "
            f"{', '.join(numbers)}, {other:.2f} A swapped)",
            next_action=f"Compare the site with {site['source']} and name the order: --zaff-site "
            f"{key}={site_id}/{','.join(numbers)} or the reverse. Then run the same (still "
            "pending) node again.",
            context={"zinc": key, "rmsd_angstrom": round(best, 2), "swapped_rmsd_angstrom": round(other, 2)})
    return candidate, round(best, 2)


# --- applying to a topology -----------------------------------------------------


def bond_sites(topology: Any, positions: Any, plan: dict) -> dict:
    """Bond each planned zinc to its ligands; returns ``{residue: template name}``.

    Atoms are found by position: residue labels repeat once solvent is packed.
    """
    import numpy as np
    from openmm import unit

    xyz = np.array(positions.value_in_unit(unit.angstrom), dtype=float)
    atoms = list(topology.atoms())

    def at(position, what):
        gap = np.abs(xyz - np.array(position)).max(axis=1)
        index = int(gap.argmin())
        if gap[index] > 0.01:
            raise ValueError(f"{what} is not at its input position in the loaded topology")
        return atoms[index]

    present = {frozenset((bond[0].index, bond[1].index)) for bond in topology.bonds()}
    templates = {}
    for site in plan["sites"]:
        zinc = at(site["zinc_position"], f"zinc {site['zinc']}")
        templates[zinc.residue] = f"ZAFF-{site['zinc_template']}"
        for ligand in site["ligands"]:
            atom = at(ligand["position"], ligand["residue"])
            templates[atom.residue] = f"ZAFF-{ligand['template']}"
            if frozenset((zinc.index, atom.index)) not in present:
                topology.addBond(zinc, atom)
            members = list(atom.residue.atoms())
            if ligand["template"] == "OH1" and not any(
                    {bond[0], bond[1]} == set(members) for bond in topology.bonds()):
                topology.addBond(*members)
    return templates


def _site_atoms(topology: Any, templates: dict) -> list[tuple[Any, list]]:
    """Each planned zinc atom with the four atoms bonded to it."""
    zincs = {next(iter(residue.atoms())): [] for residue in templates
             if sum(1 for _ in residue.atoms()) == 1}
    for bond in topology.bonds():
        for one, two in ((bond[0], bond[1]), (bond[1], bond[0])):
            if one in zincs:
                zincs[one].append(two)
    return list(zincs.items())


def verify_system(system: Any, topology: Any, templates: dict, plan: dict,
                  paths: dict[str, Path]) -> dict:
    """Check the built System against the published site; raises on a difference."""
    from openmm import HarmonicAngleForce, HarmonicBondForce, NonbondedForce, unit

    prep = read_prep(paths["ZAFF.prep"])
    terms = read_frcmod(paths["ZAFF.frcmod"])
    mass = {name for name, _ in terms["MASS"]}
    bond_terms = {frozenset(types): values for types, values in terms["BOND"]}
    angle_terms = {(frozenset((types[0], types[2])), types[1]): values
                   for types, values in terms["ANGL"]}
    forces = {type(force): force for force in system.getForces()}
    charges = [forces[NonbondedForce].getParticleParameters(k)[0].value_in_unit(
        unit.elementary_charge) for k in range(system.getNumParticles())]
    bonds, angles = {}, {}
    for k in range(forces[HarmonicBondForce].getNumBonds()):
        a, b, length, strength = forces[HarmonicBondForce].getBondParameters(k)
        bonds.setdefault(frozenset((a, b)), []).append((
            strength.value_in_unit(unit.kilocalorie_per_mole / unit.angstrom**2) / 2,
            length.value_in_unit(unit.angstrom)))
    for k in range(forces[HarmonicAngleForce].getNumAngles()):
        a, b, c, angle, strength = forces[HarmonicAngleForce].getAngleParameters(k)
        angles.setdefault((frozenset((a, c)), b), []).append((
            strength.value_in_unit(unit.kilocalorie_per_mole / unit.radian**2) / 2,
            angle.value_in_unit(unit.degree)))

    def same(found, published):
        return found is not None and len(found) == 1 and all(
            abs(x - y) < 1e-3 for x, y in zip(found[0], published))

    def donor_type(atom):
        name = templates[atom.residue].removeprefix("ZAFF-")
        special = [kind for label, kind, _ in prep[name]["atoms"] if kind in mass and label != "OD1"]
        return special[0]

    problems, report = [], []
    by_zinc = {f"{atom.residue.chain.id}:{atom.residue.id}": (atom, bound)
               for atom, bound in _site_atoms(topology, templates)}
    for site in plan["sites"]:
        zinc, bound = by_zinc.get(site["zinc"], (None, []))
        if zinc is None or len(bound) != 4:
            problems.append(f"zinc {site['zinc']} has {len(bound)} bonds, not 4")
            continue
        kinds = {atom: donor_type(atom) for atom in bound}
        for atom in bound:
            if not same(bonds.get(frozenset((zinc.index, atom.index))),
                        bond_terms[frozenset(("ZN", kinds[atom]))]):
                problems.append(f"{site['zinc']} bond to {atom.residue.name}{atom.residue.id}")
        for one, two in combinations(bound, 2):
            if not same(angles.get((frozenset((one.index, two.index)), zinc.index)),
                        angle_terms[(frozenset((kinds[one], kinds[two])), "ZN")]):
                problems.append(f"{site['zinc']} angle {one.residue.id}-ZN-{two.residue.id}")
        total = sum(charges[atom.index] for residue in {zinc.residue, *(a.residue for a in bound)}
                    for atom in residue.atoms())
        if abs(total - site["charge"]) > 0.01:
            problems.append(f"{site['zinc']} site charge {total:.3f}, published {site['charge']}")
        report.append({"zinc": site["zinc"], "bonds": 4, "angles": 6,
                       "site_charge_e": round(total, 3)})
    if problems:
        raise ValueError("ZAFF was not applied as published: " + "; ".join(problems))
    return {"status": "passed", "sites": report}


def check_relaxed_distances(topology: Any, positions: Any, templates: dict,
                            paths: dict[str, Path]) -> list[dict]:
    """Zinc-ligand distances after relaxation against ZAFF's own bond lengths."""
    from openmm import unit

    prep = read_prep(paths["ZAFF.prep"])
    lengths = {(set(types) - {"ZN"}).pop(): values[1]
               for types, values in read_frcmod(paths["ZAFF.frcmod"])["BOND"] if "ZN" in types}
    xyz = positions.value_in_unit(unit.angstrom)
    out = []
    for zinc, bound in _site_atoms(topology, templates):
        for atom in bound:
            name = templates[atom.residue].removeprefix("ZAFF-")
            kind = [kind for label, kind, _ in prep[name]["atoms"]
                    if kind in lengths and label != "OD1"][0]
            distance = math.dist(tuple(xyz[zinc.index]), tuple(xyz[atom.index]))
            out.append({"ligand": f"{atom.residue.chain.id}:{atom.residue.name}{atom.residue.id}",
                        "atom": atom.name, "distance_angstrom": round(distance, 2),
                        "published_angstrom": lengths[kind],
                        "within_tolerance": abs(distance - lengths[kind])
                        <= RELAXED_DISTANCE_TOLERANCE_ANGSTROM})
    return out


# --- the topology tool's side -----------------------------------------------------


def plan_zaff(pdb_path: Path, *, zaff_dir: Optional[str], requests: Optional[list[str]],
              waters: Optional[list[dict]], forcefield: Optional[str], water_model: Optional[str],
              solvent_type: str) -> dict:
    """Everything ``--metal-model zaff`` needs, or a :class:`ZaffError`."""
    if (forcefield, water_model, solvent_type) != (ZAFF_FORCEFIELD, ZAFF_WATER, "explicit"):
        raise ZaffError(
            code="zaff_forcefield_unsupported",
            message=f"ZAFF is used here with {ZAFF_FORCEFIELD} and explicit TIP3P water only; this build "
            f"is {forcefield} with {water_model or 'no water'} ({solvent_type})",
            next_action="Create a new solv node from the same prep node with --water-model tip3p, then a new "
            "topo node with --metal-model zaff (and no --forcefield: ff14SB pairs with TIP3P). If "
            "the water is already TIP3P, only drop --forcefield and run the same node again.")
    paths = locate_files(zaff_dir)
    return {"paths": paths, "plan": match_sites(pdb_path, waters=waters, requests=requests)}


def describe_model(zaff: dict) -> dict:
    """The provenance record of a ZAFF build."""
    plan = zaff["plan"]
    return {
        "model": "zaff",
        "citation": ZAFF_CITATION,
        "files_sha256": dict(ZAFF_SHA256),
        "sites": [{
            "zinc": site["zinc"], "site_id": site["site_id"], "built_from": site["source"],
            "site_charge_e": site["charge"],
            "reference_rmsd_angstrom": site["reference_rmsd_angstrom"],
            "validation": VALIDATION.get(site["site_id"], "published parameters, energies match "
                                         "tleap; not yet simulated in MDClaw"),
            "ligands": [{key: ligand[key] for key in
                         ("residue", "atom", "template", "distance_angstrom")}
                        for ligand in site["ligands"]],
        } for site in plan["sites"]],
        "plain_ion_zincs": plan["ions"],
    }


def site_warnings(zaff: dict) -> list[str]:
    """Known defects of the published parameters for the sites in this build."""
    out = []
    for number in sorted({site["site_id"] for site in zaff["plan"]["sites"]} & set(SITE_WARNINGS)):
        zincs = ", ".join(site["zinc"] for site in zaff["plan"]["sites"] if site["site_id"] == number)
        out.append(f"{zincs}: {SITE_WARNINGS[number]}")
    return out


def plain_ion_warnings(pdb_path: Path, waters: Optional[list[dict]]) -> list[str]:
    """What to know before running a coordinated metal as a plain ion."""
    from mdclaw.structure.metal_site import detect_metal_sites

    held = [site for site in detect_metal_sites(pdb_path)
            if len({(item["chain"], item["resnum"], item.get("icode")) for item in site["ligands"]
                    if item["distance_angstrom"] <= COORDINATION_ANGSTROM}) >= 3]
    if not held:
        return []
    names = ", ".join(site["label"] for site in held)
    advice = ""
    if any(site["element"] == "ZN" for site in held):
        try:
            plan = match_sites(pdb_path, waters=waters)
            advice = (" ZAFF has parameters for " + ", ".join(
                f"{site['zinc']} (site {site['site_id']})" for site in plan["sites"])
                + ": see --metal-model zaff.")
        except ZaffError as exc:
            if exc.code == "zaff_water_required":
                advice = " " + str(exc)
    return [f"{names}: coordinated metal modelled as a plain ion, which can lose or change its "
            f"ligands during MD. Check the site in the trajectory before using it.{advice}"]


def holds_hydroxide(pdb_path: Path) -> bool:
    return any(line.startswith(("ATOM", "HETATM")) and line[17:20].strip() == HYDROXIDE_RESNAME
               for line in Path(pdb_path).read_text(errors="ignore").splitlines())


def timestep_problem(metadata: dict, timestep_fs: Any, hmr: Any) -> Optional[str]:
    """Why a run on this topology may not use the requested step, or None."""
    if (metadata or {}).get("metal_model") != "zaff":
        return None
    try:
        too_long = timestep_fs is not None and float(timestep_fs) > ZAFF_MAX_TIMESTEP_FS
    except (TypeError, ValueError):
        return None
    if not too_long and hmr is not True:
        return None
    return (f"This topology holds a ZAFF zinc site, tested at {ZAFF_MAX_TIMESTEP_FS:g} fs without "
            "hydrogen mass repartitioning only; this run asks for "
            + (f"--timestep-fs {timestep_fs}" if too_long else "--hmr"))
