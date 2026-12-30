"""Shared format detection and coordinate input for source consumers."""

from pathlib import Path

from mdclaw.chemistry_constants import is_standard_bare_ion_resname


def source_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".cif", ".mmcif"}:
        return "cif"
    if suffix in {".pdb", ".ent"}:
        return "pdb"
    return suffix.lstrip(".") or "unknown"


def read_source_structure(path: Path, *, preserve_partitions: bool = False):
    """Return a structure and its optional CIF block for sequence and charge lookup.

    Build residues within TER and label partitions first. Gemmi can merge
    equal author residue IDs into a single residue if it sees the author
    chain first. Joining already parsed chain parts keeps the sites intact.
    """
    import gemmi

    from mdclaw.structure.crystal_waters import read_source_cif, read_source_pdb

    if source_format(path) == "cif":
        block = gemmi.cif.read(str(path))[0]
        structure = read_source_cif(block)
    else:
        block = None
        structure = read_source_pdb(path, split_chain_on_ter=True)
    if not preserve_partitions:
        structure.merge_chain_parts()
    return structure, block


def distinguish_ion_sites(chains: list[dict]) -> None:
    """Disambiguate only colliding author IDs with the inspected site label."""
    from collections import Counter

    ions = [chain for chain in chains if chain["chain_type"] == "ion"]
    counts = Counter(chain["unique_id"] for chain in ions)
    for chain in ions:
        if counts[chain["unique_id"]] > 1:
            chain["unique_id"] += f"@{chain['chain_id']}"


def is_ion_site(residue) -> bool:
    """Multiple positions of one monatomic ion remain one site for validation."""
    return is_standard_bare_ion_resname(residue.name) and len({atom.name for atom in residue}) == 1


def ambiguous_ion_altlocs(labels: tuple[str, ...]) -> bool:
    """Alternatives at one site require distinct, nonblank position labels."""
    return len(labels) > 1 and (len(labels) != len(set(labels)) or any(not s.strip("\0 ") for s in labels))


def solute_altlocs(residue) -> tuple[str, ...]:
    """Use the same solute positions during splitting and water clash checks."""
    if not is_ion_site(residue):
        return ("\0", " ", "", "A")
    labels = tuple(atom.altloc for atom in residue)
    if ambiguous_ion_altlocs(labels):
        # Do not hide duplicate records by selecting one as a conformer.
        # The ion validator will refuse them if this component is retained.
        return labels
    best = min(residue, key=lambda atom: (-atom.occ, atom.b_iso, atom.altloc))
    return (best.altloc,)
