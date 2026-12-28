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
from typing import Optional, Dict, Any  # noqa: E402

from openmm.app import PDBFile  # noqa: E402
from mdclaw._common import (  # noqa: E402
    BaseToolWrapper,
)
from mdclaw.structure.pdb_utils import _load_pdb_with_variant_bonds  # noqa: E402
from mdclaw.chemistry_constants import (  # noqa: E402
    AMBER_NONDEFAULT_PROTONATION_VARIANT_BASES,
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


def _extract_histidine_states(pdb_file: Path) -> dict:
    """Extract histidine protonation states from PDB file.

    Parses the PDB file to identify HID, HIE, and HIP residues assigned
    by pdb2pqr/propka.

    Args:
        pdb_file: Path to PDB file with protonation assigned

    Returns:
        Dict mapping residue identifier to protonation state
        e.g., {"A:126": "HIE", "A:134": "HID", "B:172": "HIP"}
    """
    his_states = {}
    try:
        with open(pdb_file) as f:
            for line in f:
                if line.startswith(("ATOM", "HETATM")):
                    resname = line[17:20].strip()
                    if resname in ("HID", "HIE", "HIP"):
                        chain = line[21].strip() or "A"
                        resnum = line[22:26].strip()
                        key = f"{chain}:{resnum}"
                        if key not in his_states:
                            his_states[key] = resname
    except Exception as e:
        logger.warning(f"Could not extract histidine states: {e}")
    return his_states


# Non-default protonation states pdb2pqr/propka can assign at the requested pH.
# Histidine is handled separately by ``_extract_histidine_states``: every HIS
# carries one of HID/HIE/HIP, so reporting it says which tautomer was chosen.
# These names instead appear only when a residue was moved off its default
# charge state, which is the thing worth confirming before solvation.
# These are also the variants the topology path round-trips through CCD names
# for Pablo. TYM and ARN are deliberately absent because ff19SB has no template
# for either.


_PRESERVABLE_INPUT_PROTONATION_BASES = {
    # These are genuine titration/tautomer choices encoded by the input.  CYX
    # is owned by the disulfide contract and CYM by metal-site detection (or an
    # explicit caller override), so neither is silently promoted here.  That
    # separation matters when ``standard`` is requested: a deposited ASH may
    # be reset to ASP without breaking a real S-S bond or reprotonating a
    # detected zinc-binding thiolate.
    "ASH": "ASP",
    "GLH": "GLU",
    "LYN": "LYS",
    "HID": "HIS",
    "HIE": "HIS",
    "HIP": "HIS",
    "HSD": "HIS",
    "HSE": "HIS",
    "HSP": "HIS",
}


def _extract_input_protonation_state_overrides(structure_file: Path) -> list[dict]:
    """Read input titration states eligible for optional preservation.

    Structural CYX/CYM are deliberately absent; preparation reconstructs them
    from the disulfide and metal-site contracts instead of trusting a residue
    name as a protonation decision.
    """
    import gemmi

    structure = gemmi.read_structure(str(structure_file))
    if len(structure) == 0:
        return []

    states: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for chain in structure[0]:
        chain_id = str(chain.name).strip() or "A"
        for residue in chain:
            state = str(residue.name).strip().upper()
            default = _PRESERVABLE_INPUT_PROTONATION_BASES.get(state)
            if default is None:
                continue
            resnum = str(residue.seqid.num)
            icode = str(residue.seqid.icode or "").strip()
            key = (chain_id, resnum, icode)
            if key in seen:
                continue
            seen.add(key)
            states.append({
                "chain": chain_id,
                "resnum": resnum,
                "icode": icode,
                "state": state,
                "default_state": default,
                "source": "user_override",
                "override_origin": "input_structure",
                "input_state_preserved": True,
            })
    return states


def _merge_input_protonation_state_overrides(
    input_states: list[dict],
    explicit_states: list[dict],
) -> list[dict]:
    """Promote input states while letting explicit caller choices win by site."""
    def _key(entry: dict) -> tuple[str, str, str]:
        return (
            str(entry.get("chain") or ""),
            str(entry.get("resnum") or ""),
            str(entry.get("icode") or ""),
        )

    explicit_keys = {_key(entry) for entry in explicit_states}
    return [
        entry for entry in input_states
        if _key(entry) not in explicit_keys
    ] + list(explicit_states)


def _merge_protonation_states(detected: list, requested: list) -> list:
    """Combine what was read back from the structure with what the caller asked for.

    A residue the caller named explicitly is reported once, as
    ``source="user_override"``, even when it also shows up in the structure --
    the caller already made that decision and does not need to confirm it
    again. Everything else keeps ``source="auto_detected"``.
    """
    def _key(entry: dict) -> tuple:
        return (
            entry.get("chain"),
            str(entry.get("resnum")),
            entry.get("icode", "") or "",
        )

    merged: list = []
    requested_keys = set()
    for entry in requested or []:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        item.setdefault("source", "user_override")
        requested_keys.add(_key(item))
        merged.append(item)
    for entry in detected or []:
        if isinstance(entry, dict) and _key(entry) not in requested_keys:
            merged.append(entry)
    return merged


def _extract_non_default_protonation_states(pdb_file: Path) -> list:
    """Report residues pdb2pqr/propka moved off their default charge state.

    ``_extract_histidine_states`` covers the HIS tautomers. This covers the
    rest: ASH, GLH, LYN, CYM. They are chemically legitimate at the
    requested pH, but they change the net charge and not every force-field
    bundle has a template for them, so they belong in ``confirmation_needed``
    rather than only in the coordinates.

    Args:
        pdb_file: Path to the PDB file with protonation assigned.

    Returns:
        List of dicts, one per residue, each with ``residue`` (``chain:resnum``),
        ``state`` (the assigned name), and ``default`` (the name it replaced),
        ordered by first appearance.
    """
    states: list = []
    seen: set = set()
    try:
        with open(pdb_file) as f:
            for line in f:
                if not line.startswith(("ATOM", "HETATM")):
                    continue
                resname = line[17:20].strip()
                default = AMBER_NONDEFAULT_PROTONATION_VARIANT_BASES.get(resname)
                if default is None:
                    continue
                chain = line[21].strip() or "A"
                resnum = line[22:26].strip()
                icode = line[26].strip()
                key = (chain, resnum, icode)
                if key in seen:
                    continue
                seen.add(key)
                states.append({
                    "chain": chain,
                    "resnum": resnum,
                    "icode": icode,
                    "state": resname,
                    "default_state": default,
                    "source": "auto_detected",
                })
    except Exception as e:
        logger.warning(f"Could not extract non-default protonation states: {e}")
    return states


def _apply_histidine_states(pdb_file: Path, histidine_states: dict) -> None:
    """Apply user-specified histidine protonation states to a PDB file.

    Renames HIS/HID/HIE/HIP residues to the user-specified state.
    Modifies the file in place.

    Args:
        pdb_file: Path to PDB file to modify
        histidine_states: Dict mapping "chain:resnum" to state ("HID", "HIE", "HIP")
                         e.g., {"A:126": "HIE", "A:152": "HID"}
    """
    if not histidine_states:
        return

    try:
        with open(pdb_file) as f:
            lines = f.readlines()

        modified_lines = []
        for line in lines:
            if line.startswith(("ATOM", "HETATM")):
                resname = line[17:20].strip()
                if resname in ("HIS", "HID", "HIE", "HIP"):
                    chain = line[21].strip() or "A"
                    resnum = line[22:26].strip()
                    key = f"{chain}:{resnum}"
                    if key in histidine_states:
                        new_state = histidine_states[key]
                        # Replace residue name (columns 18-20, 1-indexed)
                        line = line[:17] + f"{new_state:>3}" + line[20:]
            modified_lines.append(line)

        with open(pdb_file, 'w') as f:
            f.writelines(modified_lines)

        logger.info(f"Applied {len(histidine_states)} histidine state(s) to {pdb_file}")
    except Exception as e:
        logger.warning(f"Could not apply histidine states: {e}")


_PROTONATION_STATE_ALIASES = {
    "HSD": "HID",
    "HSE": "HIE",
    "HSP": "HIP",
}


_PROTONATION_STATE_SPECS: Dict[str, Dict[str, Any]] = {
    "ASP": {
        "base": "ASP",
        "modeller_variant": "ASP",
        "input_names": {"ASP", "ASH"},
        "present": set(),
        "absent": {"HD2"},
    },
    "ASH": {
        "base": "ASP",
        "modeller_variant": "ASH",
        "input_names": {"ASP", "ASH"},
        "present": {"HD2"},
        "absent": set(),
    },
    "GLU": {
        "base": "GLU",
        "modeller_variant": "GLU",
        "input_names": {"GLU", "GLH"},
        "present": set(),
        "absent": {"HE2"},
    },
    "GLH": {
        "base": "GLU",
        "modeller_variant": "GLH",
        "input_names": {"GLU", "GLH"},
        "present": {"HE2"},
        "absent": set(),
    },
    "HID": {
        "base": "HIS",
        "modeller_variant": "HID",
        "input_names": {"HIS", "HID", "HIE", "HIP", "HSD", "HSE", "HSP"},
        "present": {"HD1"},
        "absent": {"HE2"},
    },
    "HIE": {
        "base": "HIS",
        "modeller_variant": "HIE",
        "input_names": {"HIS", "HID", "HIE", "HIP", "HSD", "HSE", "HSP"},
        "present": {"HE2"},
        "absent": {"HD1"},
    },
    "HIP": {
        "base": "HIS",
        "modeller_variant": "HIP",
        "input_names": {"HIS", "HID", "HIE", "HIP", "HSD", "HSE", "HSP"},
        "present": {"HD1", "HE2"},
        "absent": set(),
    },
    "LYS": {
        "base": "LYS",
        "modeller_variant": "LYS",
        "input_names": {"LYS", "LYN"},
        "present": {"HZ3"},
        "absent": set(),
    },
    "LYN": {
        "base": "LYS",
        "modeller_variant": "LYN",
        "input_names": {"LYS", "LYN"},
        "present": set(),
        "absent": {"HZ3"},
    },
    "ARG": {
        # The only arginine ff14SB/ff19SB carry. Accepted so a caller that
        # names every titratable residue ("A:52": "ARG"; 5ZKB and 6GT3 in
        # campaign v2) is not refused for the one residue that has no choice.
        "base": "ARG",
        "modeller_variant": "ARG",
        "input_names": {"ARG"},
        "present": set(),
        "absent": set(),
    },
    "CYS": {
        "base": "CYS",
        "modeller_variant": "CYS",
        "input_names": {"CYS", "CYM", "CYX"},
        "present": {"HG"},
        "absent": set(),
    },
    "CYX": {
        "base": "CYS",
        "modeller_variant": "CYX",
        "input_names": {"CYS", "CYM", "CYX"},
        "present": set(),
        "absent": {"HG"},
    },
    # OpenMM's hydrogen-definition variant for a deprotonated cysteine and
    # disulfide cysteine is the same no-HG pattern (CYX). Amber's force-field
    # template distinguishes the thiolate as CYM, so we stamp CYM after H
    # rebuilding while asking Modeller for the CYX hydrogen pattern.
    "CYM": {
        "base": "CYS",
        "modeller_variant": "CYX",
        "input_names": {"CYS", "CYM", "CYX"},
        "present": set(),
        "absent": {"HG"},
    },
}


def _parse_protonation_site_key(key: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in str(key).split(":")]
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(
            "Protonation site keys must be '<chain>:<resnum>' or "
            "'<chain>:<resnum>:<icode>'"
        )
    return parts[0], parts[1], parts[2] if len(parts) == 3 else ""


def _canonical_protonation_state(state: Any) -> str:
    canonical = _PROTONATION_STATE_ALIASES.get(str(state).strip().upper(), str(state).strip().upper())
    if canonical not in _PROTONATION_STATE_SPECS:
        supported = ", ".join(sorted(_PROTONATION_STATE_SPECS))
        raise ValueError(f"Unsupported protonation state {state!r}. Supported states: {supported}")
    return canonical


def _normalize_protonation_state_overrides(
    protonation_states: Optional[Dict[str, Any]] = None,
    histidine_states: Optional[dict[str, str]] = None,
) -> list[dict[str, str]]:
    """Normalize user-specified site protonation overrides.

    Supported inputs:
    - [{"chain": "A", "resnum": 57, "state": "HIP"}, ...]
    - {"A:57": "HIP", "A:25": "ASH"}
    - legacy histidine_states={"A:57": "HIP"}
    """
    records: list[dict[str, str]] = []

    def add_record(chain: Any, resnum: Any, state: Any, icode: Any = "") -> None:
        if chain is None or str(chain).strip() == "":
            raise ValueError("Protonation state records require a non-empty 'chain'")
        if resnum is None or str(resnum).strip() == "":
            raise ValueError("Protonation state records require a non-empty 'resnum'")
        records.append({
            "chain": str(chain).strip(),
            "resnum": str(resnum).strip(),
            "icode": str(icode or "").strip(),
            "state": _canonical_protonation_state(state),
        })

    if isinstance(protonation_states, dict):
        for key, state in protonation_states.items():
            chain, resnum, icode = _parse_protonation_site_key(str(key))
            add_record(chain, resnum, state, icode)
    elif isinstance(protonation_states, list):
        for entry in protonation_states:
            if not isinstance(entry, dict):
                raise ValueError("Each protonation state entry must be a dict")
            if entry and not ({"chain", "resnum", "residue_number"} & set(entry)):
                # A list of one-site mappings, [{"A:7": "CYS"}, ...] -- the dict
                # form split into pieces (016_antibody_1ay7, campaign v2, was
                # refused with "records require a non-empty 'chain'").
                for key, state in entry.items():
                    chain, resnum, icode = _parse_protonation_site_key(str(key))
                    add_record(chain, resnum, state, icode)
                continue
            add_record(
                entry.get("chain"),
                entry.get("resnum", entry.get("residue_number")),
                entry.get("state", entry.get("protonation_state")),
                entry.get("icode", entry.get("insertion_code", "")),
            )
    elif protonation_states is not None:
        raise ValueError("protonation_states must be a dict, list of dicts, or None")

    if histidine_states:
        for key, state in histidine_states.items():
            chain, resnum, icode = _parse_protonation_site_key(str(key))
            add_record(chain, resnum, state, icode)

    deduped: dict[tuple[str, str, str], dict[str, str]] = {}
    for record in records:
        key = (record["chain"], record["resnum"], record["icode"])
        prior = deduped.get(key)
        if prior and prior["state"] != record["state"]:
            raise ValueError(
                f"Conflicting protonation states for {record['chain']}:{record['resnum']}"
                f"{(':' + record['icode']) if record['icode'] else ''}: "
                f"{prior['state']} vs {record['state']}"
            )
        deduped[key] = record
    return list(deduped.values())


def _residue_names_by_key(pdb_file) -> Dict[tuple, str]:
    """``(chain, resnum, icode) -> residue name``, from the file's own columns.

    The columns are taken raw, not stripped, because that is how
    ``restore_resnames_by_residue_key`` in ``pdb_utils`` spells the same key and
    one file should not have two spellings of a residue.  Four columns of name,
    because Amber writes four-character residue names and OpenMM reads them.
    """
    names: Dict[tuple, str] = {}
    with open(pdb_file) as handle:
        for line in handle:
            if line.startswith(("ATOM  ", "HETATM")) and len(line) >= 27:
                names.setdefault((line[21], line[22:26], line[26]),
                                 line[17:21].strip().upper())
    return names


def _name_on_disk(names: Dict[tuple, str], residue) -> str:
    """The residue's name in the file, or what the reader made of it.

    Falling back is a last resort and not a safe one -- the reader's name is
    exactly what cannot be trusted here -- so the key is built the way the file
    writes it, right-justified in four columns, rather than from the stripped
    values that would miss a zero-padded or hybrid-36 residue number.
    """
    number = str(residue.id).strip()
    icode = str(getattr(residue, "insertionCode", "") or "")
    key = (str(residue.chain.id)[:1] or " ", f"{number:>4}"[:4], icode[:1] or " ")
    return names.get(key, str(residue.name).strip().upper())


def _atoms_match(spec: Dict[str, Any], atom_names: set) -> bool:
    """Whether a residue already carries the hydrogen pattern a state asks for."""
    return (set(spec["present"]) <= atom_names
            and not set(spec["absent"]) & atom_names)


def _apply_protonation_states_with_modeller(
    pdb_file: Path,
    protonation_states: list[dict[str, str]],
    ph: float = 7.4,
    rebuild_residues: Optional[list[dict]] = None,
) -> dict:
    """Rebuild user-specified residue protonation states with OpenMM Modeller.

    ``rebuild_residues`` names residues whose side-chain hydrogens were taken
    off (a side chain put back on its deposited position). They keep the state
    they have unless ``protonation_states`` names them too.

    The input PDB is modified in place.  Residue names are canonicalized only
    transiently so ``Modeller.addHydrogens(variants=...)`` can apply the
    desired hydrogen pattern, then stamped back to the Amber variant name.
    """
    result: dict[str, Any] = {
        "success": False,
        "applied_states": [],
        "histidine_states": {},
        "errors": [],
        "warnings": [],
    }
    if not protonation_states and not rebuild_residues:
        result["success"] = True
        return result

    try:
        from openmm.app import Modeller
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"OpenMM Modeller is required for protonation states: {exc}")
        return result

    try:
        # Not a plain PDBFile: LYN and CYM arrive from pdb2pqr with no bonds at
        # all, and addHydrogens cannot see which hydrogens an unbonded residue
        # already carries -- it adds a second complete set. Measured on 9UT9
        # apo, overriding a pdb2pqr LYN back to LYS came back with every
        # hydrogen but HZ1 duplicated.
        pdb = _load_pdb_with_variant_bonds(pdb_file)
        modeller = Modeller(pdb.topology, pdb.positions)
        residues = list(modeller.topology.residues())

        # The name on disk, because PDBFile's reader normalises some variants
        # back onto their parent: an ASH loads as an ASP, HD2 and all, and every
        # histidine loads as HIS. Measured against the reader: ASH->ASP,
        # GLH->GLU, CYX->CYS and HID/HIE/HIP->HIS are renamed, while LYN and CYM
        # come through untouched. Asking for the parent state of a residue
        # pdb2pqr had protonated therefore compared ASP against ASP, reported
        # already_in_requested_state and success, and left the file alone --
        # measured on 5ZK8, where "A:69 -> ASP" silently did nothing.
        #
        # Read with the same key the resname restore downstream uses, raw
        # columns and all, so one file has one spelling of a residue key. Keys
        # stripped or renumbered do not survive: PDBFile re-encodes a hybrid-36
        # residue number, so "A000" comes back as "10000" and a stripped key
        # misses -- which here would mean falling back to the normalised name
        # and restoring the very bug this guards.
        on_disk = _residue_names_by_key(pdb_file)

        residue_by_site: dict[tuple[str, str, str], Any] = {}
        for residue in residues:
            site = (
                str(residue.chain.id).strip(),
                str(residue.id).strip(),
                str(getattr(residue, "insertionCode", "") or "").strip(),
            )
            residue_by_site[site] = residue

        rebuild_sites = {
            (str(item["chain"]).strip(), str(item["resnum"]).strip(),
             str(item.get("icode") or "").strip())
            for item in rebuild_residues or []
        }
        named = {(str(record["chain"]).strip()[:1], record["resnum"], record.get("icode", ""))
                 for record in protonation_states}
        protonation_states = list(protonation_states)
        for site in sorted(rebuild_sites):
            residue = residue_by_site.get(site)
            state = _name_on_disk(on_disk, residue) if residue is not None else None
            if state in _PROTONATION_STATE_SPECS and (site[0][:1], *site[1:]) not in named:
                protonation_states.append(
                    {"chain": site[0], "resnum": site[1], "icode": site[2], "state": state,
                     "source": "auto_detected"})

        variants: list[Optional[str]] = [None] * len(residues)
        matched: dict[int, dict[str, str]] = {}

        for record in protonation_states:
            # The chain name may not survive the split: PDB's chain column is one
            # character wide, so a multi-letter author chain (7QVK's "BBB")
            # reaches this file as "B" while the record still says "BBB". An
            # exact lookup then misses and fails the whole chain on
            # "target not found", which is how metal-derived states would break
            # every such structure.
            site = (record["chain"], record["resnum"], record.get("icode", ""))
            residue = residue_by_site.get(site)
            if residue is None and len(str(record["chain"]).strip()) > 1:
                residue = residue_by_site.get(
                    (str(record["chain"]).strip()[:1], record["resnum"],
                     record.get("icode", "")))
            if residue is None:
                # Saying only what was missing leaves the caller guessing which
                # of the several chain-ID spaces in play this argument uses -
                # the deposit's label ids, its auth ids, or the ids preparation
                # assigns. Name the chains that do exist, and the residues on
                # the chain if it was found but the number was not.
                wanted_chain = str(record["chain"]).strip()
                chains_present = sorted({site[0] for site in residue_by_site})
                if wanted_chain in chains_present:
                    numbers = sorted(
                        (site[1] for site in residue_by_site if site[0] == wanted_chain),
                        key=lambda n: (len(str(n)), str(n)))
                    detail = (f"chain {wanted_chain} has residues "
                              f"{numbers[0]}..{numbers[-1]}" if numbers else
                              f"chain {wanted_chain} is empty")
                else:
                    detail = (f"this structure is addressed by chain(s) "
                              f"{', '.join(chains_present) or '(none)'}")
                result["errors"].append(
                    f"Protonation target not found: {record['chain']}:{record['resnum']}"
                    f"{(':' + record.get('icode', '')) if record.get('icode') else ''}"
                    f"; {detail}. To put every titratable side chain in its "
                    f"fixed (standard) state, prefer protonation_method='no-prediction' over "
                    f"naming residues."
                )
                continue
            state = record["state"]
            spec = _PROTONATION_STATE_SPECS[state]
            current_name = _name_on_disk(on_disk, residue)
            atom_names = {str(atom.name).strip().upper()
                          for atom in residue.atoms()}
            if current_name not in spec["input_names"]:
                result["errors"].append(
                    f"State {state} is incompatible with residue {current_name} at "
                    f"{record['chain']}:{record['resnum']}; expected one of "
                    f"{sorted(spec['input_names'])}"
                )
                continue

            # Asking for the state a residue already holds must be a no-op.
            # It was not: renaming CYM to its base CYS and handing that to
            # ``addHydrogens`` with the CYM variant re-added the whole set,
            # taking the residue from 10 atoms to 14 with H, HA, HB2 and HB3
            # duplicated.  Nothing downstream noticed, because the validation
            # below compares sets of names.
            # Both, because either alone is wrong. The name alone calls an ASH
            # that carries no HD2 -- one written by a tool that did not add
            # hydrogens -- already an ASH, and skipping leaves it with the
            # deprotonated hydrogen set under a protonated name, which nothing
            # downstream validates. The atoms alone cannot tell CYX from CYM:
            # their signatures are identical, and a metal-ligating cysteine
            # arriving as CYX would never be stamped.
            stripped = (str(residue.chain.id).strip(), str(residue.id).strip(),
                        str(getattr(residue, "insertionCode", "") or "").strip()) in rebuild_sites
            if current_name == state and _atoms_match(spec, atom_names) and not stripped:
                result["applied_states"].append({
                    "chain": record["chain"],
                    "resnum": record["resnum"],
                    "icode": record.get("icode", ""),
                    "state": state,
                    "modeller_variant": "",
                    "already_in_requested_state": True,
                })
                if state in {"HID", "HIE", "HIP"}:
                    key = f"{record['chain']}:{record['resnum']}"
                    if record.get("icode"):
                        key += f":{record['icode']}"
                    result["histidine_states"][key] = state
                continue

            residue.name = spec["base"]
            variants[residue.index] = spec["modeller_variant"]
            matched[residue.index] = record

        if result["errors"]:
            return result

        actual_variants = modeller.addHydrogens(pH=ph, variants=variants)
        rebuilt_residues = list(modeller.topology.residues())

        for residue_index, record in matched.items():
            state = record["state"]
            residue = rebuilt_residues[residue_index]
            residue.name = state
            names = [atom.name for atom in residue.atoms()]
            atoms = set(names)
            spec = _PROTONATION_STATE_SPECS[state]
            missing = sorted(spec["present"] - atoms)
            forbidden = sorted(spec["absent"] & atoms)
            # Count, do not just intersect: a set cannot see an atom added
            # twice, so a residue that came back with four duplicated
            # hydrogens passed this check with success=True and no errors.
            duplicated = sorted({name for name in names if names.count(name) > 1})
            if missing or forbidden or duplicated:
                result["errors"].append(
                    f"Protonation validation failed for {record['chain']}:{record['resnum']} "
                    f"as {state}: missing={missing}, forbidden_present={forbidden}, "
                    f"duplicated={duplicated}"
                )
                continue
            applied = {
                "chain": record["chain"],
                "resnum": record["resnum"],
                "icode": record.get("icode", ""),
                "state": state,
                "modeller_variant": str(actual_variants[residue_index] or ""),
            }
            for key in (
                "default_state",
                "source",
                "override_origin",
                "input_state_preserved",
            ):
                if key in record:
                    applied[key] = record[key]
            result["applied_states"].append(applied)
            if state in {"HID", "HIE", "HIP"}:
                key = f"{record['chain']}:{record['resnum']}"
                if record.get("icode"):
                    key += f":{record['icode']}"
                result["histidine_states"][key] = state

        if result["errors"]:
            return result

        tmp_file = pdb_file.with_suffix(pdb_file.suffix + ".protonation.tmp")
        with tmp_file.open("w") as fh:
            PDBFile.writeFile(modeller.topology, modeller.positions, fh, keepIds=True)
        # PDBFile's loader normalized EVERY residue's Amber/PTM name on load
        # (line ~328); only the user-targeted residues were renamed back above.
        # Residues that pdb2pqr/propka had already named (e.g. a His tautomer
        # HID/HIE not in the user's list) would otherwise be silently lost ->
        # restore them from the input by residue key, excluding the targeted
        # residues whose names legitimately changed. pdb_file still holds the
        # original (the replace happens below).
        from mdclaw.structure.pdb_utils import restore_resnames_by_residue_key
        exclude_keys = {
            (
                str(record["chain"]).strip()[:1] or " ",
                f"{str(record['resnum']).strip():>4}"[:4],
                (str(record.get("icode") or "").strip() or " ")[:1],
            )
            for record in matched.values()
        }
        _restored = restore_resnames_by_residue_key(
            tmp_file.read_text(), str(pdb_file), exclude_keys=exclude_keys
        )
        if _restored is not None:
            tmp_file.write_text(_restored)
        variant_names = set(_PROTONATION_STATE_SPECS)
        normalized_lines = []
        for line in tmp_file.read_text().splitlines(keepends=True):
            if line.startswith("HETATM") and line[17:20].strip().upper() in variant_names:
                line = "ATOM  " + line[6:]
            normalized_lines.append(line)
        tmp_file.write_text("".join(normalized_lines))
        tmp_file.replace(pdb_file)
        result["success"] = True
        return result
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"OpenMM Modeller protonation rebuild failed: {type(exc).__name__}: {exc}")
        return result


# AMINO_ACIDS, AMBER_PROTEIN_RESIDUES, and WATER_NAMES are imported from
# mdclaw.chemistry_constants at the top of this module.
