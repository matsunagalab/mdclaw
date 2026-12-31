"""
Structure Server - PDB retrieval and structure cleaning tools.

Provides tools for:
- Automatic retrieval of structure files from PDB/AlphaFold/PDB-REDO (prefers mmCIF)
- Chain separation and classification using gemmi
- Structure cleaning, missing residue modeling, water/heterogen removal, and protonation using PDBFixer
- Automatic detection of disulfide bonds and CYS->CYX renaming
- Mutation modeling with HPacker
- Ligand chemistry preparation with SMILES/SDF template matching
- LLM-friendly structure validation and error reporting at each step
"""

# Configure logging early to suppress noisy third-party logs
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(__file__)))
from mdclaw._common import setup_logger  # noqa: E402

logger = setup_logger(__name__)

import re  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import List, Optional, Dict  # noqa: E402

from mdclaw.structure.pdb_utils import resolve_residue_site  # noqa: E402
from mdclaw.structure.source_io import read_source_structure, solute_altlocs  # noqa: E402

# One S-S bond window for every reader of a disulfide geometry. A declared or
# detected pair *outside* it is not the same finding on both sides: longer than
# the window means the bond was never formed (MODELLER left the sulfurs apart);
# shorter means the two sulfurs overlap in the deposit -- a modelling defect a
# harmonic bond relaxes at minimization, not a missing bond. The two are told
# apart as ``geometry`` = ``"bonded"`` / ``"overlap"`` / ``"not_formed"``.
DISULFIDE_BOND_MIN_ANGSTROM = 1.8
DISULFIDE_BOND_MAX_ANGSTROM = 2.3


def disulfide_geometry(distance) -> Optional[str]:
    """Classify an SG-SG distance against the bond window (None when unknown)."""
    if distance is None:
        return None
    if distance < DISULFIDE_BOND_MIN_ANGSTROM:
        return "overlap"
    if distance > DISULFIDE_BOND_MAX_ANGSTROM:
        return "not_formed"
    return "bonded"


def validate_declared_disulfide_pairs(pairs) -> list[str]:
    """Problems with a caller-supplied ``disulfide_pairs`` list, one line each.

    The public shape is ``{"cys1": {"chain", "resnum"[, "icode"]}, "cys2": {...}
    [, "form_bond"]}``. Nothing downstream checked it: a string became an
    ``AttributeError`` (``unhandled_exception``) and a dict without ``cys1``
    became a bond that silently vanished. Checked before the node is touched.
    """
    problems: list[str] = []
    if not isinstance(pairs, list):
        return [f"disulfide_pairs must be a JSON list, got {type(pairs).__name__}"]
    for index, pair in enumerate(pairs):
        where = f"disulfide_pairs[{index}]"
        if not isinstance(pair, dict):
            problems.append(f"{where}: expected an object with cys1 and cys2, got {pair!r}")
            continue
        for end in ("cys1", "cys2"):
            site = pair.get(end)
            if not isinstance(site, dict):
                problems.append(f"{where}.{end}: expected an object with chain and resnum, got {site!r}")
                continue
            chain = site.get("chain")
            if not isinstance(chain, str) or not chain.strip():
                problems.append(f"{where}.{end}.chain: expected a chain id, got {chain!r}")
            label = site.get("source_label_asym_id")
            if label is not None and (not isinstance(label, str) or not label.strip()):
                problems.append(f"{where}.{end}.source_label_asym_id: expected a nonempty label, got {label!r}")
            resnum = site.get("resnum")
            if isinstance(resnum, bool) or not (
                isinstance(resnum, int) or (isinstance(resnum, str) and resnum.strip().lstrip("-").isdigit())
            ):
                problems.append(f"{where}.{end}.resnum: expected an integer residue number, got {resnum!r}")
            icode = site.get("icode")
            if icode is not None and not isinstance(icode, str):
                problems.append(f"{where}.{end}.icode: expected a string insertion code, got {icode!r}")
        if "form_bond" in pair and not isinstance(pair["form_bond"], bool):
            problems.append(f"{where}.form_bond: expected true or false, got {pair['form_bond']!r}")
    return problems


