"""
Amber Server — curated Amber → OpenMM System builder.

Provides tools for:
- ``build_amber_system``: load a prepared PDB through OpenFF Pablo, apply Amber
  protein / nucleic / glycan / lipid / PTM force fields plus topology-time
  ligand templates (``GAFFTemplateGenerator``), and emit a portable
  ``system.xml`` +
  ``topology.pdb`` + ``state.xml`` triple consumed by ``run_minimization`` /
  ``run_equilibration`` / ``run_production``, plus a minimization report for
  benchmark evidence.
- Supporting both implicit (no PBC) and explicit (with PBC, optionally
  membrane) solvent setups.
- Handling protein-ligand complexes by consuming prep-stage
  ``ligand_chemistry`` records; topology parameterizes the small molecules
  with ``GAFFTemplateGenerator``.
- Handling glycoproteins by converting deposited glycan residues to
  Amber/GLYCAM notation at topology time, preserving the generated bond plan,
  and completing only GLYCAM-specific hydrogens before System creation.

The XML triple is the only topology contract on the run side; tleap and
parm7/rst7 are not produced or consumed anywhere. AmberTools
(``pdb4amber`` and ``cpptraj``) remain available for structure-preparation
support; ligand parameterization is not a prep-stage mdclaw artifact.
"""

# Configure logging early to suppress noisy third-party logs
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(__file__)))
from mdclaw._common import setup_logger  # noqa: E402

logger = setup_logger(__name__)

from collections import Counter  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Optional, Dict, Any  # noqa: E402

from mdclaw._common import (  # noqa: E402
    BaseToolWrapper, guess_pdb_element,
)
from mdclaw.chemistry_constants import (  # noqa: E402
    BARE_ION_CHARGES,
    ION_ELEMENTS,
    is_glycan_residue_name,
    PHOSPHO_RESNAMES,
    STANDARD_BARE_ION_RESNAMES,
    PDB_ION_ALIASES,
    pdb_formal_charge,
    bare_ion_template_request,
    is_standard_bare_ion_resname,
    ion_element_symbol as _ion_element_symbol,
    standard_bare_ion_name,
)
from mdclaw.forcefield_catalog import DNA_XML, RNA_XML  # noqa: E402
from mdclaw.forcefield_templates import nucleic_residue_name_map  # noqa: E402

# Default output location, created when a tool writes there, not at import.
WORKING_DIR = Path("outputs").resolve()

# Initialize tool wrappers.
# ``tleap`` is no longer used: the curated build path runs through
# ``openmmforcefields.SystemGenerator`` and emits the modern
# ``system.xml`` + ``topology.pdb`` + ``state.xml`` triple (PR3 of the
# openmmforcefields-unification refactor). ``cpptraj`` is still used for
# the GLYCAM ``prepareforleap`` glycan conversion stage; see
# ``_prepare_glycam_pdb_with_cpptraj`` for context.
cpptraj_wrapper = BaseToolWrapper("cpptraj")


# =============================================================================
# Force Field Mappings (based on Amber Manual 2024 recommendations)
# =============================================================================

from mdclaw.amber.forcefield_constants import POLYPHOSPHATE_LIGANDS, STANDARD_PROTEIN_RESIDUES, WATER_RESIDUES, is_glycam_template_residue  # noqa: E402


def _gemmi_available() -> bool:
    try:
        import gemmi  # noqa: F401
    except ImportError:
        return False
    return True


def _scan_pdb_text_for_ptm_residues(path: Path) -> list[dict]:
    sites = []
    seen = set()
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return sites
    for line in lines:
        if not line.startswith(("ATOM  ", "HETATM")) or len(line) < 26:
            continue
        name = line[17:20].strip()
        if name not in PHOSPHO_RESNAMES:
            continue
        chain = line[21].strip()
        try:
            resnum = int(line[22:26])
        except ValueError:
            resnum = None
        key = (chain, resnum, name)
        if key in seen:
            continue
        seen.add(key)
        sites.append({"chain": chain, "resnum": resnum, "name": name})
    return sites


def _normalize_pdb_chain_id(chain_id: Optional[str]) -> str:
    return str(chain_id or "").strip()


