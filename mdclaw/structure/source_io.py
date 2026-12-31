"""Shared format detection and coordinate input for source consumers."""

import math
import re
from pathlib import Path

from mdclaw.chemistry_constants import (
    BARE_ION_CHARGES, ION_ELEMENTS, PROTEIN_RESNAMES, bare_ion_template_request, ion_element_symbol,
    pdb_formal_charge, standard_bare_ion_name, water_resnames,
)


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


def read_source_structure(path: Path, *, preserve_partitions: bool = False, index_rows: bool = False,
                          preserve_ion_positions: bool = False, pdb_rows=None, ion_altloc_groups=None):
    """Return a structure and its optional CIF block for sequence and charge lookup.

    Build residues within TER and label partitions first. Gemmi can merge
    equal author residue IDs into a single residue if it sees the author
    chain first. Use index_rows to keep the one-based CIF row as the atom
    serial for transformations that must recover the original fields.
    Source conversion preserves alternatives. All physical consumers use
    the same ion positions before identifying components and contacts.
    """
    import gemmi

    from mdclaw.structure.crystal_waters import read_source_pdb

    if source_format(path) == "cif":
        block = gemmi.cif.read(str(path))[0]
        structure = read_source_cif(block, index_rows=index_rows, preserve_ion_positions=preserve_ion_positions)
    else:
        block = None
        structure = read_source_pdb(path, split_chain_on_ter=True, preserve_ion_positions=preserve_ion_positions,
                                    pdb_rows=pdb_rows)
    if not preserve_partitions:
        distinguish_source_partitions(structure)
        if ion_altloc_groups is not None and len(structure):
            # PDB components can acquire separate labels for mutually
            # exclusive ions. Record their relationship before merging TER
            # parts, but defer refusal until prep knows what it will keep.
            for chain in structure[0]:
                for indices in _ion_position_groups(chain):
                    if len(indices) > 1:
                        ion_altloc_groups.append([
                            {"chain_id": chain[i].subchain, "resname": chain[i].name,
                             "author_chain": chain.name, "residue_id": str(chain[i].seqid)}
                            for i in indices
                        ])
        structure.merge_chain_parts()
    return structure, block


def read_indexed_source(path: Path, *, preserve_ion_positions: bool = False):
    """Keep original quality columns keyed by one-based row, even after symmetry copies."""
    pdb_rows = []
    structure, block = read_source_structure(
        path, preserve_partitions=True, index_rows=True,
        preserve_ion_positions=preserve_ion_positions, pdb_rows=pdb_rows)
    if block is not None:
        columns = (block.find_values("_atom_site.occupancy"), block.find_values("_atom_site.B_iso_or_equiv"))
    else:
        columns = ([row[0] for row in pdb_rows], [row[1] for row in pdb_rows])
        for model in structure:
            for site in model.all():
                flag = pdb_rows[site.atom.serial - 1][2]
                if flag == "0" or (flag == "!" and is_ion_site(site.residue)):
                    site.atom.flag = flag
    return structure, block, columns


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


def _make_cif_structure(block, *, index_rows: bool, preserve_ion_positions: bool):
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
            if not flags and (preserve_ion_positions or not any(
                len(res) and res[0].altloc.strip("\0 ") and is_ion_site(res)
                for model in structure for chain in model for res in chain
            )):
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
    if flags:
        for model, row_model in zip(structure, rows, strict=True):
            for site, row in zip(model.all(), row_model.all(), strict=True):
                if row.atom.serial in flags:
                    site.atom.flag = flags[row.atom.serial]
    if not preserve_ion_positions:
        _select_cif_ion_positions(structure, rows, block)
    return structure


def read_source_cif(block, *, index_rows: bool = False, preserve_ion_positions: bool = False):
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
        structure = _make_cif_structure(block, index_rows=index_rows, preserve_ion_positions=preserve_ion_positions)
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
    if bare_ion_template_request(residue.name) is None or not len(residue):
        return False
    # A single atom may have different names on different positions.
    # Multiple atoms on one position still form a multi-atom residue.
    return (len({atom.name for atom in residue}) == 1
            or not ambiguous_ion_altlocs(tuple(atom.altloc for atom in residue)))


