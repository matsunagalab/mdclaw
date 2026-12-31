"""openmm_system.build submodule (behavior-preserving split)."""

from __future__ import annotations
import io
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from mdclaw._common import (  # noqa: E402
    atomic_write_text_group,
    create_file_not_found_error,
    create_unique_subdir,
    create_validation_error,
    ensure_directory,
    new_simulation,
    tail_for_agent,
)
from mdclaw import _topology_pablo
from mdclaw._tool_meta import node_tool
from mdclaw.node.lifecycle import reserve_during_validation
from mdclaw.amber.openmm_build import (  # noqa: E402
    _record_topology_build_stage,
    _system_net_charge_e,
)
from mdclaw.amber.topology_validation import (  # noqa: E402
    _build_topology_validation_report,
    _unique_messages,
    ion_conservation_refusal,
    validate_loader_conservation,
)

from mdclaw.openmm_system._base import (
    WORKING_DIR,
    logger,
)


def _hash_file(path: Path) -> Optional[str]:
    try:
        import hashlib
        with path.open("rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except (OSError, IOError):
        return None


def _positions_are_finite_for_report(positions: Any, unit_module: Any) -> bool:
    try:
        values = positions.value_in_unit(unit_module.nanometer)
    except AttributeError:
        values = positions

    def _walk(value: Any) -> bool:
        if isinstance(value, (str, bytes)):
            return False
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            pass
        try:
            return all(_walk(item) for item in value)
        except TypeError:
            return False

    return _walk(values)


def _position_count_for_report(positions: Any, unit_module: Any) -> Optional[int]:
    try:
        values = positions.value_in_unit(unit_module.nanometer)
    except AttributeError:
        values = positions
    try:
        return len(values)
    except TypeError:
        return None


def _xml_entry_matches_catalog(entry: str, catalog_path: str) -> bool:
    """Decide whether a user-supplied ``forcefield_xml`` entry refers to the
    same shipped XML as ``catalog_path`` (e.g. ``"implicit/obc2.xml"``).

    Three forms are recognised, all case-insensitive on the basename:
    - exact string equality (the standard recipe);
    - any path that ends in the same filename (``/extras/obc2.xml`` or
      ``…/implicit/obc2.xml``);
    so a user pinning the XML by absolute path can still declare which GB
    model they meant. We do *not* accept a bare ``obc2.xml`` without an
    ``implicit/`` directory component, to avoid colliding with unrelated
    XMLs that happen to share a basename.
    """
    if entry == catalog_path:
        return True
    catalog_basename = Path(catalog_path).name.lower()
    entry_path = Path(entry)
    if entry_path.name.lower() != catalog_basename:
        return False
    parts_lower = {p.lower() for p in entry_path.parts}
    return "implicit" in parts_lower


def _detect_implicit_solvent_xml(
    forcefield_xml: List[str],
) -> tuple[Optional[str], list[str]]:
    """Scan ``forcefield_xml`` for shipped ``implicit/*.xml`` entries.

    Returns a tuple ``(canonical_or_none, matched_models)``. When exactly
    one shipped model is present, ``canonical_or_none`` is its canonical
    name (``"OBC2"`` etc.). Multiple matches return ``(None, [...])`` so
    the caller can raise ``implicit_solvent_xml_ambiguous``. Zero matches
    return ``(None, [])`` — third-party GB XML (``GB99dms.xml``) is
    intentionally not inferable, matching the spec's escape-hatch policy.
    """
    from mdclaw import forcefield_catalog as _fc

    matched: list[str] = []
    for canonical, catalog_path in _fc.IMPLICIT_SOLVENT_XML.items():
        if any(_xml_entry_matches_catalog(e, catalog_path) for e in forcefield_xml):
            matched.append(canonical)
    if len(matched) == 1:
        return matched[0], matched
    return None, matched


def _xml_water_model(name: str) -> Optional[str]:
    """Identify XML models independently of the models supported for solvation."""
    from mdclaw.forcefield_catalog import normalize_water

    # OpenMM also distributes TIP models outside the Amber catalog (e.g. TIP5P).
    name = name.lower()
    return normalize_water(name) or (name if re.fullmatch(r"tip\d+p", name) else None)


def _water_models_named_by_xml(forcefield_xml: List[str]) -> List[str]:
    """Canonical water models whose XML (``tip3p.xml``, ``amber/spce_standard.xml``,
    ``amber14/opc.xml`` ...) appears in ``forcefield_xml``, in bundle order."""
    found: List[str] = []
    for entry in forcefield_xml:
        name = Path(str(entry)).name.lower()
        if not name.endswith(".xml"):
            continue
        stem = name[: -len(".xml")]
        if stem.endswith("_standard"):
            stem = stem[: -len("_standard")]
        canonical = _xml_water_model(stem)
        if canonical and canonical not in found:
            found.append(canonical)
    return found


# OpenMM's CHARMM waters share OT/HT atom types. The matching template
# distinguishes their models, including variants outside the Amber catalog.
_CHARMM_WATERS = {
    "TIP3": "tip3p", "SPCE": "spce", "TP4E": "tip4pew", "TP45": "tip4p2005",
    "TP3B": "tip3p-pme-b", "TP3F": "tip3p-pme-f", "TIP5": "tip5p", "TP5E": "tip5pew",
}


def _water_template_model(template) -> Optional[str]:
    if template is None:
        return None
    names = {_xml_water_model(atom.type.rpartition("-")[0]) for atom in template.atoms}
    if len(names) == 1 and None not in names:
        return names.pop()
    return _CHARMM_WATERS.get(template.name)


def _water_site_parameters(ff, template):
    """Read charge, sigma and epsilon from the generators that parametrize the sites."""
    from openmm.app.forcefield import LennardJonesGenerator, NonbondedGenerator

    nonbonded, lj = {}, {}
    for generator in ff.getGenerators():
        if isinstance(generator, NonbondedGenerator):
            nonbonded = generator.params.paramsForType
        elif isinstance(generator, LennardJonesGenerator):
            # CHARMM uses a separate force for Lennard-Jones interactions.
            lj = generator.ljTypes.paramsForType
    sites = []
    for atom in template.atoms:
        params = nonbonded.get(atom.type, {})
        dispersion = (lj or nonbonded).get(atom.type, {})
        q = params.get("charge", atom.parameters.get("charge"))
        if q is None or "epsilon" not in dispersion or "sigma" not in dispersion:
            return None
        epsilon = dispersion["epsilon"]
        sites.append((atom.element.symbol if atom.element else "X", q,
                      dispersion["sigma"] if epsilon else 0.0, epsilon))
    return sorted(sites)


def _reference_water_sites(name, template_name):
    """Try installed versions of the matched family, independent of user XML paths."""
    from openmm import app
    from mdclaw.forcefield_catalog import WATER_MODELS

    data = Path(app.__file__).parent / "data"
    if template_name in _CHARMM_WATERS:
        # SPC/E oxygen sigma differs between CHARMM36 distributions.
        filename = "water.xml" if name == "tip3p" else f"{name}.xml"
        sources = data.glob(f"charmm36*/{filename}")
    elif name in WATER_MODELS:
        sources = data.glob(f"amber[0-9][0-9]/{name}.xml")
    elif name == "tip5p":
        sources = [data / "tip5p.xml"]
    else:
        return
    for source in sources:
        if source.is_file():
            reference = app.ForceField(str(source))
            template = reference._templates.get(template_name)
            if template:
                yield _water_site_parameters(reference, template)


def _verified_template(ff, template):
    name = _water_template_model(template)
    actual = _water_site_parameters(ff, template) if name else None
    if actual:
        for expected in _reference_water_sites(name, template.name):
            if not expected or len(actual) != len(expected):
                continue
            if all(a[0] == b[0] and all(math.isclose(x, y, abs_tol=1e-7) for x, y in zip(a[1:], b[1:]))
                   for a, b in zip(actual, expected)):
                return name, [(site[0], site[1]) for site in expected]
    return None, []


def _assigned_water_models(forcefield, topology, system) -> set[Optional[str]]:
    """Verify each assigned template once and each water's final charges.

    Repeat only the water matches. Matching the entire topology without the
    pinned ion templates could give ambiguous assignments for monatomic ions.
    """
    from openmm import NonbondedForce, unit

    forces = [f for f in system.getForces() if isinstance(f, NonbondedForce)]
    if len(forces) != 1:
        return {None}
    bonded = forcefield._buildBondedToAtomList(topology)
    verified = {}
    models = set()
    for residue in topology.residues():
        if residue.name != "HOH":
            continue
        template, _ = forcefield._getResidueTemplateMatches(residue, bonded)
        if template not in verified:
            verified[template] = _verified_template(forcefield, template)
        name, expected = verified[template]
        if not name:
            models.add(None)
            continue
        # Compare by element, as CHARMM and Amber order extra sites differently.
        actual = sorted(
            (atom.element.symbol if atom.element else "X",
             forces[0].getParticleParameters(atom.index)[0].value_in_unit(unit.elementary_charge))
            for atom in residue.atoms()
        )
        if len(actual) != len(expected) or any(
            symbol != element or not math.isclose(q, charge, abs_tol=1e-7)
            for (symbol, q), (element, charge) in zip(actual, expected)
        ):
            name = None
        models.add(name)
    return models


def _check_gb99_openmm_version_compatible(forcefield_xml: List[str]) -> Optional[str]:
    """Return an error message if any GB99* XML is paired with OpenMM < 8.0.

    GB99dms is the Greener group's GBNeck2-derived implicit-solvent FF; it
    requires OpenMM >= 8.0 because earlier versions silently miscompute the
    GB integral for the parameter set.
    """
    needs_openmm_8 = any(
        "gb99" in (Path(p).name.lower()) for p in forcefield_xml
    )
    if not needs_openmm_8:
        return None
    try:
        import openmm
        major = int(openmm.version.short_version.split(".")[0])
    except Exception:  # noqa: BLE001
        return None
    if major < 8:
        return (
            f"GB99dms-style implicit-solvent XML requires OpenMM >= 8.0; "
            f"current OpenMM is {openmm.version.full_version}. Upgrade via "
            f"`conda env update -f environment.yml`."
        )
    return None


@node_tool(node_type="topo")
@reserve_during_validation
def build_openmm_system(
    pdb_file: Optional[str] = None,
    forcefield_xml: Optional[List[str]] = None,
    additional_smiles: Optional[List[List[str]]] = None,
    nonbonded_method: str = "PME",
    nonbonded_cutoff_nm: float = 1.0,
    constraints: str = "HBonds",
    rigid_water: bool = True,
    hmr: bool = True,
    implicit_solvent: Optional[str] = None,
    pablo_auto_download: bool = True,
    minimize: bool = True,
    minimize_max_iterations: int = 10,
    output_name: str = "system",
    output_dir: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an OpenMM ``System`` from arbitrary user-supplied ForceField XML.

    This is the research-mode counterpart to ``build_amber_system``. It does
    not consult mdclaw's Amber25 force-field catalog or guardrail matrix —
    by definition the user is bringing third-party / experimental XML that
    sits outside the catalog (e.g. ``GB99dms.xml``).

    Args:
        pdb_file: Path to the prepared (hydrogenated) PDB. Loaded via Pablo
            with a ``openmm.app.PDBFile`` fallback for residues Pablo cannot
            match.
        forcefield_xml: List of OpenMM ForceField XML paths or names. Looked
            up against ``openmm.app.ForceField``'s search path; absolute
            paths work too. Order matters when residue templates overlap.
        additional_smiles: ``[(residue_name, smiles), ...]`` pairs for
            non-standard residues so Pablo can match them via
            ``ResidueDefinition.anon_from_smiles``.
        nonbonded_method: ``"PME"`` (periodic), ``"NoCutoff"`` (gas-phase or
            implicit), or ``"CutoffNonPeriodic"``.
        nonbonded_cutoff_nm: Real-space cutoff in nm; ignored for
            ``NoCutoff``.
        constraints: ``"HBonds"`` (default) / ``"AllBonds"`` / ``"None"``.
        rigid_water: Pass-through to ``ForceField.createSystem``.
        hmr: When ``True`` (default), bakes ``hydrogenMass=4 amu`` into
             ``system.xml`` so downstream ``run_minimization`` /
             ``run_equilibration`` / ``run_production`` can inherit the
             setting without tripping the modern-system contract check. Defaults
             match ``build_amber_system`` so a ``build_openmm_system →
             run_minimization → run_equilibration → run_production`` chain works without
             extra kwargs. Pass ``hmr=False`` to keep standard hydrogen
             masses (use a 2 fs timestep on the run_* side).
        implicit_solvent: Canonical GB model name (case-insensitive;
             ``HCT`` / ``OBC1`` / ``OBC2`` / ``GBn`` / ``GBn2``, with
             ``gbneck2`` / ``igb1``–``igb8`` aliases). When set, the
             matching ``implicit/<model>.xml`` must already appear in
             ``forcefield_xml`` — this builder is the research escape
             hatch and will not silently inject XMLs the caller did not
             ask for; missing entries fail-fast with
             ``implicit_solvent_xml_missing``. When omitted, the builder
             scans ``forcefield_xml`` for shipped ``implicit/*.xml``
             entries and stamps the inferred canonical name on the topo
             node's metadata so the run-side topology guard recognises
             the build choice. Multiple shipped GB XMLs trigger
             ``implicit_solvent_xml_ambiguous``. Third-party GB XML
             (e.g. ``GB99dms.xml``) is not identifiable as a named model,
             but a resulting GB force is detected after the build and recorded
             as ``implicit_solvent="custom"``. Downstream run tools inherit
             that metadata value.
        pablo_auto_download: Allow OpenFF Pablo to auto-download missing CCD
            definitions during topology loading. Pass ``False`` for known
            local/offline systems where PDBFile fallback is preferable to a
            network wait.
        minimize: Run a LocalEnergyMinimizer pass before serializing the
            state. Disable for debugging.
        minimize_max_iterations: L-BFGS iteration cap for the minimization
            (default 10; 0 = run to convergence). This is intentionally a
            short fail-fast pass: it only confirms the built System minimizes
            with finite forces and settles the worst packing close contacts.
            Full relaxation is the downstream ``min`` node's job, so the
            build-time artifact may still sit at a mildly positive potential
            energy. Raise this only if you want the artifact itself
            pre-relaxed.
        output_name: Stem for the artifact file names.
        output_dir / job_dir / node_id: Standard mdclaw I/O knobs.

    Returns: dict with ``success``, ``errors``, ``warnings``, plus on
    success ``system_xml``, ``topology_pdb``, ``state_xml``,
    ``minimization_report``, ``topology_validation_file``, ``num_atoms``,
    ``num_residues``, ``system_net_charge_e``, and
    ``forcefield_provenance``.
    """
    result: Dict[str, Any] = {
        "success": False,
        "errors": [],
        "warnings": [],
        "statistics": {},
        "topology_notes": [],
        "parameters": {
            "forcefield_xml": list(forcefield_xml or []),
            "nonbonded_method": nonbonded_method,
            "nonbonded_cutoff_nm": nonbonded_cutoff_nm,
            "constraints": constraints,
            "rigid_water": rigid_water,
            "hmr": hmr,
            "implicit_solvent": None,    # filled in after canonicalization
            "pablo_auto_download": bool(pablo_auto_download),
            "minimize": minimize,
        },
    }

    from mdclaw.node.failure import condition_recovery
    from mdclaw.structure.crystal_waters import (
        dry_topology_refusal, membrane_topology_refusal, topology_water_record,
    )

    _node_mode = bool(job_dir and node_id)
    dry_options = tuple(key for key, active in (
        ("nonbonded_method", nonbonded_method in ("NoCutoff", "CutoffNonPeriodic")),
        ("implicit_solvent", implicit_solvent),
        ("forcefield_xml", _detect_implicit_solvent_xml(forcefield_xml or [])[0]),
    ) if active)
    dry = bool(dry_options)
    water_record = {}
    declared_ions = {}
    # A third-party XML may add GB through a script at createSystem time.
    # Wet, periodic inputs need this in-memory check before beginning a node.
    defer_begin = False
    box_dimensions = None

    # Helper that surfaces a structured error AND, when running under a node,
    # marks the node as failed so the DAG never sees a half-built artifact.
    def _emit_failure(payload: Dict[str, Any]) -> Dict[str, Any]:
        if _node_mode:
            from mdclaw._node import fail_node_from_result
            return fail_node_from_result(
                job_dir,
                node_id,
                payload,
                default_error="build_openmm_system failed",
            )
        return payload

    def _stage(stage: str) -> None:
        _record_topology_build_stage(job_dir, node_id, stage)

    solvation_water_model: Optional[str] = None
    solvation_node_id: Optional[str] = None

    # In node mode the topo node owns the artifact location; auto-resolve the
    # input PDB from the prep ancestor when the user didn't supply one
    # explicitly. ``begin_node`` flips the node into ``running`` so subsequent
    # failures can be surfaced via fail_node_from_result().
    if _node_mode:
        from mdclaw._node import (
            begin_node,
            resolve_node_inputs,
            validate_node_execution_context,
        )

        # Surface the build-time choices into actual_conditions so the topo
        # node can declare them via ``create_node(... conditions={...})`` and
        # have ``validate_node_execution_context`` enforce the match.
        # Mirrors the contract ``build_amber_system`` keeps with its own
        # actual_conditions so research-mode and curated builders behave
        # identically under DAG condition checks.
        _ctx = validate_node_execution_context(
            job_dir, node_id, "topo",
            actual_conditions={
                "forcefield_xml": list(forcefield_xml or []),
                "nonbonded_method": nonbonded_method,
                "nonbonded_cutoff_nm": nonbonded_cutoff_nm,
                "constraints": constraints,
                "rigid_water": rigid_water,
                "hmr": hmr,
                "implicit_solvent": implicit_solvent,
                "pablo_auto_download": pablo_auto_download,
                "output_name": output_name,
            },
        )
        if not _ctx["success"]:
            return _emit_failure({
                "success": False,
                "error_type": "ValidationError",
                "errors": _ctx.get("errors", []),
                **_ctx,
            })

        _inputs = resolve_node_inputs(
            job_dir,
            node_id,
            "topo",
            explicit_paths={"pdb_file": pdb_file} if pdb_file else None,
        )
        if "input_resolution_error" in _inputs:
            return _emit_failure({
                **result,
                "errors": result["errors"] + [_inputs["input_resolution_error"]],
                "code": "input_resolution_blocked",
            })
        pdb_file = _inputs.get("pdb_file")
        solvation_water_model = _inputs.get("solvation_water_model")
        solvation_node_id = _inputs.get("solvation_node_id")
        box_dimensions = _inputs.get("box_dimensions")

    has_pdb = bool(pdb_file and Path(pdb_file).is_file())
    if has_pdb:
        from mdclaw.solvation.preflight import topology_positions

        water_record = topology_water_record(pdb_file, job_dir, node_id)
        refusal = membrane_topology_refusal(water_record, job_dir=job_dir, node_id=node_id)
        if not refusal and dry:
            refusal = dry_topology_refusal(
                water_record, job_dir=job_dir, node_id=node_id, dry_options=dry_options,
            )
        if refusal:
            return _emit_failure(refusal)
        solute, refusal = topology_positions(Path(pdb_file), xml_requests=declared_ions)
        if refusal:
            return _emit_failure(refusal)
        if solute.chain_map:
            result["parameters"]["pdb_chain_map"] = solute.chain_map
        defer_begin = bool(_node_mode and not dry and (water_record.get("solvated") or water_record.get("kept")))

    # A portable solv bundle and its DAG have the same water-model contract.
    from mdclaw import forcefield_catalog as _fc

    # Only use distribution names for the early check. A supplied local
    # file can wrap any model, even if named after another one.
    xml_waters = _water_models_named_by_xml([entry for entry in forcefield_xml or [] if not Path(entry).is_file()])
    solvation_water_model = _fc.normalize_water(solvation_water_model) or solvation_water_model
    recorded_model = water_record.get("water_model")
    if recorded_model and solvation_water_model and recorded_model != solvation_water_model:
        return _emit_failure({
            **result, "code": "solvation_topology_water_model_mismatch",
            "errors": ["The solv node and the recorded water model of this box disagree."],
            "next_action": "Restore the matching solvation bundle or create a new solv node.",
        })
    solvation_water_model = solvation_water_model or recorded_model

    def water_model_mismatch(models):
        names = ", ".join(models)
        return _emit_failure({
            **result, "code": "solvation_topology_water_model_mismatch",
            "errors": [f"The XML specifies {names} water, but "
                       f"{solvation_node_id or 'the input box'} used {solvation_water_model}."],
            **condition_recovery(
                job_dir, node_id, "forcefield_xml",
                f"Replace {names} with the {solvation_water_model} water XML in --forcefield-xml "
                "and retry. For another water model, solvate a new node first."),
        })

    if solvation_water_model and any(model != solvation_water_model for model in xml_waters):
        return water_model_mismatch(xml_waters)

    if has_pdb:
        from mdclaw.amber.box_dimensions import resolve_box_record

        water_record = resolve_box_record(
            pdb_file, water_record, job_dir=job_dir, solv_id=solvation_node_id,
            node_box=box_dimensions, openmm=True, required=bool(water_record.get("solvated")),
        )
        if refusal := water_record.get("refusal"):
            return _emit_failure(refusal)

    if _node_mode:
        out_dir = (Path(job_dir) / "nodes" / node_id / "artifacts").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        if not defer_begin:
            begin_node(job_dir, node_id)
    elif output_dir:
        out_dir = Path(output_dir)
        ensure_directory(out_dir)
    else:
        out_dir = create_unique_subdir(WORKING_DIR, "openmm_system")
    result["output_dir"] = str(out_dir)

    if not pdb_file:
        # ``pdb_file is None`` (or empty string) is a structural error, not a
        # missing file — distinguish them so users / agents see "supply
        # pdb_file" instead of "file None not found". In node mode, the
        # error fires only after auto-resolve has had a chance to populate
        # pdb_file from the prep ancestor.
        return _emit_failure(create_validation_error(
            "pdb_file",
            "pdb_file is required",
            expected="An absolute or working-directory-relative path to a "
                     "prepared (hydrogenated) PDB",
            actual=repr(pdb_file),
            hints=[
                "Pass --pdb-file <path>, or run in node mode with a "
                "completed prep ancestor so resolve_node_inputs can "
                "auto-resolve merged_pdb.",
            ],
            code="missing_pdb_file",
        ))

    pdb_path = Path(pdb_file)
    if not pdb_path.is_file():
        return _emit_failure(create_file_not_found_error(str(pdb_path), file_type="pdb_file"))

    if not forcefield_xml:
        result["code"] = "missing_forcefield_xml"
        result["errors"].append(
            "forcefield_xml is required: supply at least one OpenMM ForceField XML."
        )
        return _emit_failure(result)

    # --- Implicit-solvent: canonicalize, validate, optionally infer -------
    # Three failure modes here, all fail-fast with structured codes:
    #   * unknown declared model name (typo)
    #     -> ``implicit_solvent_model_unsupported``
    #   * declared model but the matching ``implicit/<model>.xml`` is not
    #     in ``forcefield_xml`` (the escape hatch never silently injects
    #     XML the caller did not ask for)
    #     -> ``implicit_solvent_xml_missing``
    #   * no declaration but multiple shipped ``implicit/*.xml`` are
    #     bundled (cannot decide which model the System actually carries)
    #     -> ``implicit_solvent_xml_ambiguous``

    canonical_implicit: Optional[str] = None
    if implicit_solvent is not None:
        if str(implicit_solvent).strip().lower() == "custom":
            canonical_implicit = "custom"
        else:
            canonical = _fc.normalize_implicit_solvent(implicit_solvent)
            if canonical not in _fc.IMPLICIT_SOLVENT_XML:
                supported = ", ".join((*_fc.supported_implicit_solvent_models(), "custom"))
                result["errors"].append(
                    f"Unknown implicit_solvent={implicit_solvent!r}. "
                    f"Supported: {supported}."
                )
                return _emit_failure({
                    **result,
                    "code": "implicit_solvent_model_unsupported",
                })
            expected_xml = _fc.IMPLICIT_SOLVENT_XML[canonical]
            if not any(
                _xml_entry_matches_catalog(entry, expected_xml)
                for entry in forcefield_xml
            ):
                result["errors"].append(
                    f"build_openmm_system requested implicit_solvent={canonical!r}, "
                    f"but forcefield_xml does not include {expected_xml!r}. "
                    f"Add it to forcefield_xml, or use "
                    f"build_amber_system --implicit-solvent {canonical}."
                )
                return _emit_failure({
                    **result,
                    "code": "implicit_solvent_xml_missing",
                })
            canonical_implicit = canonical
    else:
        inferred, matched = _detect_implicit_solvent_xml(forcefield_xml)
        if len(matched) > 1:
            result["errors"].append(
                f"forcefield_xml contains multiple shipped implicit-solvent "
                f"XMLs ({', '.join(matched)}); pass implicit_solvent=<one of "
                f"{', '.join(matched)}> to disambiguate, or remove the "
                f"unwanted XML from forcefield_xml."
            )
            return _emit_failure({
                **result,
                "code": "implicit_solvent_xml_ambiguous",
            })
        canonical_implicit = inferred  # may be None when no shipped GB XML

    result["parameters"]["implicit_solvent"] = canonical_implicit

    incompat = _check_gb99_openmm_version_compatible(forcefield_xml)
    if incompat:
        result["errors"].append(incompat)
        return _emit_failure({
            **result,
            "code": "openmm_version_too_old",
        })

    system_xml_file = out_dir / f"{output_name}.system.xml"
    topology_pdb_file = out_dir / f"{output_name}.topology.pdb"
    state_xml_file = out_dir / f"{output_name}.state.xml"
    minimization_report_file = out_dir / f"{output_name}.minimization_report.json"
    topology_validation_file = out_dir / f"{output_name}.topology_validation.json"

    try:
        from openmm import app, unit, XmlSerializer, LangevinIntegrator
        from openmm.app import ForceField, Modeller, PDBFile
    except ImportError as exc:
        result["errors"].append(
            f"OpenMM stack not importable: {exc}. Run `conda env update -f environment.yml`."
        )
        return _emit_failure(result)

    extra_smiles_pairs: List[tuple[str, str]] = []
    demotable_warnings: list[str] = []
    for item in additional_smiles or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            result["warnings"].append(
                f"additional_smiles entry must be a 2-element [residue_name, smiles]; "
                f"got {item!r}"
            )
            continue
        extra_smiles_pairs.append((str(item[0]), str(item[1])))

    _stage("pablo_load")
    from mdclaw.amber.content_detection import pdb_ion_inventory
    from mdclaw.chemistry_constants import CHARMM_MONATOMIC_IONS
    from mdclaw.structure.pdb_utils import stamp_source_resnames

    # Pablo, PDBFile and the residue-name overlay must all read the same
    # physical sites. The original file was validated before any selection.
    with solute.path() as selected:
        expected_water_sites = solute.waters.sites
        # A user-supplied nonperiodic water cluster is a valid custom XML
        # system. Only strip the default waters in an unsolvated prep.
        if dry and water_record.get("kept"):
            from mdclaw.amber.water_utils import dry_topology_input

            try:
                expected_water_sites = ()
                selected = dry_topology_input(result, selected, out_dir / f"{output_name}.dry.pdb")
            except OSError as exc:
                return _emit_failure({**result, "errors": [str(exc)]})
        # Include known CHARMM ions with an empty input charge field in
        # template matching, particle charge checks and PDB charge export.
        declared_ions = {**CHARMM_MONATOMIC_IONS, **declared_ions}
        expected_ions = pdb_ion_inventory(selected, declared_ions=declared_ions)
        # Different aliases can occur on unselected positions. Bind only
        # declarations present in the selected input, before the loader.
        declared_ions = {name: (symbol, charge) for name, symbol, charge in expected_ions
                         if name in declared_ions}
        # Freeze the reference identities before either fallback can change the input.
        reference = PDBFile(str(selected))
        pablo_result = _topology_pablo.load_topology(
            selected,
            extra_smiles=extra_smiles_pairs,
            auto_download=pablo_auto_download,
        )
        input_conservation = validate_loader_conservation(
            reference.topology, pablo_result.topology,
            reference_positions=reference.positions, loaded_positions=pablo_result.positions,
            expected_water_sites=expected_water_sites,
        )
        del reference
        _stamped = stamp_source_resnames(pablo_result.topology, selected)
    result["warnings"].extend(pablo_result.warnings)
    demotable_warnings.extend(pablo_result.warnings)
    result["topology_notes"].extend(pablo_result.warnings)
    omm_topology = pablo_result.topology
    omm_positions = pablo_result.positions
    if refusal := ion_conservation_refusal(expected_ions, omm_topology):
        return _emit_failure({**result, **refusal})
    if input_conservation["status"] != "passed":
        result["code"] = "topology_validation_failed"
        result["topology_validation"] = {"status": "failed", "input_conservation": input_conservation}
        result["errors"].append("Topology loader changed prepared heavy atoms or water oxygen sites.")
        result["next_action"] = "Inspect input_conservation and correct the prepared PDB before rebuilding."
        return _emit_failure(result)
    if pablo_result.unrecognised_water:
        unknown = pablo_result.unrecognised_water
        shown = ", ".join(unknown[:8]) + (f", ... ({len(unknown)} total)" if len(unknown) > 8 else "")
        result["code"] = "water_residue_name_unrecognised"
        result["errors"].append(
            f"{len(unknown)} residue(s) are water by composition but carry a name not known as "
            f"water: {shown}. Such water would be built flexible with repartitioned hydrogens. "
            f"Name water HOH or WAT in the prepared PDB (or exclude it), then run a new topo node."
        )
        return _emit_failure(result)

    nb_method_map = {
        "PME": app.PME,
        "NoCutoff": app.NoCutoff,
        "CutoffNonPeriodic": app.CutoffNonPeriodic,
        "Ewald": app.Ewald,
        "CutoffPeriodic": app.CutoffPeriodic,
    }
    if nonbonded_method not in nb_method_map:
        result["code"] = "invalid_nonbonded_method"
        result["errors"].append(
            f"nonbonded_method={nonbonded_method!r} not recognized; "
            f"choose from {sorted(nb_method_map)}."
        )
        return _emit_failure(result)

    constraints_map = {
        "HBonds": app.HBonds,
        "AllBonds": app.AllBonds,
        "None": None,
        None: None,
    }
    if constraints not in constraints_map:
        result["code"] = "invalid_constraints"
        result["errors"].append(
            f"constraints={constraints!r} not recognized; "
            f"choose from HBonds | AllBonds | None."
        )
        return _emit_failure(result)

    try:
        ff = ForceField(*forcefield_xml)
    except Exception as exc:  # noqa: BLE001
        result["code"] = "openmm_forcefield_init_failed"
        result["errors"].append(
            f"ForceField init failed: {type(exc).__name__}: "
            f"{tail_for_agent(exc)}. Bundle: {forcefield_xml}"
        )
        return _emit_failure(result)

    # Stamp the file's residue names back onto the loaded topology before any
    # extra particles exist, while its atoms still correspond one to one with
    # the source's records. Doing it on the written text instead fails whenever
    # a four-site water model is asked for: addExtraParticles inserts an M site
    # per water -- measured, 4239 atoms became 5651 -- and the atom-order
    # overlay then has nothing to align. OPC is a recommended water in this
    # repo's own catalog, so that is the ordinary case, not an exotic one.
    #
    # Save the names for export. OpenMM requires HOH during createSystem
    # to apply rigid-water constraints and the water exemption from HMR.
    if _stamped is None:
        result["warnings"].append(
            f"Residue names were not restored from {pdb_path}: its records do "
            "not correspond one to one with the loaded topology, so names "
            "OpenMM normalised on load (HIE and HID as HIS, ASH as ASP, CYX as "
            "CYS, WAT as HOH) remain normalised in topology.pdb")

    export_names = [r.name for r in omm_topology.residues()]
    _topology_pablo._canonicalise_water_names(omm_topology)

    # Packmol writes orthorhombic cell lengths in its bundle instead of a
    # CRYST1 record. Never apply an unrelated directory's box to a bare PDB.
    if not dry and water_record.get("solvated") and omm_topology.getPeriodicBoxVectors() is None:
        dims = water_record["box_dimensions"]
        lengths = [dims[k] for k in ("box_a", "box_b", "box_c")]
        omm_topology.setUnitCellDimensions(unit.Quantity(lengths, unit.angstrom))

    # The modeller rebuilds the topology when adding virtual sites. Match
    # each set of residues against the templates actually loaded by this XML.
    bindings, ions = _fc.xml_ion_templates(ff, omm_topology, declared_ions=declared_ions)
    refusal = _fc.check_ion_coverage(ions, solvation_water_model or "custom", templates=bindings)
    if refusal:
        return _emit_failure({**result, **refusal})

    def ion_templates(topology):
        return _fc.standard_ion_residue_templates(topology, None, bindings=bindings)

    _stage("modeller_prepare")
    modeller = Modeller(omm_topology, omm_positions)
    patch_summary: Dict[str, Any] = {}
    try:
        modeller.addExtraParticles(ff, residueTemplates=ion_templates(modeller.topology))
        patch_summary["add_extra_particles_completed"] = True
    except Exception as exc:  # noqa: BLE001
        patch_summary["add_extra_particles_completed"] = False
        result["warnings"].append(
            f"addExtraParticles failed (continuing without virtual sites): "
            f"{type(exc).__name__}: {exc}"
        )

    # A model with opaque type names can still be ruled out by site count.
    expected_water = _fc.WATER_MODELS.get(solvation_water_model)
    if expected_water:
        expected_sites = 4 if expected_water.requires_extra_particles else 3
        sites = {sum(1 for _ in r.atoms()) for r in modeller.topology.residues() if r.name == "HOH"}
        if sites and sites != {expected_sites}:
            name = _water_template_model(ff._templates.get("HOH"))
            return water_model_mismatch([name] if name else [f"{n}-site" for n in sorted(sites)])

    create_system_kwargs: Dict[str, Any] = {
        "nonbondedMethod": nb_method_map[nonbonded_method],
        "constraints": constraints_map[constraints],
        "rigidWater": rigid_water,
        "residueTemplates": ion_templates(modeller.topology),
    }
    if nonbonded_method != "NoCutoff":
        create_system_kwargs["nonbondedCutoff"] = nonbonded_cutoff_nm * unit.nanometer
    # HMR is a build-time decision: bake ``hydrogenMass=4 amu`` into the
    # System so the run-side XML system validator accepts the default
    # ``hmr=True`` from run_minimization / run_equilibration / run_production.
    if hmr:
        create_system_kwargs["hydrogenMass"] = 4.0 * unit.amu

    _stage("system_generator_create_system")
    try:
        system = ff.createSystem(modeller.topology, **create_system_kwargs)
    except Exception as exc:  # noqa: BLE001
        result["code"] = "openmm_create_system_failed"
        result["errors"].append(
            f"ForceField.createSystem failed: {type(exc).__name__}: "
            f"{tail_for_agent(exc)}"
        )
        return _emit_failure(result)

    if refusal := ion_conservation_refusal(expected_ions, modeller.topology, system=system):
        return _emit_failure({**result, **refusal})

    loaded_model = None
    if not dry:
        models = _assigned_water_models(ff, modeller.topology, system)
        known = models - {None}
        if solvation_water_model and known - {solvation_water_model}:
            return water_model_mismatch(sorted(known))
        if len(models) == 1:
            loaded_model = models.pop()

    # When an implicit-solvent model was declared or inferred, the built
    # System must actually carry a Generalized-Born force. Otherwise the
    # XML loaded but never produced a ``CustomGBForce`` (e.g. residue
    # template overrode the implicit definitions), and the run-side shim
    # would later run vacuum dynamics under the GB label. Mirror of the
    # ``build_amber_system`` ``implicit_solvent_force_missing`` guard.
    gb_force_classes = (
        "GBSAOBCForce", "CustomGBForce", "AmoebaGeneralizedKirkwoodForce",
    )
    present_forces = {type(f).__name__ for f in system.getForces()}
    has_gb_force = bool(present_forces & set(gb_force_classes))
    if canonical_implicit is not None:
        if not has_gb_force:
            result["errors"].append(
                f"implicit_solvent={canonical_implicit!r} requested but the "
                f"built System carries no Generalized-Born force "
                f"(expected one of {', '.join(gb_force_classes)}). "
                f"Check that the GB XML was loaded after the "
                f"protein force field XML."
            )
            return _emit_failure({
                **result,
                "code": "implicit_solvent_force_missing",
            })
    elif has_gb_force:
        refusal = dry_topology_refusal(
            water_record, job_dir=job_dir, node_id=node_id, dry_options=("forcefield_xml",))
        if refusal:
            return _emit_failure(refusal)
        if water_record.get("kept") and not dry:
            # Default waters can only be removed before parameterization.
            return _emit_failure({
                **result, "code": "crystal_waters_route_unsupported",
                "errors": ["The custom XML added GB to a prepared structure containing crystal waters."],
                "next_action": "Retry with --implicit-solvent custom and --nonbonded-method NoCutoff "
                               "so default waters are removed before building the system.",
            })
        canonical_implicit = "custom"
        result["parameters"]["implicit_solvent"] = canonical_implicit
        result["warnings"].append(
            "System carries a GB / implicit-solvent force from custom XML; "
            "recording implicit_solvent='custom'. Downstream run_* calls must "
            "also pass --implicit-solvent custom."
        )

    if defer_begin:
        begin_node(job_dir, node_id)

    _stage("initial_minimization")
    try:
        integrator = LangevinIntegrator(
            300 * unit.kelvin, 1.0 / unit.picosecond, 2.0 * unit.femtoseconds
        )
        simulation = new_simulation(modeller.topology, system, integrator)
        simulation.context.setPositions(modeller.positions)
        # PDB extra points may be rounded or in a different periodic image.
        # Restore the parent-defined geometry before measuring any energy,
        # even when neither minimization nor imaging will run.
        simulation.context.computeVirtualSites()
        initial_state = simulation.context.getState(
            getEnergy=True,
            getPositions=True,
            enforcePeriodicBox=(nonbonded_method == "PME"),
        )
        energy_initial_kj_mol = float(
            initial_state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
        )
        relaxation = None
        if minimize:
            from mdclaw.simulation.relax import minimize_robustly

            relaxation = minimize_robustly(simulation, minimize_max_iterations)
        if nonbonded_method == "PME":
            from mdclaw.structure.imaging import image_periodic_context

            image_periodic_context(modeller.topology, simulation.context)
        state = simulation.context.getState(
            getEnergy=True,
            getPositions=True,
            getVelocities=True,
            enforcePeriodicBox=False,
        )
        energy_final_kj_mol = float(
            state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
        )
    except Exception as exc:  # noqa: BLE001
        result["code"] = "openmm_minimization_failed"
        result["errors"].append(
            f"Energy minimization/state capture failed: {type(exc).__name__}: "
            f"{tail_for_agent(exc)}"
        )
        return _emit_failure(result)

    final_positions = state.getPositions(asNumpy=True)
    position_count = _position_count_for_report(final_positions, unit)
    minimization_report = {
        "schema_version": "1.0",
        "minimization": {
            "attempted": bool(minimize),
            "completed": bool(minimize),
            "scope": "topology_initial_relaxation",
            "satisfies_min_node_contract": False,
            "backend": "openmm",
            "max_iterations": minimize_max_iterations if minimize else 0,
            "relaxation": relaxation,
            "energy_initial_kj_mol": energy_initial_kj_mol,
            "energy_final_kj_mol": energy_final_kj_mol,
            "energy_is_finite": (
                math.isfinite(energy_initial_kj_mol)
                and math.isfinite(energy_final_kj_mol)
            ),
            "positions_are_finite": _positions_are_finite_for_report(final_positions, unit),
            "atom_count_preserved": (
                position_count == modeller.topology.getNumAtoms()
                and position_count == system.getNumParticles()
            ),
        },
    }

    topology_validation = _build_topology_validation_report(
        topology=modeller.topology,
        system=system,
        position_count=position_count,
        minimization=minimization_report["minimization"],
        box_dimensions=(
            {"periodic": True}
            if nonbonded_method in ("PME", "Ewald", "CutoffPeriodic")
            else None
        ),
        canon_implicit=canonical_implicit,
        pablo_used=pablo_result.used_pablo,
        pablo_guardrail_codes=pablo_result.guardrail_codes,
        patch_summary=patch_summary,
        disulfide_bonds=None,
        manual_disulfide_added_count=0,
        amber_variant_restore=None,
        non_authoritative_notes=result["topology_notes"],
    )
    topology_validation["input_conservation"] = input_conservation
    result["topology_validation"] = topology_validation
    topology_validation_file.write_text(
        json.dumps(topology_validation, indent=2, default=str),
        encoding="utf-8",
    )
    result["topology_validation_file"] = str(topology_validation_file)
    if topology_validation["status"] != "passed":
        result["code"] = "topology_validation_failed"
        result["errors"].append(
            "Final topology validation failed: "
            f"core={topology_validation['core']['status']}."
        )
        return _emit_failure(result)
    if demotable_warnings:
        demote_set = set(demotable_warnings)
        result["warnings"] = [
            warning for warning in result["warnings"]
            if warning not in demote_set
        ]
    result["topology_notes"] = _unique_messages(result["topology_notes"])

    # Coerce Pablo's int residue.id / chain.id to str so
    # PDBFile.writeFile(keepIds=True) doesn't choke on `len(int_id)` (chain ids
    # come back as ints for solvent read from a solvated PDB).
    for res in modeller.topology.residues():
        if not isinstance(res.id, str):
            res.id = str(res.id)
    for chain in modeller.topology.chains():
        if not isinstance(chain.id, str):
            chain.id = str(chain.id)

    _stage("serialization")
    try:
        # Extra particles change atom counts but preserve residue order.
        for residue, name in zip(modeller.topology.residues(), export_names, strict=True):
            residue.name = name
            # The PDB is the only topology carried to restraints and CVs.
            # Pablo or addExtraParticles may have lost the declaration.
            if name in declared_ions and len(list(residue.atoms())) == 1:
                next(residue.atoms()).formalCharge = declared_ions[name][1]
        topology_buffer = io.StringIO()
        PDBFile.writeFile(
            modeller.topology,
            state.getPositions(),
            topology_buffer,
            keepIds=True,
        )
        # Patch >3-char residue names that PDBFile.writeFile truncates (e.g.
        # lipids POPC/POPE, HISE), matching the amber build path so the
        # topology.pdb contract keeps full residue identity.
        from mdclaw.structure.pdb_utils import (
            preserve_long_resnames_in_pdb_text,
            strip_conect_records_from_pdb_text,
        )
        topology_pdb_text = strip_conect_records_from_pdb_text(
            preserve_long_resnames_in_pdb_text(
                topology_buffer.getvalue(), modeller.topology
            )
        )
        # The names were stamped onto the topology before the extra particles
        # were added, so what writeFile put down is already right; this only
        # un-truncates the four-character ones it cannot fit.
        atomic_write_text_group([
            (system_xml_file, XmlSerializer.serialize(system)),
            (state_xml_file, XmlSerializer.serialize(state)),
            (topology_pdb_file, topology_pdb_text),
            (minimization_report_file, json.dumps(minimization_report, indent=2)),
        ])
    except Exception as exc:  # noqa: BLE001
        result["code"] = "openmm_serialization_failed"
        result["errors"].append(
            f"Serialization failed: {type(exc).__name__}: {tail_for_agent(exc)}"
        )
        return _emit_failure(result)

    _stage("collect_provenance")
    sha256_table: Dict[str, str] = {}
    for xml_path in forcefield_xml:
        try:
            import openmmforcefields

            ff_root = Path(openmmforcefields.__file__).parent / "ffxml"
            candidate = ff_root / xml_path
            if candidate.is_file():
                digest = _hash_file(candidate)
                if digest:
                    sha256_table[xml_path] = digest
                continue
        except Exception:  # noqa: BLE001
            pass
        candidate = Path(xml_path)
        if candidate.is_file():
            digest = _hash_file(candidate)
            if digest:
                sha256_table[xml_path] = digest

    # Solvent classification for provenance / node metadata. ``implicit``
    # wins because the GB force on the System defines the regime; ``explicit``
    # tracks periodic nonbonded methods (PME / Ewald / CutoffPeriodic);
    # everything else (NoCutoff, CutoffNonPeriodic without GB) is vacuum.
    if canonical_implicit:
        solvent_type = "implicit"
    elif nonbonded_method in ("PME", "Ewald", "CutoffPeriodic"):
        solvent_type = "explicit"
    else:
        solvent_type = "vacuum"

    # Only claim a box or XML label when the assigned waters confirm it.
    result["parameters"]["water_model"] = loaded_model if solvent_type == "explicit" else None
    if solvent_type == "explicit":
        if not loaded_model:
            result["warnings"].append(
                "The assigned water model could not be verified. The topology metadata "
                "leaves parameters.water_model empty.")
        elif solvation_water_model:
            result["parameters"]["water_model_source"] = (
                f"inherited from solv node {solvation_node_id}" if solvation_node_id
                else "inherited from the solvation bundle")
        elif xml_waters == [loaded_model]:
            result["parameters"]["water_model_source"] = "named by forcefield_xml"
        else:
            result["parameters"]["water_model_source"] = "identified by the assigned water template"

    provenance: Dict[str, Any] = {
        "kind": "openmm_xml",
        "forcefield_xml": list(forcefield_xml),
        "extra_smiles": extra_smiles_pairs,
        "sha256": sha256_table,
        "method": {
            "solvent_type": solvent_type,
            "implicit_solvent": canonical_implicit,
            "nonbonded": nonbonded_method,
            "cutoff_nm": nonbonded_cutoff_nm if nonbonded_method != "NoCutoff" else None,
            "constraints": constraints,
            "rigid_water": rigid_water,
            "hmr": bool(hmr),
            "hydrogen_mass_amu": 4.0 if hmr else 1.008,
            "barostat": None,
            "includes_restraints": False,
        },
        "addExtraParticles": True,
        "pablo": {
            "used": bool(pablo_result.used_pablo),
            "auto_download": bool(pablo_result.auto_download),
            "guardrail_codes": list(pablo_result.guardrail_codes),
        },
    }
    try:
        import openmm
        provenance["openmm_version"] = openmm.version.full_version
    except Exception:  # noqa: BLE001
        pass
    try:
        from openff.toolkit import __version__ as off_ver
        provenance["openff_toolkit_version"] = off_ver
    except Exception:  # noqa: BLE001
        pass

    num_atoms = modeller.topology.getNumAtoms()
    num_residues = sum(1 for _ in modeller.topology.residues())
    system_net_charge_e = _system_net_charge_e(system)

    result.update({
        "success": True,
        "system_xml": str(system_xml_file),
        "topology_pdb": str(topology_pdb_file),
        "state_xml": str(state_xml_file),
        "minimization_report": str(minimization_report_file),
        "minimization": minimization_report["minimization"],
        "topology_validation": topology_validation,
        "topology_notes": result["topology_notes"],
        "num_atoms": num_atoms,
        "num_residues": num_residues,
        "system_net_charge_e": system_net_charge_e,
        "forcefield_provenance": provenance,
        "solvent_type": solvent_type,
        "statistics": {
            "num_atoms": num_atoms,
            "num_residues": num_residues,
        },
        "code": "openmm_system_built",
    })
    provenance["system_net_charge_e"] = system_net_charge_e

    # ``amber_metadata.json`` is the historical name of the topology metadata
    # contract consumed by MDDataBench.  Two campaign attempts completed a
    # research-mode topo node without it and became unscoreable despite having
    # a valid XML triple.  Every topology builder now emits the same envelope;
    # custom XML remains identified by provenance rather than being called an
    # Amber force field.
    result["forcefield_provenance"].setdefault(
        "openmm_xml", list(forcefield_xml))
    if _node_mode:
        from mdclaw.structure.metal_coordination import record_metal_coordination

        record_metal_coordination(result, str(topology_pdb_file), job_dir=job_dir, node_id=node_id)
    metadata_file = out_dir / "amber_metadata.json"
    result["amber_metadata"] = str(metadata_file)
    metadata_file.write_text(json.dumps(result, indent=2, default=str))

    _stage("completed")

    if _node_mode:
        from mdclaw._node import complete_node, update_job_summaries
        artifacts = {
            "system_xml": f"artifacts/{output_name}.system.xml",
            "topology_pdb": f"artifacts/{output_name}.topology.pdb",
            "state_xml": f"artifacts/{output_name}.state.xml",
            "minimization_report": f"artifacts/{output_name}.minimization_report.json",
            "topology_validation": f"artifacts/{output_name}.topology_validation.json",
            "amber_metadata": "artifacts/amber_metadata.json",
        }
        # The min/eq/prod resolver reads ``metadata.implicit_solvent``,
        # ``metadata.solvent_type``, and ``metadata.hmr`` so the run-side
        # topology guard can match build-time choices to runtime kwargs.
        # Mirror of ``build_amber_system``'s metadata stamp so curated
        # and research-mode topo nodes are interchangeable downstream.
        complete_node(
            job_dir, node_id,
            warnings=result.get("warnings") or None,
            artifacts=artifacts,
            metadata={
                "pdb_chain_map": result["parameters"].get("pdb_chain_map"),
                "metal_coordination": result.get("metal_coordination"),
                "crystal_waters": result.get("crystal_waters"),
                "system_artifact_kind": "openmm_system_xml",
                "forcefield_provenance": provenance,
                "forcefield_xml": list(forcefield_xml),
                "water_model": (
                    result["parameters"].get("water_model")
                    if solvent_type == "explicit"
                    else None
                ),
                "implicit_solvent": canonical_implicit,
                "solvent_type": solvent_type,
                "hmr": bool(hmr),
                "minimization": result.get("minimization"),
                "topology_validation": result.get("topology_validation"),
                "topology_notes": result.get("topology_notes"),
            },
        )
        update_job_summaries(
            job_dir,
            params={
                "solvation_type": solvent_type,
                "water_model": (
                    result["parameters"].get("water_model")
                    if solvent_type == "explicit"
                    else None
                ),
            },
        )

    logger.info(
        "Built OpenMM System via custom XML: %d atoms, %d residues, bundle=%s",
        num_atoms, num_residues, forcefield_xml,
    )
    return result
