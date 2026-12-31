"""Side-chain packing backend adapter.

The public workflow uses HPacker for mutation-sidechain reconstruction and
surrogate candidate side-chain packing.  This module isolates HPacker's API and
keeps PDB normalization/validation close to the backend boundary.
"""

from __future__ import annotations

import importlib
import math
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from mdclaw._common import tail_for_agent
from mdclaw.chemistry_constants import INSPECTED_PROTEIN_RESNAMES, PHOSPHO_RESNAMES


AA_ONE_TO_THREE = {
    "A": "ALA",
    "C": "CYS",
    "D": "ASP",
    "E": "GLU",
    "F": "PHE",
    "G": "GLY",
    "H": "HIS",
    "I": "ILE",
    "K": "LYS",
    "L": "LEU",
    "M": "MET",
    "N": "ASN",
    "P": "PRO",
    "Q": "GLN",
    "R": "ARG",
    "S": "SER",
    "T": "THR",
    "V": "VAL",
    "W": "TRP",
    "Y": "TYR",
}
AA_THREE_TO_ONE = {v: k for k, v in AA_ONE_TO_THREE.items()}
PROTEIN_VARIANT_TO_STANDARD = {
    "HID": "HIS",
    "HIE": "HIS",
    "HIP": "HIS",
    "HSD": "HIS",
    "HSE": "HIS",
    "HSP": "HIS",
    "CYX": "CYS",
    "CYM": "CYS",
    "ASH": "ASP",
    "GLH": "GLU",
    "LYN": "LYS",
}
PROTEIN_RESNAME_TO_ONE = dict(AA_THREE_TO_ONE)
PROTEIN_RESNAME_TO_ONE.update(
    {variant: AA_THREE_TO_ONE[standard] for variant, standard in PROTEIN_VARIANT_TO_STANDARD.items()}
)
STANDARD_AA = set(PROTEIN_RESNAME_TO_ONE)
# ACE/NME are peptide terminal caps, not free heterogens. HPacker cannot model
# them, but they must stay bonded to their chain through hydrogen rebuilding.
TERMINAL_CAP_RESNAMES = frozenset({"ACE", "NME"})


class HPackerUnavailableError(RuntimeError):
    """Raised when HPacker cannot be imported."""


class HPackerExecutionError(RuntimeError):
    """Raised when HPacker fails or emits invalid output."""


@dataclass(frozen=True)
class ProteinResidue:
    chain: str
    resseq: int
    icode: str
    resname: str
    index: int

    @property
    def hpacker_id(self) -> tuple[str, int, str]:
        return (self.chain or " ", self.resseq, self.icode or " ")

    @property
    def one_letter(self) -> str:
        return PROTEIN_RESNAME_TO_ONE.get(self.resname, "X")


@dataclass
class HPackerRunResult:
    success: bool
    output_path: str | None = None
    mutation_specs: list[str] = field(default_factory=list)
    mutation_map: dict[str, str] = field(default_factory=dict)
    repack_radius_angstrom: float | None = None
    refinement_iterations: int = 5
    hpacker_version: str = "unknown"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    code: str | None = None
    mutation_ids: tuple[tuple[str, int, str], ...] = ()


def _load_hpacker_class():
    try:
        module = importlib.import_module("hpacker")
    except ImportError as exc:
        raise HPackerUnavailableError(
            "HPacker is not installed. Install the project environment with "
            "hpacker and e3nn==0.5.0."
        ) from exc
    try:
        return module.HPacker, getattr(module, "__version__", "unknown")
    except AttributeError as exc:
        raise HPackerUnavailableError("hpacker.HPacker is not available") from exc


def _is_pdb_atom(line: str) -> bool:
    return line.startswith(("ATOM  ", "HETATM"))


def _is_standard_protein_atom(line: str) -> bool:
    if not line.startswith("ATOM  "):
        return False
    return line[17:20].strip().upper() in STANDARD_AA


def _is_terminal_cap_atom(line: str) -> bool:
    """True for ACE/NME cap atoms, written as ATOM or HETATM.

    ``prepare_complex --cap-termini`` emits caps as HETATM records. They are
    part of the peptide, so the HPacker path must keep them attached to their
    chain instead of treating them as free heterogens.
    """
    if not _is_pdb_atom(line):
        return False
    return line[17:20].strip().upper() in TERMINAL_CAP_RESNAMES


def _is_protein_or_cap_atom(line: str) -> bool:
    return _is_standard_protein_atom(line) or _is_terminal_cap_atom(line)


def _canonical_hpacker_resname(resname: str) -> str:
    return PROTEIN_VARIANT_TO_STANDARD.get(resname.upper(), resname.upper())


def _parse_resseq(line: str) -> int | None:
    try:
        return int(line[22:26].strip())
    except ValueError:
        return None


def _line_hpacker_id(line: str) -> tuple[str, int, str] | None:
    if not _is_standard_protein_atom(line):
        return None
    return _line_residue_key(line)