def ambiguous_ion_altlocs(labels: tuple[str, ...]) -> bool:
    """Alternatives at one site require distinct, nonblank position labels."""
    return len(labels) > 1 and (len(labels) != len(set(labels)) or any(not s.strip("\0 ") for s in labels))


def cif_quality_value(column, row: int) -> float | None:
    """Read the deposited number, without inventing a value for unknown quality."""
    import gemmi

    if not column:
        return None
    # CIF permits a parenthesized standard uncertainty after the number.
    value = gemmi.cif.as_string(column[row - 1]).partition("(")[0]
    if not value:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def position_quality(occ: float | None, b: float | None) -> tuple[float, float]:
    """Known positive occupancy wins. At equal occupancy prefer measured, lower B."""
    return (-occ if occ is not None else 0.0, b if b is not None else math.inf)


def _conflicting_ion_records(residue) -> bool:
    """A positional choice cannot decide an atom's element or oxidation state."""
    expected = BARE_ION_CHARGES.get(bare_ion_template_request(residue.name))
    return (len({atom.element.name for atom in residue}) > 1
            or any(atom.flag in {"!", "0"} or atom.charge not in (0, expected) for atom in residue))


def pdb_ion_element(line: str) -> str:
    """For a monatomic ion, a missing element can be supplied by its atom name."""
    declared = line[76:78].strip().capitalize()
    if declared:
        return declared
    name = bare_ion_template_request(line[12:16])
    return ion_element_symbol(name) if name else ""


# A converted PDB must stand alone when copied to a source bundle. Preserve
# only measurements that do not fit the PDB's two decimal places. Bind each
# correction to the exported serial, site, altloc and *written* field, so a
# later edit to a field takes precedence over its old correction.
PDB_QUALITY_PREFIX = "REMARK 999 MDCLAW Q "


def _quality_corrections(lines):
    corrections = {}
    for line in lines:
        if line.startswith(PDB_QUALITY_PREFIX):
            payload = line[len(PDB_QUALITY_PREFIX):]
            corrections[payload[:28]] = payload[28:].strip()
    return corrections


def _pdb_quality(line, corrections):
    def field(kind, raw):
        key = line[6:27] + kind + raw
        value = corrections.get(key, raw).strip()
        try:
            number = float(value)
        except ValueError:
            # PDB predictions can have short or shifted numeric fields.
            # Neither a blank nor an unparseable measurement is a real zero.
            return "?"
        return str(number) if math.isfinite(number) else "?"

    return field("O", line[54:60]), field("B", line[60:66])


def pdb_charge_flag(line):
    """Flag an explicit zero or invalid declaration that Gemmi would lose."""
    try:
        return "0" if pdb_formal_charge(line[78:80]) == 0 else ""
    except ValueError:
        return "!"


def _row_serial(row):
    """Encode a temporary row ID in Gemmi's five-column hybrid-36 serial."""
    if row < 100000:
        return f"{row:5d}"
    value = row - 100000 + 10 * 36**4
    result = ""
    while value:
        value, digit = divmod(value, 36)
        result = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"[digit] + result
    if len(result) > 5:
        raise ValueError("Too many PDB records to index. Use mmCIF input.")
    return result


def index_pdb_rows(lines, rows):
    """Index before parsing. Gemmi groups repeated sites and can reorder records."""
    corrections = _quality_corrections(lines)
    for i, line in enumerate(lines):
        if line.startswith(("ATOM  ", "HETATM")):
            rows.append((*_pdb_quality(line, corrections), pdb_charge_flag(line)))
            lines[i] = line[:6] + _row_serial(len(rows)) + line[11:]