def _selected_atom(residue, name):
    """Use the same alternate position the split exports to the protein."""
    positions = solute_altlocs(residue)
    return next((atom for atom in residue if atom.name == name and atom.altloc in positions), None)


def measure_disulfide_pairs(structure_path, pairs) -> List[dict]:
    """SG-SG distance of each declared pair as it stands in ``structure_path``.

    Measured on the input before anything is rebuilt, so a pair that comes back
    short *after* MODELLER can be read against what the deposit itself says.
    Pairs are the public nested ``cys1``/``cys2`` shape or the flat
    ``chain1``/``resnum1`` shape; an endpoint that cannot be found yields
    ``sg_sg_angstrom: None`` rather than being dropped.
    """
    path = Path(structure_path)
    try:
        st, _ = read_source_structure(path)
    except Exception as exc:  # noqa: BLE001 - measurement is advisory
        logger.warning(f"Could not read {path.name} to measure disulfides: {exc}")
        return []
    model = st[0]
    sg: dict[tuple, list] = {}
    for chain in model:
        for res in chain:
            if res.name in ("CYS", "CYX", "CYM"):
                atom = _selected_atom(res, "SG")
                # Include unobserved sulfurs. A missing atom in one copy
                # cannot make a different copy's position unambiguous.
                key = (chain.name, res.seqid.num, (res.seqid.icode or "").strip())
                sg.setdefault(key, []).append((res.subchain, atom.pos if atom else None))

    def position(site, label):
        matches = [pos for source, pos in sg.get(site, ()) if not label or source == label]
        return matches[0] if len(matches) == 1 else None

    out = []
    unreadable = {"chain1": None, "resnum1": None, "icode1": None, "chain2": None,
                  "resnum2": None, "icode2": None, "sg_sg_angstrom": None, "geometry": None}
    for pair in pairs or []:
        # One entry per input pair, always: callers zip this list with the
        # declared list, and a skipped entry would shift every geometry after
        # it onto the wrong bond.
        try:
            if isinstance(pair, dict) and "cys1" in pair and "cys2" in pair:
                ends = [pair["cys1"], pair["cys2"]]
                labels = [e.get("source_label_asym_id") for e in ends]
                sites = [(str(e.get("chain", "")), int(e["resnum"]), str(e.get("icode") or "").strip())
                         for e in ends]
            elif isinstance(pair, dict) and "chain1" in pair and "chain2" in pair:
                labels = [None, None]
                sites = [(str(pair["chain1"]), int(pair["resnum1"]), str(pair.get("icode1") or "").strip()),
                         (str(pair["chain2"]), int(pair["resnum2"]), str(pair.get("icode2") or "").strip())]
            else:
                raise ValueError("unrecognised disulfide pair shape")
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            out.append({**unreadable, "error": str(exc)})
            continue
        one, two = (position(site, label) for site, label in zip(sites, labels))
        distance = round(one.dist(two), 3) if one is not None and two is not None else None
        out.append({
            "chain1": sites[0][0], "resnum1": sites[0][1], "icode1": sites[0][2],
            "chain2": sites[1][0], "resnum2": sites[1][1], "icode2": sites[1][2],
            "sg_sg_angstrom": distance,
            "geometry": disulfide_geometry(distance),
        })
    return out


from mdclaw._common import (  # noqa: E402
    BaseToolWrapper,
)

# Default working directory for prepare_complex when output_dir is not specified
WORKING_DIR = Path(".")
PDB_CHAIN_ID_POOL = (
    list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    + list("abcdefghijklmnopqrstuvwxyz")
    + list("0123456789")
)
_DEUTERIUM_FALLBACK_ATOM_NAME_RE = re.compile(r"^D[0-9]*$")
DEFAULT_TERMINAL_CAP_FORCEFIELD = "ff19SB"
SUPPORTED_N_TERMINAL_CAPS = {"ACE"}
SUPPORTED_C_TERMINAL_CAPS = {"NME"}
TERMINAL_CAP_RESIDUES = SUPPORTED_N_TERMINAL_CAPS | SUPPORTED_C_TERMINAL_CAPS
SUPPORTED_PREP_SOLVENT_TYPES = {"explicit", "implicit", "vacuum"}

