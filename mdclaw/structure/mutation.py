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
from mdclaw._tool_meta import node_tool  # noqa: E402

logger = setup_logger(__name__)

import re  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import List, Optional  # noqa: E402

from mdclaw._common import (  # noqa: E402
    BaseToolWrapper,
    create_unique_subdir,
    ensure_directory,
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


# Variants that may be sent to HPacker under a parent name, and only those.
#
# The mechanism is rename, rebuild, then take back the atoms the variant cannot
# hold, so it can only restore a variant that is a *subset* of its parent: one
# with atoms absent and none added. ASH, GLH and HIP add a hydrogen to theirs,
# and no amount of removing atoms puts a hydrogen back, so they must never join
# this map -- if one of them ever breaks HPacker the answer is to re-apply
# protonation after packing, not to rename it here.
#
# CYM and CYX qualify, and they are also the measured need: on a prepared 6WRH
# chain, mutating S111C failed with "Protein residue missing after HPacker
# hydrogen rebuild: A:189 CYS", and renaming that file's CYM to CYS -- nothing
# else changed -- made the same mutation succeed.
#
# Histidine tautomers are excluded although HID and HIE are subsets of HIS:
# they pass through intact, and canonicalising them is worse than leaving them.
# The rebuild can return the other tautomer's hydrogen, and restoring the
# original name then strips the one it does have -- measured, HID and HIE came
# back at 16 atoms where they went in at 17. LYN is a subset too and is left
# out until it has been measured rather than assumed.
def _hpacker_unsafe_variants() -> dict:
    from mdclaw.structure.protonation import _PROTONATION_STATE_SPECS

    return {
        name: spec["base"]
        for name, spec in _PROTONATION_STATE_SPECS.items()
        if name in ("CYM", "CYX") and spec["absent"] and not spec["present"]
    }


_HPACKER_UNSAFE_VARIANTS = _hpacker_unsafe_variants()


def _canonicalise_variants_for_hpacker(source: Path, target: Path, *, content: bytes | None = None) -> dict:
    """Write *source* to *target* with unsafe variants under their parent name.

    HPacker's pipeline loses a residue whose name is a variant: measured on a
    prepared 6WRH chain, a CYM is absent from the packed output and the run
    fails with "Protein residue missing after HPacker hydrogen rebuild".
    Renaming the same file's CYM to CYS -- nothing else changed -- makes the
    mutation succeed.  The variants carry no atoms of their own that matter
    here, so the names go out and come back.

    Returns {(chain, resseq, icode): original name} for restoring afterwards.
    """
    original = {}
    lines = []
    for line in (content if content is not None else source.read_bytes()).decode().splitlines(keepends=True):
        if line.startswith(("ATOM", "HETATM")):
            name = line[17:20].strip().upper()
            parent = _HPACKER_UNSAFE_VARIANTS.get(name)
            if parent:
                original[(line[21], line[22:26], line[26])] = name
                line = line[:17] + f"{parent:>3}" + line[20:]
        lines.append(line)
    target.write_text("".join(lines))
    return original


def _restore_variants(path: Path, original: dict) -> dict:
    """Put the variant names back, and take back the atoms they must not have.

    Renaming alone is not enough.  HPacker's pipeline rebuilds hydrogens on the
    residue it was handed, so a CYM that went in as CYS comes back with the HG
    that completes a thiol -- and a CYM carrying HG is not a thiolate.  The
    topology builder catches it ("expected 4, restored 4, validated 0") rather
    than the state being wrong silently, but the name has to come back with the
    atom set it implies.

    Returns {variant name: atoms removed}, for reporting.
    """
    if not original:
        return {}
    from mdclaw.structure.protonation import _PROTONATION_STATE_SPECS

    removed: dict = {}
    seen: set = set()
    lines = []
    for line in path.read_text().splitlines(keepends=True):
        if line.startswith(("ATOM", "HETATM")):
            key = (line[21], line[22:26], line[26])
            name = original.get(key)
            if name:
                seen.add(key)
                forbidden = _PROTONATION_STATE_SPECS.get(name, {}).get("absent", set())
                if line[12:16].strip() in forbidden:
                    removed[name] = removed.get(name, 0) + 1
                    continue
                line = line[:17] + f"{name:>3}" + line[20:]
        lines.append(line)

    # A CONECT naming an atom that is no longer there points at nothing, and the
    # packer deliberately carries CONECT across, so the records follow the atoms.
    if removed:
        from mdclaw.sidechain_packer import _translated_conect

        retained = {
            int(line[6:11]): int(line[6:11])
            for line in lines if line.startswith(("ATOM", "HETATM"))
        }
        kept = []
        for line in lines:
            if line.startswith("CONECT"):
                kept.extend(record + "\n" for record in _translated_conect([line], retained))
            else:
                kept.append(line)
        lines = kept

    missing = set(original) - seen
    if missing:
        logger.warning(
            "%d residue(s) sent to HPacker under a parent name did not come back "
            "under the same (chain, number): %s. Their variant names were not "
            "restored -- check whether the packer renumbered the chain.",
            len(missing), sorted(missing)[:4])
    path.write_text("".join(lines))
    return removed


@node_tool(node_type="prep")
def create_mutated_structure(
    pdb_file: Optional[str] = None,
    mutations: Optional[List[str]] = None,
    sequence: Optional[str] = None,
    seq_file: Optional[str] = None,
    name: Optional[str] = None,
    output_dir: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
    repack_radius_angstrom: float = 8.0,
    refinement_iterations: int = 5,
) -> dict:
    """Apply point/multi-mutations to a *cleaned* structure via HPacker.

    Mutation is a post-prep transformation: it expects a structure that has
    already been cleaned by ``prepare_complex`` (PDBFixer + pdb4amber +
    protonation + merge). HPacker changes the requested mutation residues and
    repacks nearby side chains.

    DAG placement::

        source_001 -> prep_001 (prepare_complex) -> prep_002 (this tool)
                                                   -> solv_001 -> ...

    In node mode (``job_dir`` + ``node_id`` with ``node_type=prep``), the
    input PDB is auto-resolved from the **nearest prep ancestor's
    ``merged_pdb`` artifact** (i.e., the cleaned output of
    ``prepare_complex``). The mutated PDB is registered under both
    ``merged_pdb`` and ``mutated_pdb`` keys so the downstream ``solv``
    resolver picks it up automatically without extra wiring.

    Args:
        pdb_file: Cleaned PDB. Required unless running in node mode with a
                  resolvable prep ancestor.
        mutations: Preferred mutation specs in ``L99A`` or ``A:L99A`` notation.
        sequence: Legacy mixed-case one-letter sequence input. Lowercase means
                  keep; uppercase means mutate to that residue. Mutually
                  exclusive with ``mutations`` and ``seq_file``.
        seq_file: Path to a legacy mixed-case sequence text file. Mutually
                  exclusive with ``mutations`` and ``sequence``.
        name: Optional name prefix for output files (e.g. "k27a").
        output_dir: Output directory (ignored in node mode — artifacts go
                    to the node directory).
        job_dir: DAG job directory (node mode).
        node_id: Node ID inside ``job_dir``; expected ``node_type=prep``
                 with a prep ancestor as parent.
        repack_radius_angstrom: Nearby side chains within this HPacker
                                proximity cutoff are repacked.
        refinement_iterations: HPacker refinement iterations.

    Returns:
        Dict with:
            - success: bool
            - output_dir: str
            - output_path: str — path to mutated PDB
            - errors: list[str]
            - warnings: list[str]
    """
    result = {
        "success": False,
        "output_dir": None,
        "output_path": None,
        "mutation_specs": [],
        "mutation_count": 0,
        "mutation_backend": "hpacker",
        "sidechain_method": "hpacker",
        "repack_radius_angstrom": repack_radius_angstrom,
        "refinement_iterations": refinement_iterations,
        "hpacker_version": None,
        "code": None,
        "errors": [],
        "warnings": [],
    }

    if job_dir and node_id:
        from mdclaw._node import validate_node_execution_context
        _ctx = validate_node_execution_context(
            job_dir,
            node_id,
            "prep",
            actual_conditions={
                "mutations": mutations,
                "sequence": sequence,
                "seq_file": seq_file,
                "name": name,
                "repack_radius_angstrom": repack_radius_angstrom,
                "refinement_iterations": refinement_iterations,
            },
        )
        if not _ctx["success"]:
            blocked = {"success": False, "error_type": "ValidationError", **_ctx}
            from mdclaw._node import fail_node_from_result
            return fail_node_from_result(
                job_dir,
                node_id,
                blocked,
                default_error="create_mutated_structure node execution context invalid",
            )

    # Auto-resolve input from nearest prep ancestor (the cleaned merged.pdb,
    # not the raw source structure — mutation runs AFTER prepare_complex).
    if job_dir and node_id and not pdb_file:
        from mdclaw._node import find_ancestor_artifact
        v = find_ancestor_artifact(job_dir, node_id, "prep", "merged_pdb")
        if v:
            pdb_file = v

    mutation_inputs = sum([
        bool(mutations),
        sequence is not None,
        seq_file is not None,
    ])
    if mutation_inputs != 1:
        result["errors"].append(
            "Provide exactly one of `mutations`, `sequence`, or `seq_file`."
        )
        result["code"] = "mutation_input_invalid"
        result["hints"] = [
            "Pass exactly one mutation specifier: --mutations (e.g. 'A:L99A'), "
            "--sequence, or --seq-file. Not zero, not more than one.",
        ]
        if job_dir and node_id:
            from mdclaw._node import fail_node_from_result
            return fail_node_from_result(
                job_dir,
                node_id,
                result,
                default_error="create_mutated_structure sequence input invalid",
            )
        return result

    if not pdb_file:
        result["errors"].append(
            "pdb_file is required (or pass --job-dir/--node-id with a prep "
            "ancestor that provides a merged_pdb artifact)."
        )
        result["code"] = "missing_pdb_file"
        if job_dir and node_id:
            from mdclaw._node import fail_node_from_result
            return fail_node_from_result(
                job_dir,
                node_id,
                result,
                default_error="create_mutated_structure missing pdb_file",
            )
        return result

    pdb_path = Path(pdb_file).resolve()
    if not pdb_path.is_file():
        result["errors"].append(f"Input PDB file not found: {pdb_file}")
        result["code"] = "file_not_found"
        if job_dir and node_id:
            from mdclaw._node import fail_node_from_result
            return fail_node_from_result(
                job_dir,
                node_id,
                result,
                default_error="create_mutated_structure input PDB file not found",
            )
        return result

    from mdclaw.structure.crystal_waters import prepared_water_record, variant_output_path

    water_record = prepared_water_record(pdb_path, job_dir, node_id)
    if "refusal" in water_record:
        from mdclaw._node import fail_node_from_result

        return fail_node_from_result(job_dir, node_id, water_record["refusal"])

    from mdclaw.structure.derived_identity import IDENTITY_ERRORS, identity_failure, parent_identity, publish_edit

    try:
        content = pdb_path.read_bytes()
        identity = parent_identity(pdb_path, job_dir, node_id, content)
    except IDENTITY_ERRORS as exc:
        return identity_failure(result, job_dir, node_id, exc)

    # Resolve output base_dir + begin_node
    _node_mode = bool(job_dir and node_id)
    if _node_mode:
        from mdclaw._node import begin_node
        base_dir = (Path(job_dir) / "nodes" / node_id / "artifacts").resolve()
        base_dir.mkdir(parents=True, exist_ok=True)
        begin_node(job_dir, node_id)
    elif output_dir:
        base_dir = Path(output_dir)
    else:
        base_dir = create_unique_subdir(WORKING_DIR, "hpacker")
    ensure_directory(base_dir)

    pref = f"{name}_" if name else ""

    seq_path = None
    if sequence is not None:
        seq_path = (base_dir / f"{pref}legacy_sequence.txt").resolve()
        seq_path.write_text(sequence)
    elif seq_file is not None:
        seq_path = Path(seq_file).resolve()
        if not seq_path.is_file():
            result["errors"].append(f"sequence file not found: {seq_file}")
            result["code"] = "mutation_input_invalid"
            if _node_mode:
                from mdclaw._node import fail_node
                fail_node(job_dir, node_id, errors=result["errors"])
            return result

    output_path = variant_output_path(base_dir, f"{pref}mutated", node_mode=_node_mode)

    from mdclaw.sidechain_packer import run_hpacker_mutation

    logger.info("Running HPacker mutation: %s -> %s", pdb_path, output_path)
    # HPacker drops a residue whose name is a protonation variant, so the file
    # goes in under parent names and comes back out under its own.
    packer_input = (base_dir / f"{pref}hpacker_input.pdb").resolve()
    variant_names = _canonicalise_variants_for_hpacker(pdb_path, packer_input, content=content)
    if variant_names:
        logger.info("Canonicalised %d protonation variant residue(s) for HPacker",
                    len(variant_names))
    hpacker_result = run_hpacker_mutation(
        packer_input,
        output_path,
        mutations=mutations,
        sequence=sequence,
        seq_file=seq_path if seq_file is not None else None,
        repack_radius_angstrom=repack_radius_angstrom,
        refinement_iterations=refinement_iterations,
    )
    if not hpacker_result.success:
        # Never leave it behind: it is a .pdb in the node's artifacts, and a
        # consumer looking for "the prepared structure" would find it there.
        packer_input.unlink(missing_ok=True)
    result["warnings"].extend(hpacker_result.warnings)
    result["errors"].extend(hpacker_result.errors)
    result["code"] = hpacker_result.code
    if hpacker_result.code == "mutation_validation_failed":
        result["next_action"] = "Resolve the reported peptide sites in the parent prep before retrying."
    result["mutation_specs"] = hpacker_result.mutation_specs
    result["mutation_count"] = len(hpacker_result.mutation_specs)
    result["hpacker_version"] = hpacker_result.hpacker_version

    if hpacker_result.success and output_path.is_file():
        # A residue the mutation itself replaced is not the variant it was:
        # a CYM sent in as CYS and packed to ALA must not be renamed CYM again.
        for chain, resseq, icode in hpacker_result.mutation_ids:
            variant_names.pop((chain, f"{resseq:4d}", icode), None)
        stripped = _restore_variants(output_path, variant_names)
        if stripped:
            result["warnings"].append(
                "Removed hydrogens HPacker rebuilt onto protonation variants: "
                + ", ".join(f"{count} from {name}" for name, count in sorted(stripped.items()))
                + " -- the variant name implies the atom set, and the rebuild "
                  "completes the parent residue instead")
        packer_input.unlink(missing_ok=True)
        try:
            edit_artifacts = publish_edit(identity, output_path, result, water_record, node_id)
        except IDENTITY_ERRORS as exc:
            return identity_failure(result, job_dir, node_id, exc, output=output_path)
        result["success"] = True
        result["output_dir"] = str(base_dir)
        result["output_path"] = str(output_path)
        logger.info("HPacker successfully generated mutant structure")
    elif not result["errors"]:
        result["errors"].append("HPacker produced no PDB output")
        result["code"] = "hpacker_no_output"

    if _node_mode:
        from mdclaw._node import complete_node, fail_node
        if result["success"]:
            rel_out = f"artifacts/{output_path.name}"
            complete_node(
                job_dir, node_id,
                artifacts={
                    **edit_artifacts,
                    "merged_pdb": rel_out,
                    "mutated_pdb": rel_out,
                },
                metadata={
                    **({"crystal_waters": result["crystal_waters"]} if "crystal_waters" in edit_artifacts else {}),
                    "name": name,
                    "mutation_source_pdb": str(pdb_path),
                    "mutation_backend": "hpacker",
                    "sidechain_method": "hpacker",
                    "mutation_specs": hpacker_result.mutation_specs,
                    "mutation_count": len(hpacker_result.mutation_specs),
                    "sequence_file": str(seq_path) if seq_path else None,
                    "repack_radius_angstrom": repack_radius_angstrom,
                    "refinement_iterations": refinement_iterations,
                    "hpacker_version": hpacker_result.hpacker_version,
                },
                warnings=result.get("warnings", []),
            )
        else:
            fail_node(
                job_dir, node_id,
                errors=result["errors"],
                warnings=result.get("warnings", []),
            )

    return result


# =============================================================================
# Phosphorylation
# =============================================================================

# Map of phospho residue → its plain (post-PDBFixer) counterpart and the
# hydroxyl hydrogen atom name we must strip so the openmmforcefields
# phosaa XML residue template (``amber/phosaa19SB.xml`` / ``phosaa14SB.xml``
# / ``phosaa10.xml`` / ``phosfb18.xml``) can rebuild the phosphate atoms
# against the existing OG / OG1 / OH oxygen when SystemGenerator builds
# the System. (The XML route only assigns parameters to existing atoms,
# unlike the legacy tleap path which also added missing atoms — so this
# tool also has to write ``P`` and ``O1P``/``O2P``/``O3P`` with sensible
# tetrahedral coordinates.)