def _line_residue_key(line: str) -> tuple[str, int, str] | None:
    """Residue key for a standard protein *or* terminal-cap atom line."""
    if not _is_protein_or_cap_atom(line):
        return None
    resseq = _parse_resseq(line)
    if resseq is None:
        return None
    return (line[21].strip() or " ", resseq, line[26].strip() or " ")


def _residues_from_lines(
    lines: Iterable[str],
    *,
    predicate,
) -> list[ProteinResidue]:
    residues: list[ProteinResidue] = []
    seen: set[tuple[str, int, str, str]] = set()
    for line in lines:
        if not predicate(line):
            continue
        resseq = _parse_resseq(line)
        if resseq is None:
            continue
        chain = line[21].strip()
        icode = line[26].strip()
        resname = line[17:20].strip().upper()
        key = (chain, resseq, icode, resname)
        if key in seen:
            continue
        seen.add(key)
        residues.append(
            ProteinResidue(
                chain=chain,
                resseq=resseq,
                icode=icode,
                resname=resname,
                index=len(residues),
            )
        )
    return residues


def _protein_residues_from_lines(lines: Iterable[str]) -> list[ProteinResidue]:
    return _residues_from_lines(lines, predicate=_is_standard_protein_atom)


def _protein_and_cap_residues_from_lines(lines: Iterable[str]) -> list[ProteinResidue]:
    return _residues_from_lines(lines, predicate=_is_protein_or_cap_atom)


def read_protein_residues(pdb_file: str | Path) -> list[ProteinResidue]:
    return _protein_residues_from_lines(Path(pdb_file).read_text().splitlines())


def read_protein_and_cap_residues(pdb_file: str | Path) -> list[ProteinResidue]:
    return _protein_and_cap_residues_from_lines(Path(pdb_file).read_text().splitlines())


_MUTATION_RE = re.compile(r"^(?:(?P<chain>[^:]):)?(?P<from>[A-Z])(?P<resseq>-?\d+)(?P<icode>[A-Z]?)(?P<to>[A-Z])$")


