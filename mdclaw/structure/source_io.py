"""Shared format detection and coordinate input for source consumers."""

import math
import re
from pathlib import Path
from typing import NamedTuple

from mdclaw.chemistry_constants import (
    BARE_ION_CHARGES, CHARMM_MONATOMIC_IONS, ION_ELEMENTS, PROTEIN_RESNAMES, bare_ion_template_request, ion_element_symbol,
    is_water_residue, pdb_formal_charge, standard_bare_ion_name, water_resnames,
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


def read_source_pdb(path: Path, *, split_chain_on_ter: bool = False, preserve_ion_positions: bool = False,
                    pdb_rows=None):
    """Give Gemmi unambiguous residue and chain columns for extended water names.

    Gemmi treats column 21 as part of a two-character chain. After parsing,
    TIP3 with a blank chain and TIP on chain 3 would be indistinguishable.
    Substitute unused three-column names only for recognized water blocks
    and restore them before inspecting chains or recording their identities.
    """
    from itertools import product
    from string import ascii_uppercase, digits

    import gemmi

    aliases = {name for name in water_resnames() if len(name) == 4}
    if pdb_rows is None and path.suffix.lower() not in (".pdb", ".ent"):
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    content = path.read_bytes()
    upper = content.upper()
    # Keep byte offsets even for files with non-ASCII comments. Select
    # before parsing to distinguish missing PDB quality fields from zero.
    lines = [line.decode("latin-1") for line in content.splitlines(keepends=True)]
    selected = not preserve_ion_positions and select_pdb_ion_positions(lines, clear_altloc=False)
    if pdb_rows is not None:
        index_pdb_rows(lines, pdb_rows)
    gathered = gather_pdb_position_sites(lines)
    has_alias = any(name.encode() in upper for name in aliases)
    if pdb_rows is None and not selected and not gathered and not has_alias:
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    used = {line[17:20] for line in lines if line.startswith(("ATOM  ", "HETATM"))}
    positions = pdb_position_sites(lines) if has_alias else ()
    blocks = (block for _, waters in positions for block in waters)
    tokens = ("".join(chars) for chars in product(digits + ascii_uppercase, repeat=3))
    replacements = {}
    for block in blocks:
        name = lines[block[0]][17:21].upper()
        if name not in aliases:
            continue
        if name not in replacements:
            token = next((t for t in tokens if t not in used), None)
            if token is None:
                raise ValueError(f"No unused three-column PDB residue name to represent water {name}.")
            replacements[name] = token
        for i in block:
            lines[i] = lines[i][:17] + replacements[name] + " " + lines[i][21:]
    if pdb_rows is None and not replacements and not selected and not gathered:
        return gemmi.read_pdb(str(path), split_chain_on_ter=split_chain_on_ter)
    structure = gemmi.read_pdb_string("".join(lines).encode("latin-1"), split_chain_on_ter=split_chain_on_ter)
    if structure.name == "string":
        structure.name = path.stem
    original = {token: name for name, token in replacements.items()}
    for model in structure:
        for chain in model:
            for residue in chain:
                if residue.name in original:
                    residue.name = original[residue.name]
    return structure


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

    if source_format(path) == "cif":
        block = gemmi.cif.read(str(path))[0]
        structure = read_source_cif(block, index_rows=index_rows, preserve_ion_positions=preserve_ion_positions)
    else:
        block = None
        structure = read_source_pdb(path, split_chain_on_ter=True, preserve_ion_positions=preserve_ion_positions,
                                    pdb_rows=pdb_rows)
    if not preserve_partitions:
        if block is not None:
            # A deposited CIF site can have both water and ion alternatives.
            # Keep them in the same chain for the conflict check, but give
            # the water a distinct component label so split cannot classify
            # the entire site as water and silently omit the ion.
            for model in structure:
                reserved = {res.subchain for chain in model for res in chain}
                for chain in model:
                    for indices in _ion_position_groups(chain, include_waters=True):
                        if len(indices) < 2 or not any(is_ion_site(chain[i]) for i in indices):
                            continue
                        for i in indices:
                            if labelled_water(chain[i]):
                                label = chain[i].subchain + "_water"
                                while label in reserved:
                                    label += "_"
                                reserved.add(label)
                                chain[i].subchain = label
        distinguish_source_partitions(structure)
        if ion_altloc_groups is not None and len(structure):
            # PDB components can acquire separate labels for mutually
            # exclusive ions. Record their relationship before merging TER
            # parts, but defer refusal until prep knows what it will keep.
            for chain in structure[0]:
                for indices in _ion_position_groups(chain, include_waters=True):
                    if len(indices) > 1 and any(is_ion_site(chain[i]) for i in indices):
                        ion_altloc_groups.append([
                            {"chain_id": chain[i].subchain, "resname": chain[i].name,
                             "water": labelled_water(chain[i]),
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
    # Keep the deposited order on the model itself. Assembly, overrides,
    # model selection and prep all inherit the same runs of alternatives.
    for model in structure:
        for chain in model:
            _restore_water_order(chain)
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

    def read_partitions():
        # Gemmi starts a new chain for every run of rows. Join repeated
        # runs within each model while the names still identify the exact
        # (author, label) pair, in both the structure and its row index.
        structure = gemmi.make_structure_from_block(block)
        structure.merge_chain_parts()
        return structure

    edits, flags = _cif_charge_fields(block)
    # Hide unrepresentable charges even for a coordinate-only projection.
    # Reject them later, only if the corresponding ions are retained.
    charges = block.find_values("_atom_site.pdbx_formal_charge")
    original_charges = {i: charges[i - 1] for i in edits}
    try:
        for i, value in edits.items():
            charges[i - 1] = value
        if not index_rows:
            structure = read_partitions()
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
            rows = read_partitions()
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


def pdb_residue_name(line: str, *, monatomic: bool = True) -> str:
    """Resolve the column shared by a fourth residue letter and a two-letter chain.

    Gemmi writes a right-justified three-letter name next to the chain.
    Keep genuine extensions (TIP3, POPC, etc.) intact.
    """
    short, extended = line[17:20].strip(), line[17:21].strip()
    if short == extended or extended.upper() in water_resnames():
        return extended
    charmm = CHARMM_MONATOMIC_IONS.get(short.upper())
    if (line[17:18] == " " or bare_ion_template_request(short) or short.upper() in water_resnames()
            or (charmm and monatomic and pdb_ion_element(line) in ("", charmm[0]))
            or (short in PROTEIN_RESNAMES and extended not in PROTEIN_RESNAMES)):
        return short
    return extended


def pdb_residue_key(line: str, *, component_name: str | None = None,
                    monatomic: bool = True) -> tuple[str, str, str, str]:
    """Resolve the shared column once for site grouping, charge, and packing."""
    short = line[17:20].strip()
    name = (short if component_name and short.upper() == component_name.upper()
            else pdb_residue_name(line, monatomic=monatomic))
    chain = line[20:22] if name == line[17:20].strip() else line[21:22]
    return chain.strip(), line[22:26].strip(), line[26:27].strip(), name


def pdb_chain_id(line: str) -> str:
    return pdb_residue_key(line)[0]


_PDB_PARTITION_BREAKS = ("TER", "MODEL ", "ENDMDL")


def pdb_residue_blocks(lines: list[str]) -> list[list[int]]:
    """Index every ATOM/HETATM line by the residue it belongs to, in order.

    Segmented the way OpenMM's own reader segments (``pdbstructure``): a new
    residue starts when the chain, residue number, insertion code *or residue
    name* changes. Reading the (chain, number, icode) key alone would merge two
    adjacent residues that a writer happened to number alike -- and a solvated
    file is full of those.
    """
    blocks: list[list[int]] = []
    marker = None
    for index, line in enumerate(lines):
        if line.startswith(_PDB_PARTITION_BREAKS):
            marker = None
        if not line.startswith(("ATOM  ", "HETATM")):
            continue
        # Group by the deposited fields *before* deciding whether column
        # 21 is a fourth residue letter or a second chain letter. A missing
        # element on one C-alpha cannot start a separate calcium residue.
        here = line[17:27]
        if here != marker:
            blocks.append([])
            marker = here
        blocks[-1].append(index)
    return blocks


class PdbResidue(NamedTuple):
    """One deposited run, with its resolved address and zero-based atom offset."""
    key: tuple[str, str, str, str]
    rows: list[int]
    atom_start: int


def pdb_residues(lines: list[str], *, component_name: str | None = None):
    """Resolve a single chain and name for all atoms in each residue."""
    atom_start = 0
    for rows in pdb_residue_blocks(lines):
        first = lines[rows[0]]
        monatomic = len(rows) == 1
        if not monatomic and first[17:20].strip().upper() in CHARMM_MONATOMIC_IONS:
            # One ion may have several alternative positions. Never use
            # an individual atom's element to split a multi-atom component.
            monatomic = not ambiguous_ion_altlocs(tuple(lines[i][16:17] for i in rows))
        # A proposed three-letter ligand cannot relabel a complete peptide
        # backbone as a different component on a two-letter chain.
        name = component_name
        if (name and first[17:21].strip() in PROTEIN_RESNAMES
                and {"N", "CA", "C"} <= {lines[i][12:16].strip() for i in rows}):
            name = None
        key = pdb_residue_key(first, component_name=name, monatomic=monatomic)
        yield PdbResidue(key, rows, atom_start)
        atom_start += len(rows)


def topology_residue_number(value: int | str) -> str:
    """Project the PDB number as OpenMM does, after raw record partitioning."""
    number = str(value).strip()
    if re.fullmatch(r"[+-]?[0-9]+", number):
        return str(int(number))
    if re.fullmatch(r"[A-Fa-f][0-9A-Fa-f]{3}", number):
        return str(10000 + int(number, 16) - 0xA000)
    return number


def pdb_component_blocks(lines: list[str], name: str, resnum: int | str | None) -> list[PdbResidue]:
    """Find candidate ligand copies without collapsing mapped chains or TER parts.

    The chemistry record can supply a three-letter component name where
    column 21 otherwise looks like a fourth residue letter. Retain every
    possible match, so a caller requiring one copy can refuse ambiguity.
    """
    target = topology_residue_number(resnum) if resnum is not None else None
    copies = []
    for block in pdb_residues(lines, component_name=name):
        chain, number, insertion, residue = block.key
        if name.upper() != residue.upper() or is_water_block(lines, block.rows):
            continue
        number = topology_residue_number(number)
        if target is None or number == target:
            copies.append(block._replace(key=(chain, number, insertion, residue)))
    return copies


def _water_oxygen(line: str) -> bool:
    return (line[76:78].strip() or line[12:16].strip().lstrip("0123456789")[:1]).upper() == "O"


def water_position_groups(oxygens):
    """Partition ordered (altloc, oxygen) pairs sharing a residue identifier.

    A blank oxygen is a site on its own. A repeated label starts a new
    physical site, which may in turn have several alternative positions.
    """
    groups = []
    for altloc, oxygen in oxygens:
        label = altloc.strip("\0 ")
        if not groups or not label or "" in groups[-1] or label in groups[-1]:
            groups.append({})
        groups[-1][label] = oxygen
    return groups


def _restore_water_order(chain) -> None:
    """Restore interleaved water aliases before Gemmi copies or exports them.

    A chain at this stage is one model, author and TER part or CIF label.
    Gemmi can pool A-HOH, B-WAT, A-HOH, B-WAT into A,A,B,B. Reconstruct
    the original residue runs using the one-based input rows, so a fresh
    reader sees the same occurrence boundaries even after renumbering.
    Leave other residues and already ordered sites alone.
    """
    by_number = {}
    for index, residue in enumerate(chain):
        if is_water_residue(residue.name, (a.element.name for a in residue)):
            key = residue.seqid.num, residue.seqid.icode
            by_number.setdefault(key, []).append(index)
    edits = {}
    for indices in by_number.values():
        if len(indices) < 2:
            continue
        indexed = {a.serial: (i, a) for i in indices for a in chain[i]}
        if list(indexed) == sorted(indexed):
            continue
        atoms = {row: _WaterAtom(chain[i].name, a.altloc.strip("\0 "), a.name, a.element.name, tuple(a.pos))
                 for row, (i, a) in sorted(indexed.items())}
        # Keep each occurrence intact in the copies. Otherwise, for example,
        # an H-only run of OPC rows would acquire its own Gemmi subchain.
        try:
            sites = _water_atom_sites(atoms, str(chain[indices[0]].seqid))
        except ValueError:
            # Source candidates preserve all rows, even if a direct box
            # build would refuse them. Prep uses O only, rebuilding its H.
            sites = []
        if not sites:
            from itertools import groupby

            sites = [list(run) for _, run in groupby(atoms, key=lambda row: indexed[row][0])]
        runs = []
        for site in sites:
            parts = {}
            for row in site:
                i, atom = indexed[row]
                if i not in parts:
                    residue = chain[i].clone()
                    del residue[:]
                    parts[i] = residue
                parts[i].add_atom(atom)
            runs.extend(parts.values())
        edits.update((i, []) for i in indices)
        edits[indices[0]] = runs
    for index in sorted(edits, reverse=True):
        del chain[index]
        for residue in reversed(edits[index]):
            chain.add_residue(residue, index)


def indexed_water_sites(chain):
    """Map each ordered occurrence to its oxygen rows within one partition."""
    by_number = {}
    for residue in chain:
        name = residue.name.strip().upper()
        if is_water_residue(name, (a.element.name for a in residue)):
            key = residue.seqid.num, residue.seqid.icode.strip()
            rows = by_number.setdefault(key, [])
            rows.extend((atom.altloc, (name, atom.serial)) for atom in residue if atom.element.name == "O")
    for (number, icode), rows in by_number.items():
        for positions in water_position_groups(rows):
            yield number, icode, positions


def is_water_block(lines, block, *, allow_fragment=False) -> bool:
    """Classify a whole PDB residue, including four-column OpenMM aliases."""

    def element(line):
        symbol = line[76:78].strip()
        if symbol:
            return symbol
        # Unspecified extra points have no chemical element. Resolve the
        # leading atom letter just as for an O/H record, treating unknown
        # symbols as X independently of the virtual site's particular name.
        import gemmi

        name = line[12:16].strip().strip("0123456789").upper()
        return gemmi.Element(name[:1]).name if name else "X"

    return is_water_residue(pdb_residue_name(lines[block[0]]), (element(lines[i]) for i in block),
                            allow_fragment=allow_fragment)


def pdb_position_sites(lines: list[str], *, include_waters: bool = True, loading=False):
    """Yield ion indices and water blocks by site before interpreting chemistry.

    Solvent and solute numbering can overlap. Labelled ions and waters can
    compete across residue names. An unlabelled ion identifies a separate
    residue by name. Repeated records for that residue reach validation
    together even when another chain intervenes. Group *all* water rows
    before deciding which positions compete. An unlabelled oxygen between
    two labels separates two runs, even when that oxygen has another alias.
    """
    groups = {}
    mixed = set()
    boundary = 0
    start = 0
    for address, block, _ in pdb_residues(lines):
        name = address[3]
        water = name.upper() in water_resnames()
        if water and not include_waters:
            continue
        if not water and len(block) > 1 and len({lines[i][12:16].strip() for i in block}) != 1:
            # A name can vary across positions. Two atom names within
            # one conformer, however, describe a multi-atom residue.
            if ambiguous_ion_altlocs(tuple(lines[i][16:17] for i in block)):
                continue
        if not water and name in PROTEIN_RESNAMES:
            continue
        for i in range(start, block[0]):
            if lines[i].startswith(_PDB_PARTITION_BREAKS):
                boundary = i + 1
        start = block[-1] + 1
        key = (boundary, *address[:3])
        ions, possible_waters = groups.setdefault(key, ({}, {}))
        if water:
            # Classify each contiguous component before joining alternatives.
            # A ligand sharing this address cannot hide another run's oxygen.
            if is_water_block(lines, block, allow_fragment=True):
                possible_waters.setdefault(name, []).append(block)
            elif loading and any(lines[i][16].strip() and _water_oxygen(lines[i]) for i in block):
                # A labelled ligand oxygen alone is legitimate. Its ownership
                # is ambiguous only if it competes with another water run.
                mixed.add((key, name))
        else:
            ions.setdefault(name, []).extend(block)
    for key, (ions, possible_waters) in groups.items():
        waters = []
        for name, blocks in possible_waters.items():
            # Associate companion-only fragments only with a complete site.
            rows = [i for block in blocks for i in block]
            if is_water_block(lines, rows):
                if (key, name) in mixed and any(lines[i][16].strip() and _water_oxygen(lines[i]) for i in rows):
                    raise ValueError(f"Ambiguous alternate water and ligand at {key[1:]!r}. "
                                     "Separate distinct molecules with TER or different residue numbers.")
                waters.extend(blocks)
        waters.sort(key=lambda block: block[0])
        labelled = []
        for rows in ions.values():
            if all(lines[i][16:17].strip() for i in rows):
                labelled.extend(rows)
            else:
                yield rows, []
        if labelled or waters:
            yield sorted(labelled), waters


def pdb_monatomic_sites(lines: list[str]):
    for ions, _ in pdb_position_sites(lines, include_waters=False):
        if ions:
            yield ions


def gather_pdb_position_sites(lines: list[str]) -> bool:
    """Keep each PDB site's alternatives together before Gemmi splits chains.

    Gemmi gives each contiguous subchain span its own identity. An intervening
    residue or author chain must not turn mutually exclusive positions into
    independent components during conversion. Use the selection site's TER
    and MODEL boundaries, preserving atom order within a site and any per-atom
    records. Indexed serials still refer to the original quality measurements.
    """
    anchors = {}
    for ions, waters in pdb_position_sites(lines, include_waters=water_selection_needed(lines)):
        if len(ions) + len(waters) < 2:
            continue
        rows = [i for i in ions if bare_ion_template_request(pdb_residue_name(lines[i]))]
        # Move a whole address or none of it. The oxygen sequence, including
        # blank site boundaries, must be identical in every Gemmi copy.
        if any(lines[i][16:17].strip() for block in waters for i in block):
            rows.extend(i for block in waters for i in block)
        if not rows or max(rows) - min(rows) + 1 == len(rows):
            continue
        first = min(rows)
        for i in rows:
            anchors[i] = first
            j = i + 1
            while j < len(lines) and lines[j].startswith(("ANISOU", "SIGATM", "SIGUIJ")):
                anchors[j] = first
                j += 1
    if not anchors:
        return False
    order = sorted(range(len(lines)), key=lambda i: anchors.get(i, i))
    lines[:] = [lines[i] if lines[i].endswith("\n") else lines[i] + "\n" for i in order]
    return True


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


def water_atom_role(name: str, element: str) -> str:
    """Assign PDB hydrogen aliases to bond roles without inferring an isotope."""
    if element.upper() in {"H", "D"}:
        alias = re.fullmatch(r"(?:([12])[HD]W?|[HD]W?([12]))", name.upper())
        if alias:
            return "H" + (alias[1] or alias[2])
    return name


class _WaterAtom(NamedTuple):
    residue: str
    label: str
    name: str
    element: str
    xyz: tuple[float, float, float]

    @property
    def role(self) -> str:
        """Match PDB hydrogen aliases without changing atom names or isotopes."""
        return water_atom_role(self.name, self.element)


def _water_companion_owners(atoms, rows, candidates):
    """Find the unique injection of one labelled companion into eligible sites.

    Use a loose O-H/D envelope in angstroms to distinguish covalent contacts
    from other waters. A shared atom must fit all its oxygen positions.
    Extra points can coincide with O and are recomputed by the builder.
    """
    if len(rows) > len(candidates):
        return None
    choices = {}
    for row in rows:
        hydrogen = atoms[row].element.upper() in {"H", "D"}
        if not hydrogen and len(candidates) == 1:
            choices[row] = set(candidates)
            continue
        position = atoms[row].xyz
        minimum = 0.5 if hydrogen else 0.0
        choices[row] = {
            site for site, oxygens in candidates.items()
            if all(minimum <= math.dist(position, atoms[i].xyz) <= 1.35 for i in oxygens)
        }
    # A unique assignment always has a forced edge. With no forced
    # edge left, either no assignment exists or an alternating cycle allows
    # more than one. Never break ties by row order or nearest distance.
    owners = {}
    while choices:
        forced = {i: next(iter(options)) for i, options in choices.items() if len(options) == 1}
        taken = set(forced.values())
        if not forced or len(taken) != len(forced):
            return None
        owners.update(forced)
        choices = {i: options - taken for i, options in choices.items() if i not in forced}
    return owners


def pdb_water_sites(lines, blocks):
    """Match named companions to oxygen occurrences before any altloc is lost."""
    # Only a single intact residue needs no reconstruction. Joining
    # fragments requires evidence of ownership even for a lone oxygen.
    if len(blocks) == 1:
        rows = blocks[0]
        if not any(lines[i][16].strip() for i in rows) and sum(_water_oxygen(lines[i]) for i in rows) == 1:
            return [rows]
    else:
        rows = [i for block in blocks for i in block]
    atoms = {}
    for i in rows:
        row = lines[i]
        name = row[12:16].strip()
        element = row[76:78].strip() or name.lstrip("0123456789")[:1]
        xyz = tuple(float(row[j:j + 8]) for j in (30, 38, 46))
        atoms[i] = _WaterAtom(pdb_residue_name(row), row[16].strip(), name, element, xyz)
    return _water_atom_sites(atoms, lines[rows[0]][20:27]) if rows else []


def _water_atom_sites(atoms, location):
    """Partition deposited rows once per model, chain, segment and author number."""
    from collections import defaultdict

    groups = water_position_groups((a.label, i) for i, a in atoms.items() if a.element.upper() == "O")
    if not groups:
        return []
    sites = [list(group.values()) for group in groups]
    companions = defaultdict(list)
    for i, atom in atoms.items():
        if atom.element.upper() != "O":
            companions[atom.residue, atom.role, atom.label].append(i)
    assigned = defaultdict(set)
    required = set()
    for (name, atom, label), indices in companions.items():
        candidates = {}
        for index, group in enumerate(groups):
            # Blank oxygen allows hydrogen-only alternatives. Blank
            # hydrogens are shared by the conformers of this residue.
            matching = [i for alt, i in group.items() if atoms[i].residue == name
                        and (not label or not alt or label == alt)]
            if matching:
                candidates[index] = matching
                required.add((index, name, atom))
        owners = _water_companion_owners(atoms, indices, candidates)
        if not owners:
            raise ValueError(f"Ambiguous or incompatible {atom} positions for water {name} at "
                             f"{location!r} (altloc {label or 'shared'}).")
        for i, index in owners.items():
            labels = assigned[index, name, atom]
            if labels and (not label or "" in labels):
                raise ValueError(f"Ambiguous shared and labelled {atom} for water {name} at {location!r}.")
            labels.add(label)
            sites[index].append(i)
    # A labelled hydrogen on one site and an unlabelled one on another
    # may share a role. Check coverage after all labels have been assigned.
    for index, name, atom in sorted(required):
        labels = assigned[index, name, atom]
        expected = {alt for alt, i in groups[index].items() if atoms[i].residue == name and alt}
        if not labels or ("" not in labels and not labels.issuperset(expected)):
            raise ValueError(f"Ambiguous or missing {atom} positions for water {name} at {location!r}.")
    return sites


def _select_water_site(lines, site, corrections):
    """Keep the chosen oxygen, its companion atoms and any shared atoms."""
    labelled = [i for i in site if lines[i][16:17].strip()]
    if not labelled:
        return sorted(site)
    oxygens = [i for i in labelled if _water_oxygen(lines[i])]
    best = min(oxygens or labelled, key=lambda i: _pdb_position_quality(lines[i], corrections))
    label, name = lines[best][16], pdb_residue_name(lines[best])
    return sorted(i for i in site if lines[i][16] in (" ", label) and pdb_residue_name(lines[i]) == name)


def water_selection_needed(lines):
    """Skip grouping for ordinary boxes with one oxygen per author site.

    A different residue or chain does not terminate a site. A TER or model
    boundary does, exactly as in pdb_position_sites.
    """
    seen = set()
    for line in lines:
        if line.startswith(_PDB_PARTITION_BREAKS):
            seen.clear()
        if not line.startswith(("ATOM  ", "HETATM")):
            continue
        if line[16:17].strip():
            return True
        if _water_oxygen(line):
            chain, number, icode, name = pdb_residue_key(line)
            if name.upper() in water_resnames():
                key = (chain, number, icode)
                if key in seen:
                    return True
                seen.add(key)
    return False


def pdb_load_sites(lines):
    """Assign atoms to their oxygen once, while the original runs are distinct."""
    for ions, blocks in pdb_position_sites(lines, loading=True):
        yield ions, pdb_water_sites(lines, blocks) if blocks else []


class SelectedWaters(NamedTuple):
    """Input sites before either reader, in the first model used for topology."""

    sizes: tuple[int, ...]
    sites: tuple[tuple[tuple[str, str, str], tuple[float, ...]], ...]

    @classmethod
    def from_blocks(cls, lines, blocks):
        end = next((i for i, line in enumerate(lines) if line.startswith("ENDMDL")), len(lines))
        first = [b for b in blocks if b[0] < end]
        def oxygen_site(row):
            chain, number, insertion, _ = pdb_residue_key(row)
            xyz = tuple(float(row[j:j + 8]) / 10 for j in (30, 38, 46))
            return (chain, topology_residue_number(number), insertion), xyz

        return cls(tuple(map(len, first)), tuple(oxygen_site(lines[i]) for block in first
                                                 for i in block if _water_oxygen(lines[i])))


def select_pdb_water_positions(lines: list[str]):
    """Project whole chosen sites and return their row ranges in the projection.

    Preserve the association through rendering. Regrouping by residue name
    afterwards would merge an alternative with a newly adjacent ligand.
    """
    chosen = {}
    consumed = set()
    corrections = None
    for _, sites in pdb_load_sites(lines):
        for site in sites:
            if any(lines[i][16].strip() for i in site):
                if corrections is None:
                    corrections = _quality_corrections(lines)
                selected = _select_water_site(lines, site, corrections)
            else:
                selected = sorted(site)
            oxygen = next(i for i in site if _water_oxygen(lines[i]))
            chosen[oxygen] = selected
            consumed.update(site)
    if not chosen:
        return False, []

    output, blocks = [], []
    previous = None
    for i, line in enumerate(lines):
        if i in consumed and i not in chosen:
            continue
        if line.startswith(_PDB_PARTITION_BREAKS):
            previous = None
        if not line.startswith(("ATOM  ", "HETATM")):
            output.append(line)
            continue
        water = i in chosen
        first = lines[chosen[i][0]] if water else line
        address = pdb_residue_key(first)[:3]
        if previous and previous[0] == address and (water or previous[1]):
            output.append("TER\n")
        previous = address, water
        if water:
            blocks.append(range(len(output), len(output) + len(chosen[i])))
            output.extend(lines[j][:16] + " " + lines[j][17:] for j in chosen[i])
        else:
            output.append(line)
    changed = output != lines
    if changed:
        lines[:] = output
    return changed, blocks


def labelled_water(residue):
    """A water site is labelled by its oxygen, even with shared hydrogens."""
    return (any(a.altloc.strip("\0 ") and a.element.name == "O" for a in residue)
            and is_water_residue(residue.name, (a.element.name for a in residue)))


def _ion_position_groups(chain, *, include_waters=False):
    """Group alternatives only inside a TER part or CIF label partition."""
    sites = {}
    for i, residue in enumerate(chain):
        ion = (len(residue) and residue[0].altloc.strip("\0 ") and is_ion_site(residue)
               and all(atom.altloc.strip("\0 ") for atom in residue))
        if ion or (include_waters and labelled_water(residue)):
            sites.setdefault((residue.seqid.num, residue.seqid.icode), []).append(i)
    return sites.values()


def preserve_pdb_ion_partitions(structure) -> None:
    """Keep aliases of a PDB site in one label partition through assembly.

    Gemmi gives each nonpolymer residue its own subchain, even when the
    residues are alternate names for the same site. Group before making
    copies, while chains are still separated by the original TER records.
    Never infer this relationship for independent deposited CIF labels.
    """
    structure.setup_entities()
    for model in structure:
        for chain in model:
            for indices in _ion_position_groups(chain, include_waters=True):
                for index in indices[1:]:
                    chain[index].subchain = chain[indices[0]].subchain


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