def pdb_residue_name(line: str) -> str:
    """Resolve the column shared by a fourth residue letter and a two-letter chain.

    Gemmi writes a right-justified three-letter name next to the chain.
    Keep genuine extensions (TIP3, POPC, etc.) intact.
    """
    short, extended = line[17:20].strip(), line[17:21].strip()
    if short == extended or extended.upper() in water_resnames():
        return extended
    if line[17:18] == " " or bare_ion_template_request(short) or short.upper() in water_resnames():
        return short
    return extended


def pdb_monatomic_sites(lines: list[str]):
    """Associate labelled records by site *before* interpreting ion chemistry.

    Solvent and solute numbering can overlap. Only labelled single-atom
    blocks can compete across residue names. Blank independent residues
    stay separate, and duplicate records in a block reach validation.
    """
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    groups = {}
    boundary = 0
    start = 0
    for block in _pdb_residue_blocks(lines):
        line = lines[block[0]]
        labels = tuple(lines[i][16:17] for i in block)
        if len(block) > 1 and len({lines[i][12:16].strip() for i in block}) != 1:
            # A name can vary across positions. Two atom names within
            # one conformer, however, describe a multi-atom residue.
            if ambiguous_ion_altlocs(labels):
                continue
        if not all(label.strip() for label in labels):
            yield block
            continue
        for i in range(start, block[0]):
            if lines[i].startswith(("TER", "MODEL ", "ENDMDL")):
                boundary = i + 1
        start = block[-1] + 1
        name = pdb_residue_name(line)
        if name.upper() in water_resnames() or name in PROTEIN_RESNAMES:
            continue
        chain = line[20:22] if name == line[17:20].strip() else line[21:22]
        key = (boundary, chain.strip(), line[22:26].strip(), line[26:27])
        groups.setdefault(key, []).extend(block)
    yield from groups.values()


def pdb_ion_identity(line: str, *, custom_xml: bool = False):
    """Return an unambiguous (element, charge) or leave the record for validation."""
    name = pdb_residue_name(line)
    canonical = standard_bare_ion_name(name)
    element = line[76:78].strip().capitalize()
    try:
        charge = pdb_formal_charge(line[78:80])
    except ValueError:
        return None
    if canonical:
        symbol, expected = ion_element_symbol(canonical), BARE_ION_CHARGES[canonical]
        if pdb_ion_element(line) in ("", symbol) and charge in (None, expected):
            return symbol, expected
    elif not bare_ion_template_request(name) and element and charge and (custom_xml or element in ION_ELEMENTS):
        return element, charge
    return None


def _pdb_position_quality(line, corrections):
    occ, b = _pdb_quality(line, corrections)
    return (*position_quality(float(occ) if occ != "?" else None, float(b) if b != "?" else None), line[16])


def select_pdb_ion_positions(lines: list[str], *, clear_altloc: bool = True, custom_xml: bool = False) -> bool:
    """Keep one position per ion, leaving ambiguous input visible to validation."""
    if not any(line.startswith(("ATOM  ", "HETATM")) and line[16:17].strip() for line in lines):
        return False
    corrections = _quality_corrections(lines)
    changed = False
    for block in pdb_monatomic_sites(lines):
        labels = tuple(lines[i][16:17] for i in block)
        if ambiguous_ion_altlocs(labels) or not any(label.strip() for label in labels):
            continue
        identities = {pdb_ion_identity(lines[i], custom_xml=custom_xml) for i in block}
        if len(identities) != 1 or None in identities:
            continue
        best = min(block, key=lambda i: _pdb_position_quality(lines[i], corrections))
        for i in block:
            if i != best:
                lines[i] = ""
            elif clear_altloc:
                line = lines[i][:16] + " " + lines[i][17:]
                # Without the element columns OpenMM can read CU as carbon.
                if not line[76:78].strip() and (symbol := pdb_ion_element(line)):
                    body = line.rstrip("\r\n")
                    line = f"{body[:76]:<76}{symbol.upper():>2}{body[78:]}{line[len(body):]}"
                lines[i] = line
        changed = True
    return changed