# Initialize tool wrappers
pdb2pqr_wrapper = BaseToolWrapper("pdb2pqr")
pdb4amber_wrapper = BaseToolWrapper("pdb4amber")


def _reconcile_cyx_cys_in_pdb(
    pdb_file: str,
    disulfide_bonds: List[dict],
    ph: float = 7.4,
) -> Dict[str, object]:
    """Rewrite CYS/CYX residue names in *pdb_file* to match *disulfide_bonds*.

    pdb2pqr geometrically detects SS-bonded cysteines and renames them to
    CYX independently of what ``clean_protein`` is told. When the caller
    supplies an explicit ``disulfide_pairs`` list (complete replacement),
    ``result["disulfide_bonds"]`` is the authoritative view and this
    helper brings the merged PDB in line with it:

    - CYX residues *not* in ``disulfide_bonds`` are demoted back to CYS
      (otherwise the Amber CYX template would be applied to a residue
      without an SS bond, leaving SG unprotonated — chemically wrong).
    - CYS residues that *are* in ``disulfide_bonds`` are promoted to CYX.

    A demoted CYS that arrived without ``HG`` is rebuilt through the canonical
    CYS protonation path. Every final CYX instead has ``HG`` stripped:
    SS-bonded cysteines have their SG bonded to another SG, not to a proton,
    and the Amber CYX template has no ``HG`` atom — a surviving HG fails
    template matching at openmmforcefields build time (and historically caused
    tleap to abort with ``FATAL: Atom .R<CYX N>.A<HG> does not have a type``).
    Observed for 5vm0_A and 7on5_A in the 2422-row batch.

    Runs unconditionally after merge; it is a no-op whenever the
    auto-detection path agrees with pdb2pqr (the common case).
    """
    path = Path(pdb_file)
    lines = path.read_text().splitlines()

    # Every cysteine in the file, keyed the way a bond names one. Resolving
    # against this rather than a bare (chain, resnum) is what keeps an
    # insertion-coded neighbour from being renamed instead: MODELLER can now
    # patch the right Cys, and renaming a different one here would put the bond
    # and the CYX label on two different residues.
    cysteines: dict[tuple[str, int, str], set[str]] = {}
    for line in lines:
        if len(line) >= 27 and line.startswith(("ATOM", "HETATM")):
            if line[17:20].strip() in {"CYS", "CYX", "CYM"}:
                try:
                    site = (line[21].strip(), int(line[22:26].strip()),
                            line[26].strip())
                    cysteines.setdefault(site, set()).add(line[12:16].strip())
                except ValueError:
                    continue

    target_cyx: set = set()
    unresolved: list = []
    for bond in disulfide_bonds:
        # A pair named with form_bond false is kept reduced: its cysteines
        # stay CYS (a CYX with no partner fails at the topology).
        if bond.get("form_bond") is False:
            continue
        for key in ("cys1", "cys2"):
            entry = bond.get(key) or {}
            chain = entry.get("chain")
            resnum = entry.get("resnum")
            if chain is None or resnum is None:
                continue
            site, problem = resolve_residue_site(
                cysteines, chain, resnum, entry.get("icode"))
            if site is None:
                unresolved.append(problem)
                continue
            target_cyx.add(site)
    out: List[str] = []
    renamed_to_cys = 0
    renamed_to_cyx = 0
    stripped_hg = 0
    demoted_to_cys: set[tuple[str, int, str]] = set()

    for line in lines:
        if len(line) >= 27 and line.startswith(("ATOM", "HETATM")):
            resname = line[17:20].strip()
            chain = line[21].strip()
            try:
                resnum = int(line[22:26].strip())
            except ValueError:
                out.append(line)
                continue
            key = (chain, resnum, line[26].strip())
            final_resname = resname
            if resname == "CYX" and key not in target_cyx:
                line = line[:17] + "CYS" + line[20:]
                final_resname = "CYS"
                renamed_to_cys += 1
                demoted_to_cys.add(key)
            elif resname in {"CYS", "CYM"} and key in target_cyx:
                line = line[:17] + "CYX" + line[20:]
                final_resname = "CYX"
                renamed_to_cyx += 1

            # Drop the thiol hydrogen from every CYX record. This covers
            # both the CYS→CYX promotion path above and pre-existing CYX
            # residues from pdb2pqr that still carry HG (which would fail
            # template matching against the Amber CYX residue template at
            # openmmforcefields build time).
            if final_resname == "CYX" and line[12:16].strip() == "HG":
                stripped_hg += 1
                continue
        out.append(line)

    path.write_text("\n".join(out) + ("\n" if lines and not lines[-1].endswith("\n") else ""))
    needs_hg = sorted(site for site in demoted_to_cys
                      if "HG" not in cysteines[site])
    if needs_hg:
        from mdclaw.structure.protonation import (
            _apply_protonation_states_with_modeller,
        )

        protonation = _apply_protonation_states_with_modeller(
            path,
            [{"chain": chain, "resnum": str(resnum), "icode": icode,
              "state": "CYS"}
             for chain, resnum, icode in needs_hg],
            ph=ph,
        )
        if not protonation["success"]:
            raise RuntimeError(
                "Could not rebuild HG on CYX-demoted CYS residue(s): "
                + "; ".join(protonation["errors"])
            )
    return {
        "renamed_to_cys": renamed_to_cys,
        "renamed_to_cyx": renamed_to_cyx,
        "stripped_hg_from_cyx": stripped_hg,
        "rebuilt_hg_on_demoted_cys": len(needs_hg),
        # Leaving an endpoint unreported lets an existing CYX be demoted back
        # to CYS on the strength of a bond nobody could locate.
        "unresolved_endpoints": unresolved,
    }


