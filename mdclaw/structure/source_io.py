"""Shared format detection and coordinate input for source consumers."""

import re
from pathlib import Path

from mdclaw.chemistry_constants import bare_ion_template_request


def source_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".cif", ".mmcif"}:
        return "cif"
    if suffix in {".pdb", ".ent"}:
        return "pdb"
    return suffix.lstrip(".") or "unknown"


def distinguish_source_partitions(structure) -> None:
    """Assign a distinct label to every chain part before grouping by author.

    Gemmi identifies polymers within each chain. Concatenating a second copy
    after an ion can turn each of its residues into a separate ligand. Two
    adjacent copies can instead collapse into one polymer. Classify the
    original TER parts first, then disambiguate repeated Gemmi labels while
    preserving every explicit label already in use.
    """
    structure.setup_entities()
    changed = False
    for model in structure:
        reserved = {span.subchain_id() for span in model.subchains()}
        seen = set()
        for span in model.subchains():
            label = span.subchain_id()
            if label not in seen:
                seen.add(label)
                continue
            index = 2
            while f"{label}_{index}" in reserved:
                index += 1
            distinct = f"{label}_{index}"
            reserved.add(distinct)
            for residue in span:
                residue.subchain = distinct
            changed = True
    if changed:
        structure.setup_entities()


def read_source_structure(path: Path, *, preserve_partitions: bool = False, index_rows: bool = False):
    """Return a structure and its optional CIF block for sequence and charge lookup.

    Build residues within TER and label partitions first. Gemmi can merge
    equal author residue IDs into a single residue if it sees the author
    chain first. Use index_rows to keep the one-based CIF row as the atom
    serial for transformations that must recover the original fields.
    """
    import gemmi

    from mdclaw.structure.crystal_waters import read_source_pdb

    if source_format(path) == "cif":
        block = gemmi.cif.read(str(path))[0]
        structure = read_source_cif(block, index_rows=index_rows)
    else:
        block = None
        structure = read_source_pdb(path, split_chain_on_ter=True)
    if not preserve_partitions:
        distinguish_source_partitions(structure)
        structure.merge_chain_parts()
    return structure, block


def _cif_charge_fields(block) -> tuple[dict[int, str], dict[int, str]]:
    """Return charge edits and validation flags by one-based source row.

    Gemmi stores charge in a signed byte. A declared +258 can therefore
    become +2, and +256 looks unspecified. The PDB intermediate accepts
    only one digit and a sign. Check that domain before either conversion.
    """
    import gemmi

    charges = block.find_values("_atom_site.pdbx_formal_charge")
    edits, flags = {}, {}
    for row, field in enumerate(charges, 1):
        if field in {"?", "."}:
            continue
        # Parse the mmCIF integer syntax, including quotes and leading zeros,
        # without first narrowing large integers to the library's byte field.
        match = re.fullmatch(r"([+-]?)0*([0-9])", gemmi.cif.as_string(field))
        if not match:
            flags[row] = "!"
            edits[row] = "?"
            continue
        charge = str(int(match[1] + match[2]))
        if field != charge:
            edits[row] = charge
        if charge == "0":
            flags[row] = "0"
    # Candidates converted from PDB can carry malformed declarations.
    invalid = set(block.find_values("_mdclaw_invalid_charge.atom_site_id"))
    if invalid:
        ids = block.find_values("_atom_site.id")
        flags.update({i: "!" for i, atom_id in enumerate(ids, 1) if atom_id in invalid})
    return edits, flags


def _make_cif_structure(block, *, index_rows: bool):
    """Preserve charge flags on individual atoms, including across model selection."""
    import gemmi

    edits, flags = _cif_charge_fields(block)
    # Hide unrepresentable charges even for a coordinate-only projection.
    # Reject them later, only if the corresponding ions are retained.
    charges = block.find_values("_atom_site.pdbx_formal_charge")
    original_charges = {i: charges[i - 1] for i in edits}
    try:
        for i, value in edits.items():
            charges[i - 1] = value
        if not index_rows:
            structure = gemmi.make_structure_from_block(block)
            if not flags:
                return structure
        # The input can reuse atom IDs, and Gemmi may reorder sites. A
        # parallel read with row numbers gives an unambiguous assignment.
        ids = block.find_values("_atom_site.id")
        original_ids = list(ids)
        try:
            for i in range(len(ids)):
                ids[i] = str(i + 1)
            rows = gemmi.make_structure_from_block(block)
        finally:
            for i, value in enumerate(original_ids):
                ids[i] = value
    finally:
        for i, value in original_charges.items():
            charges[i - 1] = value
    if index_rows:
        structure = rows
        if not flags:
            return structure
    for model, row_model in zip(structure, rows, strict=True):
        for site, row in zip(model.all(), row_model.all(), strict=True):
            if row.atom.serial in flags:
                site.atom.flag = flags[row.atom.serial]
    return structure


def read_source_cif(block, *, index_rows: bool = False):
    """Partition by both chain IDs so Gemmi cannot pool distinct label sites."""
    import gemmi

    # Keep the original block available for sequence tables and charge lookup.
    authors = block.find_values("_atom_site.auth_asym_id")
    labels = block.find_values("_atom_site.label_asym_id")
    original = list(authors)
    chains = {}
    for row, (author, label) in enumerate(zip(authors, labels)):
        key = (gemmi.cif.as_string(author), gemmi.cif.as_string(label))
        if key not in chains:
            chains[key] = str(len(chains))
        authors[row] = chains[key]
    try:
        structure = _make_cif_structure(block, index_rows=index_rows)
    finally:
        for row, author in enumerate(original):
            authors[row] = author
    if chains:
        names = {name: author or label for (author, label), name in chains.items()}
        for model in structure:
            for chain in model:
                chain.name = names[chain.name]
    return structure


def distinguish_component_sites(chains: list[dict]) -> None:
    """Disambiguate only colliding author IDs with the inspected site label."""
    from collections import Counter

    sites = [chain for chain in chains if chain.get("unique_id")]
    counts = Counter(chain["unique_id"] for chain in sites)
    for chain in sites:
        if counts[chain["unique_id"]] > 1:
            chain["unique_id"] += f"@{chain['chain_id']}"


def is_ion_site(residue) -> bool:
    """Multiple positions of one monatomic ion remain one site for validation."""
    # Some aliases also name molecules (e.g. CO2). Resolve the template
    # only after checking that the entire residue represents a single atom.
    return len({atom.name for atom in residue}) == 1 and bare_ion_template_request(residue.name) is not None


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