class MutationSpecError(ValueError):
    """``parse_mutation_specs`` failure with a stable ``code``:
    ``mutation_spec_invalid`` / ``mutation_residue_not_found`` /
    ``mutation_ambiguous`` / ``mutation_wt_mismatch``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_mutation_specs(
    mutation_specs: list[str] | tuple[str, ...] | None,
    residues: list[ProteinResidue],
) -> tuple[dict[tuple[str, int, str], str], list[str]]:
    """Parse CLI mutation strings into HPacker ``res_id -> resname`` mapping."""
    if not mutation_specs:
        return {}, []
    parsed: dict[tuple[str, int, str], str] = {}
    normalized_specs: list[str] = []
    # ``--mutations`` is nargs="+", so several mutations arrive as separate
    # tokens. Agents reliably quote them into one comma-joined token instead, so
    # accept any comma/whitespace separation rather than failing on notation.
    for raw in [tok for item in mutation_specs for tok in re.split(r"[,\s]+", item)]:
        spec = raw.strip().upper()
        if not spec:
            continue
        match = _MUTATION_RE.match(spec)
        if not match:
            raise MutationSpecError(
                "mutation_spec_invalid",
                f"Invalid mutation spec '{raw}'. Use L99A or A:L99A notation "
                f"(chain-qualified). Pass several mutations as separate tokens, "
                f"e.g. --mutations L99A M102Q."
            )
        from_code = match.group("from")
        to_code = match.group("to")
        if from_code not in AA_ONE_TO_THREE or to_code not in AA_ONE_TO_THREE:
            raise MutationSpecError("mutation_spec_invalid", f"Unsupported amino-acid code in mutation spec '{raw}'")
        chain = match.group("chain")
        resseq = int(match.group("resseq"))
        icode = match.group("icode") or ""
        candidates = [
            residue for residue in residues
            if residue.resseq == resseq
            and residue.icode.upper() == icode
            and (chain is None or residue.chain.upper() == chain.upper())
        ]
        if not candidates:
            raise MutationSpecError("mutation_residue_not_found", f"Mutation target not found in input PDB: {raw}")
        if chain is None and len(candidates) > 1:
            chains = ", ".join(sorted({res.chain or "<blank>" for res in candidates}))
            raise MutationSpecError(
                "mutation_ambiguous",
                f"Mutation target '{raw}' is ambiguous across chains: {chains}. "
                "Use chain-qualified notation such as A:L99A."
            )
        residue = candidates[0]
        if residue.one_letter != from_code:
            raise MutationSpecError(
                "mutation_wt_mismatch",
                f"Mutation spec '{raw}' expects {from_code} at {residue.chain or '<blank>'}:"
                f"{residue.resseq}{residue.icode}, but input has {residue.one_letter}"
            )
        parsed[residue.hpacker_id] = AA_ONE_TO_THREE[to_code]
        normalized_specs.append(
            f"{residue.chain + ':' if residue.chain else ''}"
            f"{from_code}{residue.resseq}{residue.icode}{to_code}"
        )
    return parsed, normalized_specs


def mutation_map_from_sequence(
    sequence: str,
    residues: list[ProteinResidue],
) -> tuple[dict[tuple[str, int, str], str], list[str]]:
    """Map legacy mixed-case sequence input to HPacker mutation targets.

    The legacy convention used lowercase as "keep" and uppercase as "mutate to
    this residue".  We preserve it as input compatibility only.
    """
    compact = "".join(sequence.split())
    if len(compact) != len(residues):
        raise ValueError(
            f"sequence length ({len(compact)}) must match standard protein residue "
            f"count ({len(residues)})"
        )
    parsed: dict[tuple[str, int, str], str] = {}
    normalized_specs: list[str] = []
    for code, residue in zip(compact, residues):
        upper = code.upper()
        if upper not in AA_ONE_TO_THREE:
            raise ValueError(f"Unsupported amino-acid code in sequence: {code}")
        if code.isupper():
            parsed[residue.hpacker_id] = AA_ONE_TO_THREE[upper]
            normalized_specs.append(
                f"{residue.chain + ':' if residue.chain else ''}"
                f"{residue.one_letter}{residue.resseq}{residue.icode}{upper}"
            )
    return parsed, normalized_specs


def _write_protein_input(original_lines: list[str], output_path: Path) -> None:
    out: list[str] = []
    for line in original_lines:
        if not _is_standard_protein_atom(line):
            continue
        resname = line[17:20].strip().upper()
        canonical = _canonical_hpacker_resname(resname)
        out.append(line[:17] + f"{canonical:>3}" + line[20:])
    out.append("END")
    output_path.write_text("\n".join(out) + "\n")


def _restore_reference_resnames(
    pdb_file: Path,
    reference_residues: list[ProteinResidue],
    mutation_map: dict[tuple[str, int, str], str],
) -> None:
    """Restore Amber-style residue names before hydrogen rebuilding."""
    resnames = {residue.hpacker_id: residue.resname for residue in reference_residues}
    resnames.update(mutation_map)
    out: list[str] = []
    for line in pdb_file.read_text().splitlines():
        key = _line_hpacker_id(line)
        if key is not None and key in resnames:
            out.append(line[:17] + f"{resnames[key]:>3}" + line[20:])
        else:
            out.append(line)
    pdb_file.write_text("\n".join(out) + "\n")


def _atom_identity(line: str) -> tuple[str, int, str, str] | None:
    """Serial-independent identity of an atom line: chain/resseq/icode/name."""
    if not _is_pdb_atom(line):
        return None
    resseq = _parse_resseq(line)
    if resseq is None:
        return None
    return (
        line[21].strip() or " ",
        resseq,
        line[26].strip() or " ",
        line[12:16].strip(),
    )


def _remap_conect_lines(
    original_lines: list[str],
    emitted_atom_lines: list[str],
) -> list[str]:
    """Rebuild CONECT records against the emitted atoms' serial numbers.

    Input CONECT records reference the *input* file's serials, but the protein
    atoms are re-emitted from the hydrogen-rebuilt structure with their own
    numbering. Remapping by raw serial therefore points CONECT at unrelated
    atoms. Translate through serial-independent atom identity instead and drop
    any record whose atoms no longer exist.
    """
    referenced = {serial for line in original_lines if line.startswith("CONECT")
                  for serial in _conect_serials(line)}
    if not referenced:
        return []

    def indexed_atoms(lines):
        # Only the rebuilt peptide changes residue names. Passthrough atoms
        # retain their residue type and relative order, even for repeated
        # author numbers. They can never claim a peptide atom's bonds.
        counts = {}
        for line in lines:
            site = _atom_identity(line)
            if site is None:
                continue
            kind = None if _is_protein_or_cap_atom(line) else line[17:20].strip()
            key = (site, kind)
            ordinal = counts.get(key, 0)
            counts[key] = ordinal + 1
            yield (key, ordinal), int(line[6:11])

    identity_to_new = dict(indexed_atoms(emitted_atom_lines))
    serial_map = {}
    seen = set()
    for identity, serial in indexed_atoms(original_lines):
        if serial not in referenced:
            continue
        if serial in seen:
            raise ValueError(f"Ambiguous duplicate input atom serial {serial}. Re-prepare the PDB.")
        seen.add(serial)
        if identity in identity_to_new:
            serial_map[serial] = identity_to_new[identity]
    return _translated_conect(original_lines, serial_map)


def _conect_serials(line: str) -> list[int]:
    # Full-width PDB serials abut the previous field, including "CONECT".
    try:
        return [int(line[i:i + 5]) for i in range(6, len(line.rstrip()), 5)
                if line[i:i + 5].strip()]
    except ValueError:
        return [int(field) for field in line[6:].split()]


def _translated_conect(lines: list[str], serial_map: dict[int, int]) -> list[str]:
    """Translate surviving endpoints independently, retaining bond multiplicities."""
    out = []
    for line in lines:
        if not line.startswith("CONECT"):
            continue
        serials = _conect_serials(line)
        if not serials or serials[0] not in serial_map:
            continue
        targets = [serial_map[t] for t in serials[1:] if t in serial_map]
        if targets:
            out.append(f"CONECT{serial_map[serials[0]]:5d}" + "".join(f"{t:5d}" for t in targets))
    return out


def _residue_blocks(lines: list[str]):
    """Yield contiguous PDB residues. An empty block marks a chain break."""
    group = []
    for line in lines:
        if line.startswith("TER"):
            if group:
                yield group
                group = []
            yield []
        elif _is_pdb_atom(line):
            if group and group[0][17:27] != line[17:27]:
                yield group
                if group[0][21] != line[21]:
                    yield []
                group = []
            group.append(line)
    if group:
        yield group


def _peptide_sequence(lines: list[str], mutations: dict | None = None) -> list[list[tuple]]:
    """Include caps, PTMs, insertion codes and chain boundaries in the contract."""
    def xyz(line):
        return tuple(float(line[i:i + 8]) for i in (30, 38, 46))

    chains = []
    current = []
    previous = None
    seen_chains = set()
    seen_ids = set()
    blocks = list(_residue_blocks(lines))
    for index, group in enumerate(blocks):
        if not group:
            current = []
            previous = None
            continue
        first = group[0]
        name = first[17:20].strip()
        atoms = {line[12:16].strip(): line for line in group}
        if not _is_protein_or_cap_atom(first) and name not in PHOSPHO_RESNAMES:
            # A free amino acid can share a chain and backbone names with
            # the protein. Check both possible peptide links within this TER segment.
            unsupported = name in INSPECTED_PROTEIN_RESNAMES and name != "UNK"
            if {"N", "CA", "C"} <= atoms.keys():
                for i, own, other in ((index - 1, "N", "C"), (index + 1, "C", "N")):
                    if not 0 <= i < len(blocks) or not blocks[i]:
                        continue
                    neighbor = blocks[i]
                    if not (_is_protein_or_cap_atom(neighbor[0]) or neighbor[0][17:20].strip() in PHOSPHO_RESNAMES):
                        continue
                    partner = next((line for line in neighbor if line[12:16].strip() == other), None)
                    try:
                        if not partner or math.dist(xyz(atoms[own]), xyz(partner)) <= 2.0:
                            unsupported = True
                    except ValueError:
                        unsupported = True
            if unsupported:
                raise HPackerExecutionError(
                    f"Unsupported peptide residue {first[17:27]}. Prepare a standard residue before mutation."
                )
            continue
        identity = _atom_identity(first)
        if identity is None or identity[:3] in seen_ids or len(atoms) != len(group):
            raise HPackerExecutionError(
                f"Invalid or ambiguous peptide residue {first[17:27]}. Resolve duplicate sites before packing."
            )
        key = identity[:3]
        seen_ids.add(key)
        if not current:
            if first[21] in seen_chains:
                raise HPackerExecutionError(
                    f"Repeated peptide chain {first[21]!r}. Assign distinct chain IDs before packing."
                )
            seen_chains.add(first[21])
            chains.append(current)
        if name in PHOSPHO_RESNAMES:
            from mdclaw.structure.phosphorylation import _phospho_heavy_atoms

            missing = _phospho_heavy_atoms(name) - atoms.keys()
            if missing:
                raise HPackerExecutionError(
                    f"Incomplete phosphorylated residue {first[17:27]} (missing {', '.join(sorted(missing))}). "
                    "Re-prepare before mutation."
                )
        if previous and (name in PHOSPHO_RESNAMES or previous[0] in PHOSPHO_RESNAMES):
            try:
                distance = math.dist(xyz(previous[1]["C"]), xyz(atoms["N"]))
            except (KeyError, ValueError) as exc:
                raise HPackerExecutionError(
                    f"Missing peptide link to {first[17:27]}. Re-prepare the chain."
                ) from exc
            # Use the same broad C-N interval as the merged peptide audit.
            if not 1.0 <= distance <= 2.0:
                raise HPackerExecutionError(
                    f"Broken peptide link to {first[17:27]} ({distance:.3f} A). Re-prepare the chain."
                )
        previous = name, atoms
        current.append((key, (mutations or {}).get(key, name)))
    return chains


def _packing_proxies(lines: list[str]) -> tuple[list[str], dict]:
    """Keep modified residues in the backbone during packing and H rebuilding.

    Use unmodified parent residues as context only. The original, complete PTM
    replaces each proxy after the rebuild, including all input coordinates.
    """
    if not any(_is_pdb_atom(line) and line[17:20] in PHOSPHO_RESNAMES for line in lines):
        return lines, {}

    from mdclaw.structure.phosphorylation import _PHOSPHO_ATOMS, _PHOSPHO_TARGETS

    packing_lines = []
    originals = {}
    for line in lines:
        name = line[17:20].strip()
        if not _is_pdb_atom(line) or name not in PHOSPHO_RESNAMES:
            packing_lines.append(line)
            continue
        key = _atom_identity(line)
        if key is None:
            raise HPackerExecutionError(f"Invalid phosphorylated residue number: {line[17:27]}")
        originals.setdefault(key[:3], []).append(line)
        if key[3] in _PHOSPHO_ATOMS:
            continue
        packing_lines.append("ATOM  " + line[6:17] + _PHOSPHO_TARGETS[name]["source"] + line[20:])
    return packing_lines, originals


def _split_hpacker_and_nonprotein_lines(
    hpacker_output: Path,
    original_lines: list[str],
    phospho_groups: dict,
) -> list[str]:
    atom_lines: list[str] = []
    restored = set()
    for line in hpacker_output.read_text().splitlines():
        key = _line_residue_key(line)
        if key in phospho_groups:
            if key not in restored:
                atom_lines.extend(phospho_groups[key])
                restored.add(key)
        elif line.startswith(("ATOM  ", "TER")) or _is_terminal_cap_atom(line):
            atom_lines.append(line)
    for line in original_lines:
        if _is_pdb_atom(line) and not _is_protein_or_cap_atom(line) and line[17:20].strip() not in PHOSPHO_RESNAMES:
            atom_lines.append(line)

    # Both streams have their own numbering. Translate original CONECTs only
    # after every atom and TER has its final, unique serial.
    if len(atom_lines) > 99999:
        raise HPackerExecutionError("Edited PDB exceeds five-digit atom serials. Select fewer chains.")
    lines = [
        _normalize_atom_line(line, serial) if _is_pdb_atom(line)
        else f"{line[:6]:6}{serial:5d}{line[11:]}"
        for serial, line in enumerate(atom_lines, 1)
    ]
    lines.extend(_remap_conect_lines(original_lines, lines))
    if phospho_groups:
        from mdclaw.structure.phosphorylation import _phospho_conect

        lines.extend(_phospho_conect(lines))
    lines.append("END")
    return lines


def _infer_element(line: str) -> str:
    atom_name = line[12:16].strip()
    raw = line[76:78].strip().upper() if len(line) >= 78 else ""
    if raw == "D" and atom_name.startswith("H"):
        return "H"
    if raw:
        return raw[:2].rjust(2)
    stripped = atom_name.lstrip("0123456789").upper()
    if len(stripped) >= 2 and stripped[:2] in {"CL", "BR", "NA", "MG", "ZN", "CA", "FE", "MN", "CU", "CO", "NI", "K"}:
        return stripped[:2].title().rjust(2)
    return (stripped[:1] or " ").rjust(2)


def _normalize_atom_line(line: str, serial: int) -> str:
    padded = line.rstrip("\n")
    if len(padded) < 80:
        padded = padded.ljust(80)
    element = _infer_element(padded)
    return f"{padded[:6]}{serial:5d}{padded[11:76]}{element:>2}{padded[78:80]}"


def _renumber_pdb_lines(lines: list[str]) -> list[str]:
    """Number a complete edited stream. New atoms have blank input serials."""
    serial_map = {}
    referenced = {
        serial for line in lines if line.startswith("CONECT")
        for serial in _conect_serials(line)
    }
    out = []
    serial = 0
    for line in lines:
        if _is_pdb_atom(line) or line.startswith("TER"):
            serial += 1
            if serial > 99999:
                raise ValueError("Edited PDB exceeds five-digit atom serials. Select fewer chains.")
            if _is_pdb_atom(line) and line[6:11].strip():
                old = int(line[6:11])
                if old in serial_map and old in referenced:
                    raise ValueError(f"Ambiguous duplicate input atom serial {old}. Re-prepare the PDB.")
                serial_map[old] = serial
            line = f"{line[:6]:6}{serial:5d}{line[11:]}"
        elif line.startswith(("CONECT", "END")):
            continue
        out.append(line)
    out.extend(_translated_conect(lines, serial_map))
    out.append("END")
    return out


def _merge_caps_into_protein(
    hpacker_output: Path,
    original_lines: list[str],
    output_path: Path,
) -> None:
    """Re-attach ACE/NME caps to the HPacker heavy-atom output, in sequence order.

    HPacker only accepts standard amino acids, so caps are stripped from its
    input. They must be put back *before* hydrogen rebuilding: PDBFixer decides
    protonation from chain topology, so a capped residue whose cap is absent is
    protonated as a free charged terminus (spurious H2/H3) and can never be
    matched to a force-field template afterwards. Ordering follows the original
    input, which is the only place the caps' sequence position is recorded.
    """
    groups: dict[tuple[str, int, str], list[str]] = {}
    for line in hpacker_output.read_text().splitlines():
        key = _line_residue_key(line)
        if key is not None:
            groups.setdefault(key, []).append(line)
    cap_groups: dict[tuple[str, int, str], list[str]] = {}
    for line in original_lines:
        if not _is_terminal_cap_atom(line):
            continue
        key = _line_residue_key(line)
        if key is not None:
            cap_groups.setdefault(key, []).append(line)
    groups.update(cap_groups)

    ordered: list[str] = []
    serial = 1
    previous_chain: str | None = None
    previous_residue: ProteinResidue | None = None
    for residue in _protein_and_cap_residues_from_lines(original_lines):
        residue_lines = groups.get(residue.hpacker_id)
        if residue_lines is None:
            raise HPackerExecutionError(
                "Residue missing from HPacker output before cap merge: "
                f"{residue.chain or '<blank>'}:{residue.resseq}{residue.icode} "
                f"{residue.resname}"
            )
        if previous_chain is not None and residue.chain != previous_chain and previous_residue:
            ordered.append(_ter_line(serial, previous_residue))
            serial += 1
        ordered.extend(residue_lines)
        serial += len(residue_lines)
        previous_chain = residue.chain
        previous_residue = residue
    if previous_residue:
        ordered.append(_ter_line(serial, previous_residue))
    ordered.append("END")
    output_path.write_text("\n".join(ordered) + "\n")


def _rebuild_protein_hydrogens(
    input_pdb: Path,
    output_pdb: Path,
    *,
    reference_pdb: Path | None = None,
) -> None:
    """Rebuild protein hydrogens after HPacker's heavy-atom side-chain pass."""
    from openmm.app import PDBFile
    from pdbfixer import PDBFixer

    fixer = PDBFixer(filename=str(input_pdb))
    fixer.addMissingHydrogens(7.0)
    raw_output = output_pdb.with_name(f"{output_pdb.stem}.raw{output_pdb.suffix}")
    with raw_output.open("w") as handle:
        PDBFile.writeFile(fixer.topology, fixer.positions, handle, keepIds=True)
    _sort_protein_atoms_like_reference(raw_output, reference_pdb or input_pdb, output_pdb)