# Metals whose sulfur coordination is routinely mistaken for a disulfide.
# Two cysteines ligating the same metal sit far closer than two unrelated ones:
# measured on RCSB 6W9C chain C, SG(192)-SG(224) is 3.00 A with the zinc 2.85
# and 2.57 A away from those same sulfurs.  That pair fell inside the 3.0 A
# candidate window, so distance alone bonded two ligands of one metal site to
# each other; the built system carried a real 0.2038 nm bond term and the
# sulfurs closed to 2.04 A during MD, destroying the site.
#
# The guard is physical, not documentary: it does not ask whether the deposit
# annotated a disulfide.  A missing SSBOND record is not evidence of absence --
# depositions omit them and simulations are run on unannotated disulfides -- so
# only the presence of a bridging metal rejects a pair.
#
# It is a conservative guard, not a proof.  A metal within METAL_SULFUR_ANGSTROM
# of both sulfurs suppresses the pair whether or not it is really coordinating
# them, and detection runs on the whole structure, so a metal that the chain
# selection later drops can still suppress a pair in the part that is kept.  It
# withholds an automatic bond; it does not assert that no bond exists.
DISULFIDE_METAL_ELEMENTS = frozenset({
    "ZN", "FE", "CU", "NI", "CO", "MN", "CD", "HG", "PT", "AU", "AG", "MO", "W",
})

# Longest metal-S separation that still counts as coordination.  Zn-S is 2.3 A
# and Hg-S 2.4 A, but deposited sites are not that tidy: in 6W9C the same Cys4
# zinc measures 2.19/2.53/3.21 A in chain A and 2.48/2.85/2.57 A in chain C, so
# a 3.0 A limit left chain A's pair looking like a disulfide while chain C's was
# rejected.  3.5 A covers the distortion.  It cannot mistake a real disulfide
# for a metal site by itself: bonded sulfurs sit 2.03 A apart, while every
# metal-bridged pair measured here is 2.9-3.0 A.
METAL_SULFUR_ANGSTROM = 3.5