def _canonical_pablo_ion_resname(resname: str) -> Optional[str]:
    stripped = str(resname or "").strip()
    if stripped in STANDARD_BARE_ION_RESNAMES:
        # This helper drives line-by-line sanitation, where a residue-level
        # monoatomic check is impossible. Limit exact names to the curated
        # alias table so RNA inosine (also named ``I``) is never rewritten as
        # iodide. Full standard-ion recognition happens in
        # _standard_bare_ion_resname after residue grouping.
        return stripped if stripped in PDB_ION_ALIASES else None
    return PDB_ION_ALIASES.get(stripped.upper())


def _standard_bare_ion_resname(resname: str) -> Optional[str]:
    return standard_bare_ion_name(resname)


def _rewrite_pablo_ion_pdb_line(line: str) -> tuple[str, bool]:
    if not line.startswith(("ATOM  ", "HETATM")):
        return line, False
    raw_resname = line[17:20]
    raw_atom_name = line[12:16]
    canonical_res = _canonical_pablo_ion_resname(raw_resname)
    if canonical_res is None:
        return line, False
    # Operate on the record body only and re-append the original line
    # terminator last. Some writers emit ion records shorter than the
    # 80-column PDB width (e.g. a 66-column line with no element column); if
    # the trailing newline is left inside the body, padding it out to the
    # element columns splices the break into the middle of the record and
    # drops every following atom on parse.
    body = line.rstrip("\r\n")
    terminator = line[len(body):]
    rn_key = raw_resname.strip().upper()
    an_key = raw_atom_name.strip().upper()
    new_resname = f"{canonical_res:>3}"
    new_atom = body[12:16]
    if an_key in {rn_key, canonical_res.upper()}:
        new_atom = f"{canonical_res:>4}"
    rebuilt = body[:12] + new_atom + body[16:17] + new_resname + body[20:]
    element = _ion_element_symbol(canonical_res)
    # Write the element symbol in columns 77-78 (0-based 76:78), padding the
    # record out when needed while preserving anything past column 78
    # (e.g. the formal-charge columns).
    rebuilt = f"{rebuilt[:76]:<76}{element:>2}{rebuilt[78:]}"
    rewritten = rebuilt + terminator
    return rewritten, rewritten != line


def _monoatomic_records(path: Path):
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks
    from mdclaw.structure.source_io import ambiguous_ion_altlocs

    try:
        lines = path.read_text().splitlines()
    except OSError:
        return
    for block in _pdb_residue_blocks(lines):
        # Distinct alternate positions can represent one atom. A repeated
        # position label (including blank) is ambiguous even if the charges
        # match. Readers may silently discard one of those records.
        if len({lines[i][12:16].strip() for i in block}) != 1:
            continue
        repeated = ambiguous_ion_altlocs(tuple(lines[i][16:17] for i in block))
        for i in block:
            yield lines[i], repeated


def validate_pdb_ion_identities(path: Path, *, xml_requests: Optional[dict] = None) -> Optional[dict]:
    """Validate individual ions before readers can discard PDB formal charges.

    A name alone is not enough if the PDB also declares a different element
    or oxidation state. Do this before reducing the input to a set of names:
    a single atom may disagree with the others that share its residue name.
    Custom XML builders can supply a request map to retain charged names
    outside the Amber catalog for validation against their own templates.
    """
    from mdclaw._common import create_validation_error
    from mdclaw.structure.source_io import pdb_ion_element

    for line, repeated in _monoatomic_records(path):
        name = line[17:21].strip()
        element = line[76:78].strip().capitalize()
        charge_field = line[78:80].strip()
        if name in STANDARD_PROTEIN_RESIDUES:
            continue
        known_ion = bare_ion_template_request(name) is not None or element in ION_ELEMENTS
        if repeated and (known_ion or (not element and charge_field)):
            action = ("Give distinct ions separate residue or chain IDs. For alternate positions "
                      "of one ion, use distinct altloc labels.")
            return {
                **create_validation_error("pdb_file", f"Duplicate atom record for ion {name!r}.",
                                          actual=line, hints=[action], code="unsupported_ion_for_water_model"),
                "next_action": action,
            }
        try:
            charge = pdb_formal_charge(charge_field)
        except ValueError as exc:
            if not known_ion and element:
                continue
            action = "Verify the ion oxidation state and correct columns 79–80 in the PDB."
            return {
                **create_validation_error("pdb_file", str(exc), actual=line, hints=[action],
                                          code="unsupported_ion_for_water_model"),
                "next_action": action,
            }
        canonical = standard_bare_ion_name(name)
        if canonical:
            element = pdb_ion_element(line)
            symbol = _ion_element_symbol(canonical)
            if (not element or element == symbol) and (charge is None or charge == BARE_ION_CHARGES[canonical]):
                continue
        elif not is_standard_bare_ion_resname(name):
            # Only names outside the catalog can be custom. A recognized
            # spelling with no unique canonical form (ag vs AG/Ag) must
            # be resolved before prep decides whether it is a metal site.
            if line[16:17].strip() and element in ION_ELEMENTS and not charge:
                action = ("Provide the element and formal charge on every alternate position "
                          "of this non-standard ion, or use the exact standard ion name.")
                return {
                    **create_validation_error(
                        "pdb_file", f"Missing ion identity for alternate position of {name!r}.",
                        actual=line, hints=[action], code="unsupported_ion_for_water_model",
                    ),
                    "next_action": action,
                }
            if charge is None or (element and element not in ION_ELEMENTS):
                continue
            if element and xml_requests is not None:
                identity = (element, charge)
                if xml_requests.setdefault(name, identity) == identity:
                    continue
        candidates = sorted(k for k, q in BARE_ION_CHARGES.items()
                            if _ion_element_symbol(k) == element and (charge is None or q == charge))
        action = ("Verify the ion element and oxidation state, then prepare the source again "
                  "with a matching bare-ion residue name.")
        if candidates:
            action += f" Matching template names: {candidates}."
        return {
            **create_validation_error(
                "pdb_file", f"Cannot reconcile ion {name!r} with PDB element {element!r} "
                f"and formal charge {charge_field!r}.",
                expected="The ion template must agree with the PDB element and formal charge.",
                actual=line, hints=[action], code="unsupported_ion_for_water_model",
            ),
            "next_action": action,
        }
    return None


