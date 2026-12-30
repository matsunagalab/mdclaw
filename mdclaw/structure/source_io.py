"""Shared format detection and coordinate input for source consumers."""

from pathlib import Path


def source_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".cif", ".mmcif"}:
        return "cif"
    if suffix in {".pdb", ".ent"}:
        return "pdb"
    return suffix.lstrip(".") or "unknown"


def read_source_structure(path: Path, *, preserve_partitions: bool = False):
    """Return a structure and its optional CIF block for sequence and charge lookup.

    Assembly and model transformations need individual TER and label partitions.
    Inspection and splitting use Gemmi's author-chain view of the same source.
    """
    import gemmi

    from mdclaw.structure.crystal_waters import read_source_cif, read_source_pdb

    if source_format(path) == "cif":
        block = gemmi.cif.read(str(path))[0]
        reader = read_source_cif if preserve_partitions else gemmi.make_structure_from_block
        return reader(block), block
    return read_source_pdb(path, split_chain_on_ter=preserve_partitions), None