def _ter_line(serial: int, residue: ProteinResidue) -> str:
    chain = residue.chain or " "
    icode = residue.icode or " "
    return f"TER   {serial:5d}      {residue.resname:>3} {chain:1}{residue.resseq:4d}{icode:1}"


def _sort_protein_atoms_like_reference(
    rebuilt_pdb: Path,
    reference_pdb: Path,
    output_pdb: Path,
) -> None:
    """Restore reference residue order after PDBFixer hydrogen rebuilding.

    PDBFixer keeps residue IDs when asked, but can emit some residues out of
    sequence after adding hydrogens.  Downstream solvation/topology tools treat
    PDB order as chain order, so put each protein residue back in the HPacker
    reference order while preserving the rebuilt atoms within the residue.
    """
    reference_residues = read_protein_and_cap_residues(reference_pdb)
    groups: dict[tuple[str, int, str], list[str]] = {}
    preamble: list[str] = []
    for line in rebuilt_pdb.read_text().splitlines():
        if _is_protein_or_cap_atom(line):
            key = _line_residue_key(line)
            if key is None:
                continue
            groups.setdefault(key, []).append(line)
        elif line.startswith(("TER", "END")):
            continue
        else:
            preamble.append(line)

    ordered: list[str] = list(preamble)
    serial = 1
    previous_chain: str | None = None
    previous_residue: ProteinResidue | None = None
    for residue in reference_residues:
        if residue.hpacker_id not in groups:
            raise HPackerExecutionError(
                "Protein residue missing after HPacker hydrogen rebuild: "
                f"{residue.chain or '<blank>'}:{residue.resseq}{residue.icode} "
                f"{residue.resname}"
            )
        if previous_chain is not None and residue.chain != previous_chain and previous_residue:
            ordered.append(_ter_line(serial, previous_residue))
            serial += 1
        residue_lines = groups[residue.hpacker_id]
        ordered.extend(residue_lines)
        serial += len(residue_lines)
        previous_chain = residue.chain
        previous_residue = residue
    if previous_residue:
        ordered.append(_ter_line(serial, previous_residue))
    ordered.append("END")
    output_pdb.write_text("\n".join(ordered) + "\n")