def close_sulfur_pairs(sulfurs: dict, metals, cutoff: float) -> List[tuple]:
    """Cysteine sulfur pairs within ``cutoff`` A that no metal bridges.

    ``sulfurs`` maps a residue key to an ``(x, y, z)`` position in A and
    ``metals`` is an iterable of positions. Returns ``(key1, key2, distance)``
    sorted by distance. Two sulfurs this close are either a disulfide or two
    ligands of one metal (``METAL_SULFUR_ANGSTROM`` of both); the second is
    never a bond and is left out, as detection leaves it out.
    """
    metals = [tuple(float(v) for v in pos) for pos in metals or []]
    items = [(key, tuple(float(v) for v in pos)) for key, pos in sulfurs.items()]

    def dist(a, b):
        return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5

    found = []
    for i, (key1, pos1) in enumerate(items):
        for key2, pos2 in items[i + 1:]:
            if abs(pos1[0] - pos2[0]) > cutoff:
                continue
            distance = dist(pos1, pos2)
            if distance > cutoff:
                continue
            if any(dist(m, pos1) <= METAL_SULFUR_ANGSTROM and dist(m, pos2) <= METAL_SULFUR_ANGSTROM
                   for m in metals):
                continue
            found.append((key1, key2, round(distance, 2)))
    return sorted(found, key=lambda item: item[2])


def _pair_key(pair: dict) -> frozenset:
    """A disulfide identified by its two ends, unordered.

    The insertion code is part of the end: without it, A270 and A270A read as
    the same cysteine, and the "one sulfur cannot hold two bonds" check would
    reject a legitimate pair or accept an impossible one.
    """
    def end(entry: dict) -> tuple:
        icode = entry.get("icode")
        return (entry["chain"], entry.get("source_label_asym_id"), entry["resnum"],
                None if icode is None else str(icode).strip())

    return frozenset({end(pair["cys1"]), end(pair["cys2"])})


def _bridging_metal(pos1, pos2, metal_atoms) -> Optional[tuple]:
    """The metal coordinating both sulfurs, as (name, d1, d2), or None."""
    best = None
    for name, pos in metal_atoms:
        d1, d2 = pos.dist(pos1), pos.dist(pos2)
        if d1 <= METAL_SULFUR_ANGSTROM and d2 <= METAL_SULFUR_ANGSTROM:
            if best is None or max(d1, d2) < max(best[1], best[2]):
                best = (name, round(d1, 2), round(d2, 2))
    return best


def _enforce_one_disulfide_per_cysteine(pairs: List[dict]) -> List[dict]:
    """A sulfur holds one disulfide, so a residue may appear in one pair.

    Distance alone does not respect that.  6W9C's three copies put Cys270 of
    chain A within 3 A of Cys270 of chain B (2.84) and of chain C (3.00), which
    offers A270 two bonds at once.  Records from the deposit outrank
    distance-only candidates, and among equals the shorter bond wins.
    """
    def rank(pair: dict) -> tuple:
        recorded = 0 if "ssbond" in str(pair.get("source") or "") else 1
        distance = pair.get("distance_angstrom")
        return (recorded, distance if distance is not None else float("inf"))

    claimed: set = set()
    keep: set = set()
    for pair in sorted(pairs, key=rank):
        ends = _pair_key(pair)
        if ends & claimed:
            logger.warning(
                "Dropping disulfide candidate %s-%s (%s A): a cysteine cannot "
                "hold two disulfides and a closer or recorded pair claims it",
                pair["cys1"]["resnum"], pair["cys2"]["resnum"],
                pair.get("distance_angstrom"),
            )
            continue
        claimed |= ends
        keep.add(ends)
    return [pair for pair in pairs if _pair_key(pair) in keep]


def _merge_disulfide_pairs(
    ssbond_pairs: List[dict],
    distance_pairs: List[dict],
    select_chains: Optional[List[str]] = None,
) -> List[dict]:
    """Merge explicit SSBOND records with distance-based candidates.

    Dedupes on the unordered pair of ``(chain, resnum)``. When the same
    pair appears in both sources, the SSBOND entry wins but its
    ``source`` is updated to ``"pdb_ssbond+distance"`` and the measured
    ``distance_angstrom`` from the distance-based result is preferred
    (since the SSBOND column value may be absent for non-1555 symmetry).

    When ``select_chains`` is given, pairs are filtered to those where
    BOTH residues' chains are selected — pairs that span dropped chains
    cannot exist in the merged PDB downstream.
    """
    _key = _pair_key

    # An empty selection selects nothing; only None means "every chain".
    selected = set(select_chains) if select_chains is not None else None

    def _passes_chain_filter(pair: dict) -> bool:
        if selected is None:
            return True
        return (
            pair["cys1"]["chain"] in selected
            and pair["cys2"]["chain"] in selected
        )

    merged: Dict[frozenset, dict] = {}
    for pair in ssbond_pairs:
        if not _passes_chain_filter(pair):
            continue
        merged[_key(pair)] = dict(pair)  # shallow copy

    for pair in distance_pairs:
        if not _passes_chain_filter(pair):
            continue
        k = _key(pair)
        if k in merged:
            existing = merged[k]
            existing["source"] = "pdb_ssbond+distance"
            if pair.get("distance_angstrom") is not None:
                existing["distance_angstrom"] = pair["distance_angstrom"]
                existing["geometry"] = pair.get("geometry") or disulfide_geometry(
                    pair["distance_angstrom"])
        else:
            merged[k] = dict(pair)

    return _enforce_one_disulfide_per_cysteine(list(merged.values()))