def _scan_pdb_ion_residue_names(path: Path, *, heterogens_only: bool = True) -> list[str]:
    """Collect canonical monoatomic ions, respecting TER and repeated residue ids."""
    return sorted({
        name for line, _ in _monoatomic_records(path)
        if (not heterogens_only or line.startswith("HETATM"))
        and (name := bare_ion_template_request(line[17:21]))
    })


def pdb_ion_inventory(path: Path, *, declared_ions: Optional[dict] = None) -> Counter:
    """Count validated ions after selecting positions, before any topology reader.

    Keep multiplicity even when chain IDs and residue numbers are reused.
    Amber sanitation can rewrite an alias, so compare canonical names where
    available. External XML declarations keep their original names.
    """
    declared_ions = declared_ions or {}
    expected = Counter()
    for line, _ in _monoatomic_records(path):
        raw = line[17:21].strip()
        name = standard_bare_ion_name(raw)
        if name:
            expected[name, _ion_element_symbol(name), BARE_ION_CHARGES[name]] += 1
        elif raw in declared_ions:
            symbol, charge = declared_ions[raw]
            expected[raw, symbol, charge] += 1
    return expected


def _residue_is_phosphodiester_linked(residue: dict, residues: dict) -> bool:
    """Whether ``residue``'s P or O3' sits at bond length from another residue's
    O3' or P, i.e. the residue is a unit of a nucleic polymer."""
    def _near(a, b) -> bool:
        return sum((x - y) ** 2 for x, y in zip(a, b)) <= 1.9 ** 2

    own_p = residue["coords"].get("P")
    own_o3 = residue["coords"].get("O3'")
    for other in residues.values():
        if other is residue:
            continue
        if own_p is not None and other["coords"].get("O3'") is not None and _near(own_p, other["coords"]["O3'"]):
            return True
        if own_o3 is not None and other["coords"].get("P") is not None and _near(own_o3, other["coords"]["P"]):
            return True
    return False