def _resname_by_hpacker_id(pdb_file: Path) -> dict[tuple[str, int, str], str]:
    return {residue.hpacker_id: residue.resname for residue in read_protein_residues(pdb_file)}


def _resname_by_residue_key(pdb_file: Path) -> dict[tuple[str, int, str], str]:
    return {
        residue.hpacker_id: residue.resname
        for residue in read_protein_and_cap_residues(pdb_file)
    }


def _count_nonprotein_atoms(lines: Iterable[str]) -> int:
    return sum(
        1 for line in lines
        if not _is_terminal_cap_atom(line) and (
            line.startswith("HETATM") or (
                line.startswith("ATOM  ") and not _is_standard_protein_atom(line)
            )
        )
    )


def _validate_output(
    input_lines: list[str],
    output_path: Path,
    mutation_map: dict[tuple[str, int, str], str],
) -> list[str]:
    errors: list[str] = []
    output_lines = output_path.read_text().splitlines()
    serials: set[int] = set()
    for line in output_lines:
        if not _is_pdb_atom(line):
            continue
        try:
            serial = int(line[6:11].strip())
        except ValueError:
            errors.append(f"Invalid atom serial in output line: {line[:16].rstrip()}")
            continue
        if serial in serials:
            errors.append(f"Duplicate atom serial in HPacker output: {serial}")
        serials.add(serial)
        element = line[76:78].strip().upper() if len(line) >= 78 else ""
        atom_name = line[12:16].strip()
        if element == "D" and atom_name.startswith("H"):
            errors.append(f"Hydrogen atom {atom_name} was written with element D")
    output_resnames = _resname_by_residue_key(output_path)
    input_residue_ids = {
        residue.hpacker_id
        for residue in _protein_and_cap_residues_from_lines(input_lines)
    }
    output_residue_ids = set(output_resnames)
    missing_residue_ids = sorted(input_residue_ids - output_residue_ids)
    extra_residue_ids = sorted(output_residue_ids - input_residue_ids)
    if missing_residue_ids:
        errors.append(
            "Protein residues missing after HPacker merge: "
            + ", ".join(str(res_id) for res_id in missing_residue_ids)
        )
    if extra_residue_ids:
        errors.append(
            "Unexpected protein residues appeared after HPacker merge: "
            + ", ".join(str(res_id) for res_id in extra_residue_ids)
        )
    for res_id, expected_resname in mutation_map.items():
        if output_resnames.get(res_id) != expected_resname:
            errors.append(
                f"Mutation target {res_id} expected {expected_resname}, "
                f"found {output_resnames.get(res_id)}"
            )
    try:
        if _peptide_sequence(output_lines) != _peptide_sequence(input_lines, mutation_map):
            errors.append("Peptide sequence or chain boundaries changed during HPacker merge")
    except HPackerExecutionError as exc:
        errors.append(str(exc))
    if _count_nonprotein_atoms(input_lines) != _count_nonprotein_atoms(output_lines):
        errors.append("Non-protein atom count changed during HPacker merge")
    return errors