# =============================================================================
# Read-only disulfide detection (SSBOND/_struct_conn records + S-S distances)
# =============================================================================


def _detect_disulfide_candidates(structure_path: Path, *, metal_labels=None, protein_labels=None) -> list[dict]:
    """Detect potential disulfide bonds by measuring CYS-CYS S-S distances.

    This is a read-only analysis that doesn't modify the structure.
    """
    candidates = []

    try:
        st, _ = read_source_structure(Path(structure_path))

        model = st[0]

        # Metal atoms first: a pair of sulfurs ligating one of these is a metal
        # site, not a disulfide, however close the two sulfurs happen to be.
        metal_atoms = []
        for chain in model:
            for res in chain:
                if metal_labels is not None and res.subchain not in metal_labels:
                    continue
                for atom in res:
                    element = (atom.element.name or "").strip().upper()
                    if element in DISULFIDE_METAL_ELEMENTS and atom.altloc in solute_altlocs(res):
                        metal_atoms.append((f"{res.name}{res.seqid.num}", atom.pos))

        # Find all CYS residues with SG atoms
        cys_residues = []
        for chain in model:
            for res in chain:
                if protein_labels is not None and res.subchain not in protein_labels:
                    continue
                if res.name in ("CYS", "CYX"):
                    sg_atom = _selected_atom(res, "SG")
                    if sg_atom:
                        cys_residues.append({
                            "chain": chain.name,
                            "source_label_asym_id": res.subchain,
                            "resnum": res.seqid.num,
                            # Without it, two cysteines sharing a number become
                            # indistinguishable downstream and the pair cannot
                            # be resolved back to the sulfurs it was measured on.
                            "icode": (res.seqid.icode or "").strip(),
                            "resname": res.name,
                            "sg_pos": sg_atom.pos,
                        })

        # Check all pairs for S-S distance
        for i, cys1 in enumerate(cys_residues):
            for cys2 in cys_residues[i + 1:]:
                # Calculate S-S distance
                dx = cys1["sg_pos"].x - cys2["sg_pos"].x
                dy = cys1["sg_pos"].y - cys2["sg_pos"].y
                dz = cys1["sg_pos"].z - cys2["sg_pos"].z
                distance = (dx * dx + dy * dy + dz * dz) ** 0.5

                # Typical S-S distance is ~2.03Å, consider up to 3.0Å as candidates
                if distance < 3.0:
                    bridging = _bridging_metal(
                        cys1["sg_pos"], cys2["sg_pos"], metal_atoms
                    )
                    if bridging is not None:
                        logger.info(
                            "Not a disulfide: %s%s-%s%s are %.2f A apart but both "
                            "coordinate %s (%.2f and %.2f A)",
                            cys1["resname"], cys1["resnum"],
                            cys2["resname"], cys2["resnum"], distance,
                            bridging[0], bridging[1], bridging[2],
                        )
                        continue
                    confidence = "high" if distance < 2.5 else "medium"
                    geometry = disulfide_geometry(distance)
                    if geometry == "overlap":
                        logger.warning(
                            "Disulfide %s%s-%s%s: SG-SG %.2f A is shorter than an "
                            "S-S bond (deposit overlap); it is formed and will relax "
                            "at minimization",
                            cys1["resname"], cys1["resnum"],
                            cys2["resname"], cys2["resnum"], distance,
                        )
                    candidates.append({
                        "cys1": {
                            "chain": cys1["chain"],
                            "source_label_asym_id": cys1["source_label_asym_id"],
                            "resnum": cys1["resnum"],
                            "icode": cys1.get("icode", ""),
                            "resname": cys1["resname"],
                        },
                        "cys2": {
                            "chain": cys2["chain"],
                            "source_label_asym_id": cys2["source_label_asym_id"],
                            "resnum": cys2["resnum"],
                            "icode": cys2.get("icode", ""),
                            "resname": cys2["resname"],
                        },
                        "distance_angstrom": round(distance, 2),
                        "geometry": geometry,
                        "confidence": confidence,
                        "recommendation": "form_bond" if confidence == "high" else "review",
                        "source": "distance",
                    })
    except Exception as e:
        logger.warning(f"Error detecting disulfide candidates: {e}")

    return candidates


