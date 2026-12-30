"""Structural source bundle helpers.

Source nodes normalize flexible inputs into a strict execution contract:

``source_bundle.json`` plus ``artifacts/candidates/candidate_*.{pdb,cif}``.

Raw inputs may remain in the source node for provenance, but prep consumes a
single candidate file selected from the bundle. This keeps PDB/mmCIF files,
NMR-style multi-model structures, and generated ensembles on the same path.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from mdclaw.chemistry_constants import pdb_formal_charge
from mdclaw.structure.source_io import is_ion_site, read_source_structure, source_format
from mdclaw.structure.pdb_utils import overlay_source_resnames  # noqa: E402

SOURCE_BUNDLE_SCHEMA_VERSION = 1

# ``source_*`` spellings are normalized to these keys by
# ``source_selection_from_values`` before selection runs.
_SELECTION_ID_KEYS = ("structure_id", "candidate_id")
_MODEL_ANNOTATION_KEYS = ("models", "model_metadata", "per_model")
_ASSEMBLY_MODES = {"none", "preferred", "all", "ids"}
_ASSEMBLY_NAMING_POLICIES = {
    "short": "Short",
    "add_number": "AddNumber",
    "addnumber": "AddNumber",
    "dup": "Dup",
}


def _safe_id(value: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value).strip())
    text = text.strip("._-")
    return text or fallback


def _candidate_suffix(path: Path) -> str:
    fmt = source_format(path)
    if fmt == "cif":
        return ".cif"
    if fmt == "pdb":
        return ".pdb"
    return path.suffix or ".pdb"


def _node_relative(path: Path, node_dir: Path) -> str:
    try:
        return os.path.relpath(path.resolve(strict=False), node_dir.resolve(strict=False))
    except ValueError:
        return str(path)


def _gemmi_models(path: Path) -> list[tuple[int, str]]:
    try:
        structure, _ = read_source_structure(path)
    except Exception:
        return []

    models: list[tuple[int, str]] = []
    for idx, model in enumerate(structure):
        model_id = str(getattr(model, "num", "") or idx + 1)
        models.append((idx, model_id))
    return models


def _read_structure(path: Path, model_index: int = 0):
    try:
        import gemmi
    except ImportError as exc:
        raise ValueError("gemmi library not installed; cannot split source models") from exc

    structure, block = read_source_structure(path, preserve_partitions=True)
    if not structure:
        raise ValueError(f"source structure has no models: {path}")
    if not 0 <= model_index < len(structure):
        raise ValueError(f"model_index {model_index} outside 0..{len(structure) - 1}")

    mark_charge_declarations(path, structure[model_index], block=block, model_index=model_index)
    if block is not None:
        # Assembly operations act on complete author chains. Join the parts
        # only after Gemmi has built distinct residues for each label ID.
        structure.merge_chain_parts()
    return structure, gemmi, block


def biological_assembly_request_enabled(
    assembly_mode: str | None = "none",
    assembly_ids: list[str] | None = None,
) -> bool:
    """Return True when a caller requested biological assembly generation."""
    ids = [str(value).strip() for value in (assembly_ids or []) if str(value).strip()]
    mode = str(assembly_mode or "none").strip().lower()
    return bool(ids) or mode not in {"", "none"}


def normalize_biological_assembly_request(
    assembly_mode: str | None,
    assembly_ids: list[str] | None,
) -> tuple[str, list[str]]:
    """Validate and normalize biological-assembly selection arguments."""
    ids = [str(value).strip() for value in (assembly_ids or []) if str(value).strip()]
    mode = str(assembly_mode or "none").strip().lower()
    if not mode:
        mode = "none"
    if ids and mode in {"none", "preferred"}:
        mode = "ids"
    if mode not in _ASSEMBLY_MODES:
        raise ValueError(
            "assembly_mode must be one of: none, preferred, all, ids"
        )
    if mode == "ids" and not ids:
        raise ValueError("assembly_ids is required when assembly_mode='ids'")
    if ids and mode != "ids":
        raise ValueError("assembly_ids can only be combined with assembly_mode='ids'")
    return mode, ids


def normalize_biological_assembly_generation_options(
    output_format: str | None,
    chain_naming: str | None,
) -> tuple[str, str]:
    """Validate and normalize biological-assembly output options."""
    normalized_format = str(output_format or "cif").strip().lower()
    if normalized_format not in {"cif", "pdb"}:
        raise ValueError("assembly_output_format must be 'cif' or 'pdb'")

    normalized_naming = str(chain_naming or "short").strip().lower().replace("-", "_")
    if normalized_naming not in _ASSEMBLY_NAMING_POLICIES:
        valid = ", ".join(sorted({"short", "add_number", "dup"}))
        raise ValueError(f"assembly_chain_naming must be one of: {valid}")
    return normalized_format, normalized_naming


def _model_counts(model) -> dict[str, int]:
    chain_count = 0
    residue_count = 0
    atom_count = 0
    for chain in model:
        chain_count += 1
        for residue in chain:
            residue_count += 1
            atom_count += sum(1 for _atom in residue)
    return {
        "chain_count": chain_count,
        "residue_count": residue_count,
        "atom_count": atom_count,
    }


def _assembly_generator_metadata(assembly) -> list[dict[str, Any]]:
    generators = []
    for index, generator in enumerate(getattr(assembly, "generators", []), start=1):
        operators = []
        for operator in getattr(generator, "operators", []):
            op_name = str(getattr(operator, "name", "") or "").strip()
            operators.append(op_name or str(len(operators) + 1))
        generators.append({
            "index": index,
            "source_chains": list(getattr(generator, "chains", []) or []),
            "source_subchains": list(getattr(generator, "subchains", []) or []),
            "operator_ids": operators,
        })
    return generators


def _distinguish_cif_partitions(structure) -> None:
    """Represent separate PDB chain parts with unique label_asym_id values.

    Gemmi derives the same label from repeated author chains, including
    chains separated by TER or duplicated by an assembly operator. Preserve
    all original labels when assigning new ones to the additional parts.
    """
    reserved = {span.subchain_id() for span in structure[0].subchains()}
    used = set()
    changed = False
    for span in structure[0].subchains():
        label = span.subchain_id()
        if label not in used:
            used.add(label)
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


def _write_structure(structure, out_file: Path, *, source_block=None) -> None:
    """Serialize a single transformed model, restoring fields Gemmi cannot encode."""
    from mdclaw.chemistry_constants import is_water_residue

    out_file.parent.mkdir(parents=True, exist_ok=True)
    model = structure[0]
    flags = [site.atom.flag for site in model.all()]
    if source_format(out_file) == "cif":
        _distinguish_cif_partitions(structure)
        document = structure.make_mmcif_document()
        block = document.sole_block()
        charges = block.find_values("_atom_site.pdbx_formal_charge")
        for i, flag in enumerate(flags):
            if flag == "0":
                charges[i] = "0"
        if "!" in flags:
            # mmCIF formal charges must be integers. Record malformed PDB
            # declarations separately so a converted candidate remains readable
            # and validation can still apply to just the selected components.
            ids = block.find_values("_atom_site.id")
            block.set_mmcif_category("_mdclaw_invalid_charge.", {
                "atom_site_id": [ids[i] for i, flag in enumerate(flags) if flag == "!"],
            })
        if source_block is not None:
            scheme = source_block.get_mmcif_category("_pdbx_poly_seq_scheme.")
            if scheme:
                block.set_mmcif_category("_pdbx_poly_seq_scheme.", scheme)
        document.write_file(str(out_file))
        return

    # The extended fourth residue column doubles as the first column of
    # a two-character chain ID. Do not silently lose either field.
    extended = {}
    boundaries = set()
    offset = 0
    for chain in model:
        # A PDB has no label_asym_id. Start a new TER partition if a
        # distinct label would reuse a residue identity within this chain.
        sites = {}
        for residue in chain:
            name = residue.name
            identity = (name, str(residue.seqid))
            if identity in sites and sites[identity] != residue.subchain:
                boundaries.add(offset)
                sites.clear()
            sites[identity] = residue.subchain
            if len(name) == 4 and is_water_residue(name, (a.element.name for a in residue)):
                if len(chain.name) > 1:
                    raise ValueError(f"Water {name} on chain {chain.name} needs mmCIF output.")
                extended.update(dict.fromkeys(range(offset, offset + len(residue)), name))
            offset += len(residue)
    # Repeated chain identifiers require TER boundaries even after waters.
    names = [chain.name for chain in model]
    structure.write_pdb(str(out_file), ter_ignores_type=len(set(names)) < len(names))
    if any(flag in {"0", "!"} for flag in flags) or extended or boundaries:
        restore_pdb_fields(out_file, flags, extended_names=extended, boundaries=boundaries)


def generate_biological_assembly_candidates(
    *,
    structure_path: str | Path,
    output_dir: str | Path,
    assembly_mode: str | None = "none",
    assembly_ids: list[str] | None = None,
    output_format: str = "cif",
    chain_naming: str = "short",
    max_assembly_atoms: int | None = None,
) -> dict[str, Any]:
    """Generate biological assembly candidate files with Gemmi.

    The input mmCIF/PDB keeps the asymmetric unit as provenance. Returned
    candidates are generated files plus metadata that can be passed to
    ``build_source_bundle(candidate_metadata=...)``.
    """
    mode, requested_ids = normalize_biological_assembly_request(
        assembly_mode,
        assembly_ids,
    )
    if mode == "none":
        return {
            "mode": mode,
            "requested_assembly_ids": requested_ids,
            "available_assembly_ids": [],
            "generated_count": 0,
            "candidates": [],
            "warnings": [],
        }

    structure_path = Path(structure_path).expanduser().resolve()
    output_dir = Path(output_dir).expanduser().resolve()
    output_format, normalized_naming = (
        normalize_biological_assembly_generation_options(
            output_format,
            chain_naming,
        )
    )

    structure, gemmi, _ = _read_structure(structure_path)
    try:
        structure.setup_entities()
    except Exception:
        pass

    naming_policy = getattr(
        gemmi.HowToNameCopiedChain,
        _ASSEMBLY_NAMING_POLICIES[normalized_naming],
    )
    assemblies = list(getattr(structure, "assemblies", []) or [])
    available_ids = [str(getattr(assembly, "name", "") or idx + 1)
                     for idx, assembly in enumerate(assemblies)]
    if not assemblies:
        raise ValueError(
            f"source structure contains no biological assembly records: {structure_path}"
        )

    if mode == "preferred":
        selected = [(available_ids[0], assemblies[0])]
    elif mode == "all":
        selected = list(zip(available_ids, assemblies))
    else:
        by_id = dict(zip(available_ids, assemblies))
        missing = [assembly_id for assembly_id in requested_ids if assembly_id not in by_id]
        if missing:
            raise ValueError(
                "requested assembly_id(s) not found: "
                f"{missing}; available: {available_ids}"
            )
        selected = [(assembly_id, by_id[assembly_id]) for assembly_id in requested_ids]

    candidates = []
    warnings: list[str] = []
    output_dir.mkdir(parents=True, exist_ok=True)
    model = structure[0]
    for selected_index, (assembly_id, assembly) in enumerate(selected, start=1):
        assembled_model = gemmi.make_assembly(assembly, model, naming_policy)
        counts = _model_counts(assembled_model)
        if counts["atom_count"] == 0:
            raise ValueError(f"assembly_id {assembly_id!r} generated zero atoms")
        if max_assembly_atoms is not None and max_assembly_atoms > 0:
            if counts["atom_count"] > max_assembly_atoms:
                raise ValueError(
                    f"assembly_id {assembly_id!r} generated {counts['atom_count']} atoms, "
                    f"which exceeds max_assembly_atoms={max_assembly_atoms}"
                )

        out_structure = gemmi.Structure()
        out_structure.name = structure.name
        out_structure.cell = structure.cell
        out_structure.spacegroup_hm = structure.spacegroup_hm
        out_structure.add_model(assembled_model)
        try:
            out_structure.setup_entities()
        except Exception as exc:
            warnings.append(
                f"setup_entities failed for assembly_id {assembly_id}: {exc}"
            )

        safe_id = _safe_id(assembly_id, f"assembly_{selected_index}")
        out_file = output_dir / f"{structure_path.stem}_assembly_{safe_id}.{output_format}"
        _write_structure(out_structure, out_file)

        output_chain_names = [chain.name for chain in assembled_model]
        generators = _assembly_generator_metadata(assembly)
        metadata = {
            "label": f"biological assembly {assembly_id}",
            "description": (
                f"Gemmi-generated biological assembly {assembly_id} "
                f"from {structure_path.name}"
            ),
            "origin": {
                "kind": "pdb_biological_assembly",
                "assembly_id": assembly_id,
                "source_file": str(structure_path),
                "generator": "gemmi.make_assembly",
                "naming_policy": normalized_naming,
                "output_chain_names": output_chain_names,
                "assembly_generators": generators,
                "oligomeric_details": getattr(assembly, "oligomeric_details", ""),
                "author_determined": bool(getattr(assembly, "author_determined", False)),
                "software_determined": bool(getattr(assembly, "software_determined", False)),
                "special_kind": str(getattr(assembly, "special_kind", "")),
            },
            "metrics": counts,
            "tags": ["biological_assembly", f"assembly_id:{assembly_id}"],
        }
        candidates.append({
            "assembly_id": assembly_id,
            "file_path": str(out_file),
            "metadata": metadata,
        })

    return {
        "mode": mode,
        "requested_assembly_ids": requested_ids,
        "available_assembly_ids": available_ids,
        "generated_count": len(candidates),
        "source_file": str(structure_path),
        "output_format": output_format,
        "naming_policy": normalized_naming,
        "candidates": candidates,
        "warnings": warnings,
    }


def mark_charge_declarations(path: Path, model, *, block=None, model_index: int = 0) -> None:
    """Preserve declarations Gemmi would conflate with an unspecified charge.

    Gemmi copies the atom flag through chain merging, model selection and
    symmetry transforms, where serials and coordinates can change. Only
    retained ions are validated, after component selection.
    """
    import gemmi

    from mdclaw.structure.crystal_waters import read_source_cif

    if block is not None:
        charges = block.find_values("_atom_site.pdbx_formal_charge")
        flags = {i: "0" for i, field in enumerate(charges, 1)
                 if gemmi.cif.as_number(gemmi.cif.as_string(field)) == 0}
        invalid = set(block.find_values("_mdclaw_invalid_charge.atom_site_id"))
        ids = block.find_values("_atom_site.id")
        if invalid:
            flags.update({i: "!" for i, atom_id in enumerate(ids, 1) if atom_id in invalid})
        if not flags:
            return
        # Read a parallel model with source row numbers as its atom serials.
        # This works even if the original atom IDs are not unique integers.
        original = list(ids)
        for i in range(len(ids)):
            ids[i] = str(i + 1)
        try:
            structure = read_source_cif(block)
        finally:
            for i, value in enumerate(original):
                ids[i] = value
        for site, row in zip(model.all(), structure[model_index].all(), strict=True):
            if row.atom.serial in flags:
                site.atom.flag = flags[row.atom.serial]
        return

    def key(cra):
        atom = cra.atom
        # Compare the joint PDB field. A single raw record can be parsed as
        # TIP on chain 3A and the normalized model as TIP3 on chain A.
        site = cra.residue.name.rjust(3) + cra.chain.name
        return (site, str(cra.residue.seqid), atom.element.name,
                atom.name, atom.altloc, atom.serial, tuple(atom.pos))

    # A PDB atom serial may be reused. Let Gemmi read the complete site
    # identity of a declaration, including hybrid-36 residue numbers.
    flags = {}
    current = 0
    with path.open(errors="replace") as source:
        for line in source:
            if line[:6].strip() == "ENDMDL":
                current += 1
                if current > model_index:
                    break
            if current != model_index or not line.startswith(("ATOM  ", "HETATM")):
                continue
            try:
                charge = pdb_formal_charge(line[78:80])
            except ValueError:
                flag = "!"
            else:
                if charge != 0:
                    continue
                flag = "0"
            record = gemmi.read_pdb_string(line)
            for cra in record[0].all():
                flags[key(cra)] = flag
    if flags:
        for cra in model.all():
            flag = flags.get(key(cra))
            # A loose protein record can put its element in column 79.
            # Preserve invalid declarations only on monatomic ion sites.
            if flag == "0" or (flag == "!" and is_ion_site(cra.residue)):
                cra.atom.flag = flag


def restore_pdb_fields(
    path: Path, flags: list[str], *, extended_names: dict[int, str] | None = None,
    boundaries: set[int] | None = None,
) -> None:
    """Restore charge declarations, four-column names and boundaries in atom order."""
    lines = path.read_text().splitlines()
    records = (i for i, line in enumerate(lines) if line.startswith(("ATOM  ", "HETATM")))
    for index, (i, flag) in enumerate(zip(records, flags, strict=True)):
        if extended_names and index in extended_names:
            lines[i] = lines[i][:17] + extended_names[index] + lines[i][21:]
        if flag in {"0", "!"}:
            lines[i] = lines[i][:78].ljust(78) + ("0+" if flag == "0" else "??")
        if boundaries and index in boundaries and not lines[i - 1].startswith("TER"):
            lines[i] = "TER\n" + lines[i]
    path.write_text("\n".join(lines) + "\n")


def _write_single_model(path: Path, model_index: int, out_file: Path) -> None:
    structure, _, block = _read_structure(path, model_index)

    # Keep polymer sequence/identity metadata when selecting a coordinate model.
    new_structure = structure.clone()
    for index in reversed(range(len(new_structure))):
        if index != model_index:
            del new_structure[index]
    model = new_structure[0]
    if hasattr(model, "num"):
        model.num = "1"
    try:
        new_structure.setup_entities()
    except Exception:
        pass

    _write_structure(new_structure, out_file, source_block=block)


def _copy_candidate(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve(strict=False) == dst.resolve(strict=False):
        return
    shutil.copy2(src, dst)


def _append_candidate_record(
    *,
    structures: list[dict[str, Any]],
    source_node_dir: Path,
    candidate_file: Path,
    raw_file: Path,
    source_type: str,
    input_index: int,
    model_index: int | None = None,
    model_id: str | None = None,
    annotation: dict[str, Any] | None = None,
) -> None:
    candidate_id = f"candidate_{len(structures) + 1:03d}"
    rel_candidate = _node_relative(candidate_file, source_node_dir)
    rel_raw = _node_relative(raw_file, source_node_dir)
    origin: dict[str, Any] = {
        "kind": source_type,
        "input_index": input_index,
        "raw_file": rel_raw,
    }
    if model_index is not None:
        origin["model_index"] = model_index
        origin["model_rank"] = model_index + 1
    if model_id is not None:
        origin["model_id"] = model_id

    annotation = annotation or {}
    if isinstance(annotation.get("origin"), dict):
        origin.update(annotation["origin"])

    record = {
        "structure_id": candidate_id,
        "candidate_id": candidate_id,
        "path": rel_candidate,
        "file": rel_candidate,
        "candidate_file": rel_candidate,
        "raw_file": rel_raw,
        "format": source_format(candidate_file),
        "rank": len(structures) + 1,
        "is_primary": not structures,
        "origin": origin,
    }
    for key in ("label", "description", "metrics", "scores", "tags"):
        if key in annotation:
            record[key] = annotation[key]
    structures.append(record)


def _merge_annotation_dicts(
    base: dict[str, Any] | None,
    overlay: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not base and not overlay:
        return None
    merged = {
        key: value
        for key, value in (base or {}).items()
        if key not in _MODEL_ANNOTATION_KEYS
    }
    for key, value in (overlay or {}).items():
        if (
            key in {"origin", "metrics", "scores"}
            and isinstance(merged.get(key), dict)
            and isinstance(value, dict)
        ):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _model_specific_annotation(
    annotation: dict[str, Any] | None,
    *,
    model_index: int | None,
    model_id: str | None,
) -> dict[str, Any] | None:
    if not annotation:
        return None

    selected: dict[str, Any] | None = None
    for key in _MODEL_ANNOTATION_KEYS:
        per_model = annotation.get(key)
        if isinstance(per_model, list) and model_index is not None:
            if 0 <= model_index < len(per_model) and isinstance(per_model[model_index], dict):
                selected = per_model[model_index]
                break
        if isinstance(per_model, dict):
            lookup_keys = []
            if model_index is not None:
                lookup_keys.extend([model_index, str(model_index), model_index + 1, str(model_index + 1)])
            if model_id is not None:
                lookup_keys.append(str(model_id))
            for lookup_key in lookup_keys:
                value = per_model.get(lookup_key)
                if isinstance(value, dict):
                    selected = value
                    break
            if selected:
                break

    return _merge_annotation_dicts(annotation, selected)


def build_source_bundle(
    *,
    source_type: str,
    source_id: str,
    structure_paths: list[Path],
    source_node_dir: Path,
    metadata: dict[str, Any] | None = None,
    candidate_metadata: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize source inputs into candidate files and return bundle metadata."""
    if not structure_paths:
        raise ValueError("structure_paths must contain at least one path")

    source_node_dir = source_node_dir.resolve()
    candidates_dir = source_node_dir / "artifacts" / "candidates"
    candidates_dir.mkdir(parents=True, exist_ok=True)

    structures: list[dict[str, Any]] = []
    metadata_out = dict(metadata or {})
    candidate_metadata_provided = candidate_metadata is not None
    candidate_metadata = candidate_metadata or []
    if candidate_metadata_provided and len(candidate_metadata) != len(structure_paths):
        metadata_out.setdefault("warnings", []).append(
            "candidate_metadata length does not match structure_paths; "
            "missing entries were filled with source-file provenance only."
        )
    for input_index, raw_path in enumerate(structure_paths):
        annotation = (
            candidate_metadata[input_index]
            if input_index < len(candidate_metadata)
            else None
        )
        raw_path = Path(raw_path).expanduser().resolve()
        if not raw_path.is_file():
            raise ValueError(f"source structure file does not exist: {raw_path}")

        models = _gemmi_models(raw_path)
        if len(models) > 1:
            for model_index, model_id in models:
                model_annotation = _model_specific_annotation(
                    annotation,
                    model_index=model_index,
                    model_id=model_id,
                )
                candidate_id = f"candidate_{len(structures) + 1:03d}"
                candidate_file = candidates_dir / f"{candidate_id}{_candidate_suffix(raw_path)}"
                _write_single_model(raw_path, model_index, candidate_file)
                _append_candidate_record(
                    structures=structures,
                    source_node_dir=source_node_dir,
                    candidate_file=candidate_file,
                    raw_file=raw_path,
                    source_type=source_type,
                    input_index=input_index,
                    model_index=model_index,
                    model_id=model_id,
                    annotation=model_annotation,
                )
        else:
            model_index = 0 if len(models) == 1 else None
            model_id = models[0][1] if len(models) == 1 else None
            model_annotation = _model_specific_annotation(
                annotation,
                model_index=model_index,
                model_id=model_id,
            )
            candidate_id = f"candidate_{len(structures) + 1:03d}"
            candidate_file = candidates_dir / f"{candidate_id}{_candidate_suffix(raw_path)}"
            _copy_candidate(raw_path, candidate_file)
            _append_candidate_record(
                structures=structures,
                source_node_dir=source_node_dir,
                candidate_file=candidate_file,
                raw_file=raw_path,
                source_type=source_type,
                input_index=input_index,
                model_index=model_index,
                model_id=model_id,
                annotation=model_annotation,
            )

    return {
        "schema_version": SOURCE_BUNDLE_SCHEMA_VERSION,
        "source_type": source_type,
        "source_id": source_id,
        "storage_contract": "candidate_files",
        "structures": structures,
        "metadata": metadata_out,
    }