def detect_nucleic_content(pdb_path: Path, ligand_residue_names=None) -> dict:
    """Detect standard and unsupported nucleic residues in a PDB input.

    ``ligand_residue_names`` are residue names the topology parameterizes as
    small molecules (the ``residue_name`` of each ``ligand_chemistry`` record
    from ``prepare_complex``). A free nucleotide such as 2'-AMP (``2AM``) has
    the sugar-phosphate atoms of a nucleic residue, but when prep recorded its
    chemistry and it is not phosphodiester-linked to a neighbour, GAFF
    parameterizes it like any other ligand -- it is not a modified unit of a
    DNA/RNA chain and must not be refused as one.
    """
    dna_resnames = set(nucleic_residue_name_map(DNA_XML["OL15"]))
    rna_resnames = set(nucleic_residue_name_map(RNA_XML["OL3"]))
    small_molecule_names = {
        str(name).strip().upper() for name in (ligand_residue_names or ()) if str(name or "").strip()
    }
    residues: dict[tuple[str, str, str], dict[str, Any]] = {}
    for line in pdb_path.read_text().splitlines():
        if not line.startswith(("ATOM", "HETATM")):
            continue
        resname = line[17:20].strip().upper()
        chain = line[21].strip() or "A"
        resnum = line[22:26].strip()
        icode = line[26].strip()
        key = (chain, resnum, icode)
        entry = residues.setdefault(
            key,
            {"chain": chain, "resnum": resnum, "resname": resname, "atoms": set(), "coords": {}},
        )
        atom_name = line[12:16].strip()
        entry["atoms"].add(atom_name)
        if atom_name in ("P", "O3'"):
            try:
                entry["coords"][atom_name] = (
                    float(line[30:38]), float(line[38:46]), float(line[46:54]))
            except ValueError:
                pass

    standard_names = set()
    subtypes = set()
    unsupported = []
    ligand_parameterized = []
    has_protein = False
    sugar_phosphate_markers = {"P", "O3'", "C3'", "C4'", "C5'", "O5'", "C1'"}

    for residue in residues.values():
        resname = residue["resname"]
        if resname in STANDARD_PROTEIN_RESIDUES:
            has_protein = True
            continue
        if resname in dna_resnames:
            standard_names.add(resname)
            subtypes.add("dna")
            continue
        if resname in rna_resnames:
            standard_names.add(resname)
            subtypes.add("rna")
            continue
        atoms = residue["atoms"]
        if len(atoms & sugar_phosphate_markers) >= 4 and resname not in (
            STANDARD_PROTEIN_RESIDUES | WATER_RESIDUES | POLYPHOSPHATE_LIGANDS
        ):
            site = {
                "chain": residue["chain"],
                "resnum": residue["resnum"],
                "resname": resname,
            }
            linked = _residue_is_phosphodiester_linked(residue, residues)
            if resname in small_molecule_names and not linked:
                ligand_parameterized.append(site)
                continue
            unsupported.append({**site, "phosphodiester_linked": linked})

    subtype = None
    if subtypes == {"dna"}:
        subtype = "dna"
    elif subtypes == {"rna"}:
        subtype = "rna"
    elif subtypes:
        subtype = "hybrid"

    return {
        "has_nucleic": bool(subtypes or unsupported),
        "nucleic_subtype": subtype,
        "subtypes": sorted(subtypes),
        "standard_residue_names": sorted(standard_names),
        "unsupported_modified_residues": unsupported,
        "ligand_parameterized_nucleotides": ligand_parameterized,
        "has_protein": has_protein,
    }


def detect_glycan_content(pdb_path: Path) -> dict:
    """Detect glycan residues in a PDB input."""
    residues: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for line in pdb_path.read_text().splitlines():
        if not line.startswith(("ATOM", "HETATM")):
            continue
        raw_resname = line[17:20].strip()
        if is_glycan_residue_name(raw_resname):
            resname = raw_resname.upper()
        elif is_glycam_template_residue(raw_resname):
            resname = raw_resname
        else:
            continue
        chain = line[21].strip() or "A"
        resnum = line[22:26].strip()
        icode = line[26].strip()
        key = (chain, resnum, icode, resname)
        residues.setdefault(
            key,
            {
                "chain": chain,
                "resnum": int(resnum) if resnum.lstrip("-").isdigit() else resnum,
                "icode": icode,
                "resname": resname,
            },
        )
    return {
        "has_glycan": bool(residues),
        "residue_names": sorted({r["resname"] for r in residues.values()}),
        "residues": list(residues.values()),
    }


def _pdb_residue_atom_names(pdb_path: Path, residue_name: str) -> list[str]:
    atoms = set()
    for line in pdb_path.read_text().splitlines():
        if not line.startswith(("ATOM", "HETATM")) or len(line) < 26:
            continue
        if line[17:20].strip().upper() == residue_name:
            atoms.add(line[12:16].strip())
    return sorted(atoms)


def _pdb_residue_instance_counts(pdb_path: Path) -> Dict[str, int]:
    """Return unique residue-instance counts keyed by residue name."""
    counts: Dict[str, int] = {}
    seen: set[tuple[str, str, str]] = set()
    for line in pdb_path.read_text().splitlines():
        if not line.startswith(("ATOM", "HETATM")) or len(line) < 26:
            continue
        resname = line[17:20].strip().upper()
        if not resname:
            continue
        key = (line[21].strip(), line[22:26].strip(), line[26].strip(), resname)
        if key in seen:
            continue
        seen.add(key)
        counts[resname] = counts.get(resname, 0) + 1
    return counts