def select_pdb_water_positions(lines: list[str]) -> bool:
    """Choose a whole water conformer by oxygen quality before loading a box.

    Keep atoms shared by all conformers. Never choose an independent set
    of highest-occupancy hydrogens from other positions of the water.
    """
    from mdclaw.structure.crystal_waters import is_water_block
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    if not any(line.startswith(("ATOM  ", "HETATM")) and line[16:17].strip() for line in lines):
        return False
    corrections = _quality_corrections(lines)
    changed = False
    for block in _pdb_residue_blocks(lines):
        labelled = [i for i in block if lines[i][16:17].strip()]
        if not labelled or not is_water_block(lines, block):
            continue
        oxygens = [i for i in labelled if (lines[i][76:78].strip()
                   or lines[i][12:16].strip().lstrip("0123456789")[:1]).upper() == "O"]
        best = min(oxygens or labelled, key=lambda i: _pdb_position_quality(lines[i], corrections))
        label = lines[best][16]
        for i in labelled:
            row = lines[i]
            lines[i] = row[:16] + " " + row[17:] if row[16] == label else ""
        changed = True
    return changed


def _ion_position_groups(chain):
    """Group only labelled ion records inside a TER part or CIF label partition."""
    sites = {}
    for i, residue in enumerate(chain):
        if len(residue) and residue[0].altloc.strip("\0 ") and is_ion_site(residue):
            if all(atom.altloc.strip("\0 ") for atom in residue):
                sites.setdefault((residue.seqid.num, residue.seqid.icode), []).append(i)
    return sites.values()


def _select_cif_ion_positions(structure, rows, block) -> None:
    """Rank alternate positions before Gemmi's rounded occupancies enter prep."""
    occupancy = block.find_values("_atom_site.occupancy")
    b_iso = block.find_values("_atom_site.B_iso_or_equiv")
    for model, row_model in zip(structure, rows, strict=True):
        for chain, row_chain in zip(model, row_model, strict=True):
            remove = []
            for indices in _ion_position_groups(chain):
                positions = [(i, j) for i in indices for j in range(len(chain[i]))]
                if len(positions) < 2:
                    continue
                labels = tuple(chain[i][j].altloc for i, j in positions)
                if ambiguous_ion_altlocs(labels) or any(_conflicting_ion_records(chain[i]) for i in indices):
                    continue
                names = {standard_bare_ion_name(chain[i].name) for i in indices}
                if None in names:
                    continue
                identities = {(ion_element_symbol(n), BARE_ION_CHARGES[n]) for n in names}
                if len(identities) != 1:
                    continue  # Leave conflicting records visible to prep.
                (symbol, _), = identities
                if any(chain[i][j].element.name != symbol for i, j in positions):
                    continue

                def quality(position):
                    i, j = position
                    atom = row_chain[i][j]
                    return (*position_quality(cif_quality_value(occupancy, atom.serial),
                                              cif_quality_value(b_iso, atom.serial)), atom.altloc)

                best = min(positions, key=quality)
                remove.extend(pos for pos in positions if pos != best)
            # With index_rows=True, row_chain is chain itself.
            for i, j in sorted(remove, reverse=True):
                del chain[i][j]
                if not len(chain[i]):
                    del chain[i]


def solute_altlocs(residue) -> tuple[str, ...]:
    """Use the same solute positions during splitting and water clash checks."""
    if not is_ion_site(residue):
        return ("\0", " ", "", "A")
    labels = tuple(atom.altloc for atom in residue)
    if ambiguous_ion_altlocs(labels) or _conflicting_ion_records(residue):
        # Do not hide duplicate records by selecting one as a conformer.
        # The ion validator will refuse them if this component is retained.
        return labels
    best = min(residue, key=lambda atom: (*position_quality(atom.occ, atom.b_iso), atom.altloc))
    return (best.altloc,)