def write_source_bundle(source_node_dir: Path, bundle: dict[str, Any]) -> str:
    """Write ``source_bundle.json`` under a source node's artifacts directory."""
    out = source_node_dir / "artifacts" / "source_bundle.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(bundle, indent=2, default=str) + "\n")
    return _node_relative(out, source_node_dir)


def _select_frame_indices(
    n_frames: int,
    *,
    max_candidates: int | None = None,
    subsample_strategy: str = "uniform",
) -> list[int]:
    if n_frames <= 0:
        raise ValueError("trajectory contains no frames")
    if max_candidates is None or max_candidates <= 0 or max_candidates >= n_frames:
        return list(range(n_frames))

    if subsample_strategy == "first_n":
        return list(range(max_candidates))
    if subsample_strategy == "stride":
        stride = max(1, n_frames // max_candidates)
        return list(range(0, n_frames, stride))[:max_candidates]
    if subsample_strategy == "uniform":
        if max_candidates == 1:
            return [0]
        return [
            round(i * (n_frames - 1) / (max_candidates - 1))
            for i in range(max_candidates)
        ]
    raise ValueError(
        "subsample_strategy must be one of: uniform, stride, first_n"
    )


def candidate_paths_from_trajectory(
    topology_path: str | Path,
    trajectory_path: str | Path,
    candidates_dir: str | Path,
    *,
    max_candidates: int | None = None,
    subsample_strategy: str = "uniform",
    output_format: str = "pdb",
) -> tuple[list[Path], list[int]]:
    """Split an MDTraj-readable trajectory into per-frame candidate files."""
    if output_format != "pdb":
        raise ValueError("candidate trajectory export currently supports only output_format='pdb'")

    try:
        import mdtraj as md
    except ImportError as exc:
        raise ValueError("mdtraj library not installed; cannot split trajectory candidates") from exc

    topology_path = Path(topology_path).expanduser().resolve()
    trajectory_path = Path(trajectory_path).expanduser().resolve()
    candidates_dir = Path(candidates_dir).expanduser().resolve()
    if not topology_path.is_file():
        raise ValueError(f"topology file does not exist: {topology_path}")
    if not trajectory_path.is_file():
        raise ValueError(f"trajectory file does not exist: {trajectory_path}")

    traj = md.load(str(trajectory_path), top=str(topology_path))
    frame_indices = _select_frame_indices(
        traj.n_frames,
        max_candidates=max_candidates,
        subsample_strategy=subsample_strategy,
    )

    candidates_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for out_idx, frame_idx in enumerate(frame_indices, start=1):
        out_path = candidates_dir / f"candidate_{out_idx:03d}.pdb"
        traj[frame_idx].save_pdb(str(out_path))
        # These feed preparation, so their residue identity is load-bearing in a
        # way a report's is not.
        overlay_source_resnames(out_path, topology_path)
        paths.append(out_path)
    return paths, frame_indices


def load_source_bundle(bundle_file: str | Path) -> dict[str, Any]:
    bundle = json.loads(Path(bundle_file).read_text())
    version = bundle.get("schema_version")
    if version != SOURCE_BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported source_bundle schema_version {version!r}; "
            f"expected {SOURCE_BUNDLE_SCHEMA_VERSION}"
        )
    structures = bundle.get("structures")
    if not isinstance(structures, list) or not structures:
        raise ValueError("source_bundle must contain at least one structure")
    return bundle