def run_hpacker(
    input_pdb: str | Path,
    output_pdb: str | Path,
    *,
    mutations: list[str] | tuple[str, ...] | None = None,
    sequence: str | None = None,
    seq_file: str | Path | None = None,
    reconstruct_all_sidechains: bool = False,
    repack_radius_angstrom: float = 8.0,
    refinement_iterations: int = 5,
) -> HPackerRunResult:
    """Run HPacker and write a normalized PDB file."""
    input_path = Path(input_pdb).expanduser().resolve()
    output_path = Path(output_pdb).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    original_lines = input_path.read_text().splitlines()
    try:
        _peptide_sequence(original_lines)
        packing_lines, phospho_groups = _packing_proxies(original_lines)
    except HPackerExecutionError as exc:
        return HPackerRunResult(success=False, errors=[str(exc)], code="mutation_validation_failed")
    residues = _protein_residues_from_lines(packing_lines)
    if not residues:
        return HPackerRunResult(
            success=False,
            errors=["Input PDB contains no standard protein residues for HPacker"],
            code="hpacker_no_protein_residues",
        )

    try:
        mutation_map, normalized_specs = parse_mutation_specs(mutations, residues)
        if seq_file is not None:
            if sequence is not None:
                raise ValueError("Provide only one of sequence or seq_file")
            sequence = Path(seq_file).expanduser().resolve().read_text()
        if sequence is not None:
            seq_map, seq_specs = mutation_map_from_sequence(sequence, residues)
            if mutation_map:
                raise ValueError("Provide either mutations or sequence/seq_file, not both")
            mutation_map = seq_map
            normalized_specs = seq_specs
        if mutation_map.keys() & phospho_groups.keys():
            raise ValueError("Cannot mutate a phosphorylated residue. Mutate the unmodified prep first.")
    except Exception as exc:
        return HPackerRunResult(
            success=False,
            errors=[str(exc)],
            code="mutation_spec_invalid",
        )

    try:
        hpacker_cls, hpacker_version = _load_hpacker_class()
    except HPackerUnavailableError as exc:
        return HPackerRunResult(
            success=False,
            errors=[str(exc)],
            code="hpacker_not_available",
        )

    with tempfile.TemporaryDirectory(prefix="mdclaw_hpacker_") as tmp:
        tmp_dir = Path(tmp)
        protein_input = tmp_dir / "protein_input.pdb"
        hpacker_output = tmp_dir / "hpacker_output.pdb"
        hydrogenated_output = tmp_dir / "hpacker_hydrogenated.pdb"
        capped_input = tmp_dir / "hpacker_with_caps.pdb"
        _write_protein_input(packing_lines, protein_input)
        try:
            hpacker = hpacker_cls(str(protein_input))
            hpacker.reconstruct_sidechains(
                num_refinement_iterations=refinement_iterations,
                res_id_to_resname=mutation_map or None,
                reconstruct_all_sidechains=reconstruct_all_sidechains,
                proximity_cutoff_for_refinement=repack_radius_angstrom,
            )
            hpacker.write_pdb(str(hpacker_output))
            _restore_reference_resnames(hpacker_output, residues, mutation_map)
        except Exception as exc:
            return HPackerRunResult(
                success=False,
                errors=[f"HPacker failed: {type(exc).__name__}: {tail_for_agent(exc)}"],
                code="hpacker_failed",
            )
        if not hpacker_output.exists():
            return HPackerRunResult(
                success=False,
                errors=["HPacker produced no PDB output"],
                code="hpacker_no_output",
            )
        hydrogen_input = hpacker_output
        hydrogen_reference = protein_input
        if any(_is_terminal_cap_atom(line) for line in original_lines):
            try:
                _merge_caps_into_protein(hpacker_output, packing_lines, capped_input)
            except Exception as exc:
                return HPackerRunResult(
                    success=False,
                    errors=[
                        "Re-attaching terminal caps after HPacker failed: "
                        f"{type(exc).__name__}: {tail_for_agent(exc)}"
                    ],
                    code="hpacker_terminal_cap_merge_failed",
                )
            hydrogen_input = capped_input
            hydrogen_reference = capped_input
        try:
            _rebuild_protein_hydrogens(
                hydrogen_input,
                hydrogenated_output,
                reference_pdb=hydrogen_reference,
            )
            if not reconstruct_all_sidechains:
                variant_residues = [
                    residue
                    for residue in residues
                    if residue.resname in PROTEIN_VARIANT_TO_STANDARD
                    and residue.hpacker_id not in mutation_map
                ]
                if variant_residues:
                    from mdclaw.structure.protonation import (
                        _apply_protonation_states_with_modeller,
                        _canonical_protonation_state,
                    )

                    _restore_reference_resnames(
                        hydrogenated_output, residues, mutation_map
                    )
                    # PDBFixer's writer emits inferred disulfide CONECT records,
                    # which the merge below normally discards before rebuilding
                    # the input records. Drop them before Modeller reloads this
                    # intermediate file, or the inferred bond is registered twice.
                    hydrogenated_output.write_text(
                        "\n".join(
                            line
                            for line in hydrogenated_output.read_text().splitlines()
                            if not line.startswith("CONECT")
                        )
                        + "\n"
                    )
                    protonation_result = _apply_protonation_states_with_modeller(
                        hydrogenated_output,
                        [
                            {
                                "chain": residue.chain,
                                "resnum": str(residue.resseq),
                                "icode": residue.icode,
                                "state": _canonical_protonation_state(
                                    residue.resname
                                ),
                            }
                            for residue in variant_residues
                        ],
                        ph=7.0,
                    )
                    if not protonation_result["success"]:
                        raise HPackerExecutionError(
                            "; ".join(protonation_result["errors"])
                        )
        except Exception as exc:
            return HPackerRunResult(
                success=False,
                errors=[
                    "Protein hydrogen rebuild after HPacker failed: "
                    f"{type(exc).__name__}: {tail_for_agent(exc)}"
                ],
                code="hpacker_hydrogen_rebuild_failed",
            )
        try:
            merged_lines = _split_hpacker_and_nonprotein_lines(hydrogenated_output, original_lines, phospho_groups)
        except (ValueError, HPackerExecutionError) as exc:
            return HPackerRunResult(success=False, errors=[str(exc)], code="mutation_validation_failed")
        output_path.write_text("\n".join(merged_lines) + "\n")
        # _rebuild_protein_hydrogens loads via PDBFixer, which re-normalizes the
        # Amber/PTM names (ASH->ASP, HID->HIS, ...) the earlier restore at the
        # HPacker output had fixed. Re-apply the reference+mutation_map restore on
        # the FINAL artifact so non-mutated residues keep their prepared
        # protonation names while mutated positions keep their new identity.
        _restore_reference_resnames(output_path, residues, mutation_map)

    validation_errors = _validate_output(original_lines, output_path, mutation_map)
    if validation_errors:
        return HPackerRunResult(
            success=False,
            output_path=str(output_path),
            mutation_specs=normalized_specs,
            mutation_map={str(key): value for key, value in mutation_map.items()},
            repack_radius_angstrom=repack_radius_angstrom,
            refinement_iterations=refinement_iterations,
            hpacker_version=hpacker_version,
            errors=validation_errors,
            code="mutation_validation_failed",
        )
    return HPackerRunResult(
        success=True,
        mutation_ids=tuple(mutation_map),
        output_path=str(output_path),
        mutation_specs=normalized_specs,
        mutation_map={str(key): value for key, value in mutation_map.items()},
        repack_radius_angstrom=repack_radius_angstrom,
        refinement_iterations=refinement_iterations,
        hpacker_version=hpacker_version,
    )


def run_hpacker_mutation(
    input_pdb: str | Path,
    output_pdb: str | Path,
    *,
    mutations: list[str] | tuple[str, ...] | None = None,
    sequence: str | None = None,
    seq_file: str | Path | None = None,
    repack_radius_angstrom: float = 8.0,
    refinement_iterations: int = 5,
) -> HPackerRunResult:
    return run_hpacker(
        input_pdb,
        output_pdb,
        mutations=mutations,
        sequence=sequence,
        seq_file=seq_file,
        reconstruct_all_sidechains=False,
        repack_radius_angstrom=repack_radius_angstrom,
        refinement_iterations=refinement_iterations,
    )


def run_hpacker_full_repack(
    input_pdb: str | Path,
    output_pdb: str | Path,
    *,
    refinement_iterations: int = 5,
) -> HPackerRunResult:
    return run_hpacker(
        input_pdb,
        output_pdb,
        reconstruct_all_sidechains=True,
        refinement_iterations=refinement_iterations,
    )