def _pdb_heavy_atoms_for_contacts(pdb_path: Path) -> list[dict]:
    atoms: list[dict] = []
    for line in pdb_path.read_text().splitlines():
        if not line.startswith(("ATOM", "HETATM")) or len(line) < 54:
            continue
        atom_name = line[12:16].strip()
        element = guess_pdb_element(atom_name, line[76:78] if len(line) >= 78 else "")
        if element == "H":
            continue
        try:
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except ValueError:
            continue
        resname = line[17:20].strip().upper()
        atoms.append({
            "atom_name": atom_name,
            "element": element,
            "residue_name": resname,
            "chain_id": line[21].strip(),
            "resnum": line[22:26].strip(),
            "record": line[:6].strip(),
            "coords": (x, y, z),
        })
    return atoms


def get_coordinate_range(pdb_path: Path) -> dict:
    """Calculate coordinate range from PDB file.

    Args:
        pdb_path: Path to PDB file

    Returns:
        Dict with min/max coordinates and ranges for each dimension
    """
    x_coords, y_coords, z_coords = [], [], []

    try:
        with open(pdb_path, 'r') as f:
            for line in f:
                if line.startswith(('ATOM', 'HETATM')):
                    x = float(line[30:38])
                    y = float(line[38:46])
                    z = float(line[46:54])
                    x_coords.append(x)
                    y_coords.append(y)
                    z_coords.append(z)
    except Exception as e:
        logger.warning(f"Could not read coordinates from PDB: {e}")
        return {"success": False}

    if not x_coords:
        return {"success": False}

    return {
        "success": True,
        "x_min": min(x_coords), "x_max": max(x_coords), "x_range": max(x_coords) - min(x_coords),
        "y_min": min(y_coords), "y_max": max(y_coords), "y_range": max(y_coords) - min(y_coords),
        "z_min": min(z_coords), "z_max": max(z_coords), "z_range": max(z_coords) - min(z_coords),
    }


def detect_water_type(pdb_path: Path) -> dict:
    """Detect water model type from PDB file by counting atoms per water.

    packmol-memgen always produces TIP3P waters (3 atoms: O, H1, H2).
    OPC water has 4 atoms (O, H1, H2, EPW).
    TIP4P has 4 atoms (O, H1, H2, M).
    TIP5P has 5 atoms (O, H1, H2, LP1, LP2).

    Args:
        pdb_path: Path to PDB file

    Returns:
        Dict with:
        - water_count: Number of water residues found
        - atoms_per_water: Average atoms per water (3=TIP3P, 4=OPC/TIP4P, 5=TIP5P)
        - max_atoms_per_water: Largest observed water, even in a mixed box
        - detected_type: "tip3p", "opc", "tip4p", "tip5p", or "unknown"
        - has_waters: Whether waters were found
    """
    result = {
        "water_count": 0,
        "atoms_per_water": 0,
        "max_atoms_per_water": 0,
        "detected_type": "unknown",
        "has_waters": False
    }

    from mdclaw.structure.crystal_waters import is_water_block
    from mdclaw.structure.pdb_utils import _pdb_residue_blocks

    try:
        lines = pdb_path.read_text().splitlines()
        water_residues = [block for block in _pdb_residue_blocks(lines) if is_water_block(lines, block)]
        water_atoms_count = sum(map(len, water_residues))
    except Exception as e:
        logger.warning(f"Could not detect water type: {e}")
        return result

    if water_residues:
        result["has_waters"] = True
        result["water_count"] = len(water_residues)
        result["max_atoms_per_water"] = max(map(len, water_residues))
        result["atoms_per_water"] = round(water_atoms_count / len(water_residues), 1)

        # Determine water type based on atoms per residue
        atoms = result["atoms_per_water"]
        if 2.5 <= atoms <= 3.5:
            result["detected_type"] = "tip3p"
        elif 3.5 < atoms <= 4.5:
            result["detected_type"] = "opc"  # or tip4p
        elif 4.5 < atoms <= 5.5:
            result["detected_type"] = "tip5p"

        logger.info(f"Detected {result['water_count']} waters with {atoms} atoms each -> {result['detected_type']}")

    return result