def source_selection_from_values(
    *,
    source_structure_id: str | None = None,
    source_candidate_id: str | None = None,
    source_model_index: int | None = None,
    source_model_id: str | None = None,
) -> dict[str, Any]:
    """Build a source-selection dict from explicit prepare_complex inputs."""
    selection: dict[str, Any] = {}
    if source_structure_id:
        selection["structure_id"] = source_structure_id
    if source_candidate_id:
        selection["candidate_id"] = source_candidate_id
    if source_model_index is not None:
        selection["model_index"] = source_model_index
    if source_model_id:
        selection["model_id"] = source_model_id
    return selection


def select_source_structure(
    bundle: dict[str, Any],
    selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Select exactly one candidate record from a source bundle."""
    structures = [s for s in bundle.get("structures", []) if isinstance(s, dict)]
    if not structures:
        raise ValueError("source_bundle contains no candidate structure records")

    selection = selection or {}
    requested_id = None
    for key in _SELECTION_ID_KEYS:
        if selection.get(key):
            requested_id = str(selection[key])
            break

    if requested_id:
        for record in structures:
            ids = {
                str(record.get("structure_id", "")),
                str(record.get("candidate_id", "")),
            }
            if requested_id in ids:
                return record
        raise ValueError(f"source candidate {requested_id!r} was not found in source_bundle")

    if selection.get("model_id") is not None:
        requested_model = str(selection["model_id"])
        for record in structures:
            origin = record.get("origin") or {}
            if str(origin.get("model_id")) == requested_model:
                return record
        raise ValueError(f"model_id {requested_model!r} was not found in source_bundle")

    if selection.get("model_index") is not None:
        requested_index = int(selection["model_index"])
        # ``source_model_index`` is the user-facing model number, so prefer
        # one-based ranks. Fall back to zero-based provenance only for legacy
        # bundles that do not carry model_rank/rank.
        for get_value in (
            lambda record: (record.get("origin") or {}).get("model_rank"),
            lambda record: record.get("rank"),
            lambda record: (record.get("origin") or {}).get("model_index"),
        ):
            for record in structures:
                if get_value(record) == requested_index:
                    return record
        raise ValueError(f"model_index {requested_index!r} was not found in source_bundle")

    if len(structures) == 1:
        return structures[0]

    options = [str(s.get("structure_id")) for s in structures]
    raise ValueError(
        "source_bundle contains multiple candidate structures; pass "
        f"--source-structure-id <id> (options: {options}) or "
        "--source-model-index <n>; mdclaw list_source_candidates --job-dir <job_dir> "
        "shows each candidate's rank and metrics."
    )


def source_record_path(record: dict[str, Any], source_node_dir: Path) -> Path:
    candidate_file = record.get("candidate_file") or record.get("file") or record.get("path")
    if not candidate_file:
        raise ValueError("source candidate record has no candidate_file/file/path")
    path = Path(str(candidate_file)).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (source_node_dir / path).resolve()


def materialize_source_selection(
    *,
    bundle_file: str | Path,
    selection: dict[str, Any] | None,
    prep_artifacts_dir: str | Path,
) -> dict[str, Any]:
    """Resolve a source bundle selection to a concrete candidate file for prep."""
    bundle_path = Path(bundle_file).expanduser().resolve()
    bundle = load_source_bundle(bundle_path)
    record = select_source_structure(bundle, selection)
    source_node_dir = bundle_path.parent.parent
    candidate_path = source_record_path(record, source_node_dir)
    if not candidate_path.exists():
        raise ValueError(f"selected source candidate file does not exist: {candidate_path}")

    out_dir = Path(prep_artifacts_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    normalized_selection = dict(selection or {})
    normalized_selection.setdefault("structure_id", record.get("structure_id"))
    selection_record = {
        "schema_version": SOURCE_BUNDLE_SCHEMA_VERSION,
        "source_bundle": str(bundle_path),
        "selected_structure": record,
        "selection": normalized_selection,
    }
    selection_file = out_dir / "source_selection.json"
    selection_file.write_text(json.dumps(selection_record, indent=2, default=str))

    return {
        "success": True,
        "structure_file": str(candidate_path),
        "source_bundle_file": str(bundle_path),
        "source_selection_file": str(selection_file),
        "selected_structure": record,
        "source_selection": normalized_selection,
    }