def _parse_ssbond_records(structure_path: Path, *, protein_labels=None) -> list[dict]:
    """Parse explicit disulfide bond records from PDB SSBOND or mmCIF _struct_conn.

    Uses gemmi's unified ``Structure.connections`` which exposes both PDB
    SSBOND lines and mmCIF ``_struct_conn`` entries with
    ``conn_type_id="disulf"``. The returned entries use the same schema as
    ``_detect_disulfide_candidates`` so the two sources can be merged
    downstream, with the additional field ``source="pdb_ssbond"``.

    The ``distance_angstrom`` is recomputed from the actual SG atom
    coordinates — the SSBOND ``Length`` column (74-78) is optional and
    only meaningful when both symmetry operators are 1555, so the
    measured value is preferred.
    """
    try:
        import gemmi
    except ImportError:
        return []

    out: list[dict] = []
    try:
        st, _ = read_source_structure(Path(structure_path))

        if len(st) == 0:
            return []
        model = st[0]

        def _sites(addr):
            chain = model.find_chain(addr.chain_name)
            if chain is None:
                return []
            return [res for res in chain if res.seqid == addr.res_id.seqid and res.name == addr.res_id.name]

        for conn in st.connections:
            if conn.type != gemmi.ConnectionType.Disulf:
                continue
            p1, p2 = conn.partner1, conn.partner2
            entry = {
                "cys1": {
                    "chain": p1.chain_name,
                    "resnum": p1.res_id.seqid.num,
                    "icode": (p1.res_id.seqid.icode or "").strip(),
                    "resname": p1.res_id.name,
                },
                "cys2": {
                    "chain": p2.chain_name,
                    "resnum": p2.res_id.seqid.num,
                    "icode": (p2.res_id.seqid.icode or "").strip(),
                    "resname": p2.res_id.name,
                },
                "distance_angstrom": None,
                "confidence": "high",
                "recommendation": "form_bond",
                "source": "pdb_ssbond",
            }

            # An author-only record cannot identify a specific assembly
            # copy. Use the per-copy sulfur distances for those endpoints.
            sites = [_sites(p1), _sites(p2)]
            if any(len(matches) > 1 for matches in sites):
                continue
            if protein_labels is not None and any(
                    matches and matches[0].subchain not in protein_labels for matches in sites):
                continue
            for key, matches in zip(("cys1", "cys2"), sites):
                if matches:
                    entry[key]["source_label_asym_id"] = matches[0].subchain
            a1, a2 = (_selected_atom(matches[0], addr.atom_name or "SG") if matches else None
                      for matches, addr in zip(sites, (p1, p2)))
            if a1 is not None and a2 is not None:
                dx = a1.pos.x - a2.pos.x
                dy = a1.pos.y - a2.pos.y
                dz = a1.pos.z - a2.pos.z
                entry["distance_angstrom"] = round((dx * dx + dy * dy + dz * dz) ** 0.5, 2)

            out.append(entry)
    except Exception as e:
        logger.warning(f"Error parsing SSBOND records: {e}")

    return out


# =============================================================================
# Known Ligand SMILES Dictionary (for template matching)
# =============================================================================
# These SMILES are from PDB Chemical Component Dictionary (CCD)
# Used as fallback when CCD API is unavailable
