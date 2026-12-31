"""Evidence shared by FEP sampling, extension, pooling and comparison."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from mdclaw._common import sha256_file
from mdclaw.fep.hybrid import STATE_A, STATE_B
from mdclaw.fep.protocol import KNOWN_PARAMETERS, RESTRAINT_PARAMETER, parameters_equivalent, protocol_parameter_names


class FepRunError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def unsupported_restraint(identity: dict, restraint) -> str | None:
    """The ABFE correction accounts only for the scheduled Boresch restraint."""
    from mdclaw.fep.abfe import ABFE_KIND

    if identity.get("kind") == ABFE_KIND and restraint:
        return ("The ABFE standard-state correction cannot account for an extra positional restraint. "
                "Sample both legs without --restraint-atoms, keeping the complex Boresch restraint.")
    return None


def _solute_hmr(system, topology, *, strict=False) -> set[bool]:
    from openmm import unit

    from mdclaw.chemistry_constants import is_water_residue

    # Rigid water retains ordinary hydrogen masses even in an HMR build.
    # Only the two mass regimes used by the builders supply HMR evidence.
    masses = set()
    for residue in topology.residues():
        if is_water_residue(residue.name, (a.element.symbol if a.element else "" for a in residue.atoms())):
            continue
        for atom in residue.atoms():
            if atom.element is None or atom.element.symbol != "H":
                continue
            mass = system.getParticleMass(atom.index).value_in_unit(unit.dalton)
            if abs(mass - 4.0) < 0.05 or abs(mass - 1.008) < 0.05:
                masses.add(mass > 2)
            elif strict:
                raise ValueError(f"unexpected solute hydrogen mass {mass} Da")
    return masses


def sampled_identity(data: dict, protocol: dict) -> dict:
    """Resolve the historical default-HMR flag without altering the source index.

    Early schema-2 writers defaulted the flag to true independently of the
    System. Only the actual non-HMR build and verified execution times can
    override it. Later writers have explicit leg_identity and stay strict.
    """
    if not (data.get("schema_version") == 2 and "leg_identity" not in data and data.get("hmr") is True):
        return leg_identity(data, protocol)
    identity = leg_identity({**data, "hmr": None}, protocol)
    if identity.get("hmr") is not False:
        identity["hmr"] = True
        return identity
    from openmm import XmlSerializer, app

    try:
        system = XmlSerializer.deserialize(Path(data["system_xml_file"]).read_text())
        topology = app.PDBFile(data["topology_pdb_file"]).topology
        if topology.getNumAtoms() != system.getNumParticles() or _solute_hmr(system, topology, strict=True) != {False}:
            raise ValueError("non-HMR masses not established")
        if not data["windows"]:
            raise ValueError("missing sampled windows")
    except Exception as exc:
        raise FepRunError("fep_windows_incompatible", f"cannot verify legacy HMR against build: {exc}") from exc
    # The shared archive reader checks the actual step count against each
    # segment's recorded time series before this leg can be consumed.
    data["legacy_hmr_default"] = True
    data["warnings"].append("Recovered the legacy HMR default from non-HMR build evidence and sample times.")
    return identity


def verify_sampling_system(identity: dict, system, topology, *, topology_hmr, requested_hmr) -> None:
    """Resolve build settings against the actual System before selecting defaults."""
    periodic = system.usesPeriodicBoundaryConditions()
    if identity.get("is_periodic", periodic) != periodic:
        raise FepRunError("fep_hybrid_topology_required", "periodicity differs from system.xml")
    identity["is_periodic"] = periodic
    masses = _solute_hmr(system, topology)
    settings = [topology_hmr, identity.get("hmr"), requested_hmr, *masses]
    known = [value for value in settings if value is not None]
    if not all(isinstance(value, bool) for value in known) or len(set(known)) > 1:
        raise FepRunError("modern_system_hmr_mismatch",
                          f"HMR disagreement: topology={topology_hmr}, manifest={identity.get('hmr')}, "
                          f"request={requested_hmr}, system.xml solute HMR={sorted(masses)}")
    identity["hmr"] = known[0] if known else False


def compare_environments(left: dict, right: dict, warnings: list[str], *, partial: bool = False) -> list[str]:
    """A missing water model alone cannot establish that a leg was in vacuum."""
    differences = []
    for key in ("solvent_type", "water_model", "is_periodic", "hmr"):
        a, b = left.get(key), right.get(key)
        if partial and (a is None or b is None):
            warnings.append(f"could not verify {key} from the partial build metadata")
        elif a != b:
            differences.append(f"{key}: {a!r} vs {b!r}")
        elif a is None and (key != "water_model" or left.get("solvent_type") == "explicit"):
            warnings.append(f"could not verify {key}: neither leg recorded it")
    return differences


def dummy_counts(manifest: dict):
    """A weaker compatibility check for pre-signature mutation builds."""
    mapping = manifest.get("mapping") or {}
    if "unique_old" in mapping and "unique_new" in mapping:
        return [len(mapping["unique_old"]), len(mapping["unique_new"])]
    summary = manifest.get("mapping_summary") or {}
    if "n_unique_old" in summary and "n_unique_new" in summary:
        return [summary["n_unique_old"], summary["n_unique_new"]]
    return None


def _protocol_digest(protocol: dict, *, schedule_only: bool = False) -> str:
    """Schedule-only evidence survives relabelling across mutation legs."""
    payload = [(w["lambda"], w["parameters"]) for w in protocol["windows"]]
    if not schedule_only:
        payload.append((protocol.get("mutation") or {}).get("label"))
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def write_manifest(files: dict, manifest: dict, protocol: dict | None = None) -> None:
    """Bind the built System and schedule in both artifacts, independent of paths."""
    manifest["system_sha256"] = sha256_file(files["system_xml"])
    if protocol is not None:
        protocol["system_sha256"] = manifest["system_sha256"]
        manifest["protocol_sha256"] = _protocol_digest(protocol)
        manifest["schedule_sha256"] = _protocol_digest(protocol, schedule_only=True)
        files["fep_protocol"].write_text(json.dumps(protocol, indent=2))
    files["hybrid_manifest"].write_text(json.dumps(manifest, indent=2, default=str))


def validate_protocol_system(protocol: dict, system) -> None:
    """Check the actual global parameters on both sides of the contract."""
    globals_ = {
        force.getGlobalParameterName(i)
        for force in system.getForces() if hasattr(force, "getNumGlobalParameters")
        for i in range(force.getNumGlobalParameters())
    }
    sampled = set(protocol_parameter_names(protocol))
    driven = globals_.intersection(KNOWN_PARAMETERS)
    if sampled != driven:
        raise FepRunError("fep_hybrid_topology_required",
                          f"system.xml and protocol disagree on global parameters: "
                          f"missing from system {sorted(sampled - driven)}, undriven {sorted(driven - sampled)}")


def _validate_endpoints(protocol: dict, initial: dict, final: dict) -> None:
    """Check the actual windows against physics and any explicit declarations."""
    windows = protocol["windows"]
    for name, window, expected in (("state_a", windows[0], initial), ("state_b", windows[-1], final)):
        declared = protocol.get(name, expected)
        actual = window["parameters"]
        if (not isinstance(declared, dict)
                or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in declared.values())
                or not parameters_equivalent(actual, expected)
                or not parameters_equivalent(declared, expected)
                or not parameters_equivalent(actual, declared)):
            raise FepRunError("fep_protocol_invalid", f"incorrect protocol endpoints: check {name} and its window")


def _validate_transformation(protocol: dict) -> None:
    """A complex leg must pay for restraining the ligand in its free energy."""
    from mdclaw.fep.abfe import ABFE_KIND, LEG_COMPLEX, LEG_SOLVENT
    from mdclaw.fep.decouple import COUPLED, DECOUPLED

    mutation = protocol.get("mutation") or {}
    transformation = protocol.get("transformation") or {}
    restrained = RESTRAINT_PARAMETER in protocol_parameter_names(protocol)
    if not (transformation or mutation.get("kind") == ABFE_KIND or restrained):
        _validate_endpoints(protocol, STATE_A, STATE_B)
        return
    leg = transformation.get("leg")
    ligand = transformation.get("ligand") or {}
    if (transformation.get("kind") != ABFE_KIND or mutation.get("kind") != ABFE_KIND
            or not ligand.get("residue_name")
            or leg not in (LEG_COMPLEX, LEG_SOLVENT) or (leg == LEG_COMPLEX) != restrained):
        raise FepRunError("fep_protocol_invalid", "inconsistent decoupling kind, leg, ligand or restraint parameter")
    initial = {**COUPLED, **({RESTRAINT_PARAMETER: 0.0} if restrained else {})}
    final = {**DECOUPLED, **({RESTRAINT_PARAMETER: 1.0} if restrained else {})}
    _validate_endpoints(protocol, initial, final)


def manifest_paths(data: dict):
    paths = []
    if data.get("hybrid_manifest_file"):
        paths.append(Path(data["hybrid_manifest_file"]))
    for key in ("system_xml_file", "fep_protocol_file", "protocol_file"):
        if data.get(key):
            paths.append(Path(data[key]).with_name("hybrid_manifest.json"))
    return [p for p in dict.fromkeys(paths) if p.is_file()]


def read_manifest(path: Path, *, system_sha256: str | None) -> dict:
    """Validate the existing build before sampling or deriving a new topology."""
    try:
        manifest = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise FepRunError("fep_hybrid_topology_required", f"cannot read {path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise FepRunError("fep_hybrid_topology_required", f"invalid manifest: {path}")
    if system_sha256 and manifest.get("system_sha256", system_sha256) != system_sha256:
        raise FepRunError("fep_hybrid_topology_required", f"{path}: system_sha256 differs from the supplied System")
    for key in ("mutation", "endpoint_validation", "dummy_relaxation", "mapping", "mapping_summary",
                "charge_correction_detail", "schedules", "ligand", "boresch", "ligand_charges"):
        if manifest.get(key) is not None and not isinstance(manifest[key], dict):
            raise FepRunError("fep_hybrid_topology_required", f"{path}: expected an object for {key}")
    mapping = manifest.get("mapping") or {}
    if any(not isinstance(mapping.get(key, []), list) for key in ("unique_old", "unique_new")):
        raise FepRunError("fep_hybrid_topology_required", f"{path}: invalid dummy mapping")
    endpoint = manifest.get("endpoint_validation") or {}
    placement = (manifest.get("dummy_relaxation") or {}).get("placement") or {}
    if (not isinstance(placement, dict) or manifest.get("success") is False or endpoint.get("passed") is False
            or endpoint.get("all_finite") is False or (placement.get("checked") and not placement.get("passed"))):
        raise FepRunError("fep_hybrid_topology_required", f"hybrid validation failed in {path}")
    # Older FEP builders recorded the solvent regime only in the topology
    # metadata. Accept it only for that builder's own adjacent manifest.
    metadata_path = path.with_name("amber_metadata.json")
    if "solvent_type" not in manifest and path.name == "hybrid_manifest.json" and metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text())
        except (OSError, ValueError) as exc:
            raise FepRunError("fep_hybrid_topology_required", f"cannot read {metadata_path}: {exc}") from exc
        if (isinstance(metadata, dict) and metadata.get("hybrid_manifest") == "artifacts/hybrid_manifest.json"
                and metadata.get("tool") in ("build_hybrid_system", "build_decoupled_system", "add_boresch_restraint")):
            manifest["solvent_type"] = metadata.get("solvent_type")
    return manifest


def leg_identity(data: dict, protocol: dict | None) -> dict:
    """Reconcile all available evidence, including relocated or legacy results.

    No sidecar takes precedence over the physical settings recorded at sampling.
    The original schedule digest remains readable for pre-existing indexes.
    """
    if not isinstance(data.get("leg_identity", {}), dict) or not isinstance(data.get("mutation") or {}, dict):
        raise FepRunError("fep_windows_incompatible", "invalid leg identity or mutation")
    identity = dict(data.get("leg_identity") or {})
    location = data.get("index_file") or data.get("protocol_file") or data.get("system_xml_file")
    code = "fep_windows_incompatible" if data.get("index_file") or data.get("leg_identity") else "fep_hybrid_topology_required"

    def record(key, value):
        if value is None:
            return
        if identity.get(key) is not None and identity[key] != value:
            raise FepRunError(code, f"conflicting {key} for {location or 'this leg'}")
        identity[key] = value

    # A report can survive the loss of both the build directory and the protocol.
    for key in ("dummy_signature", "dummy_counts", "forcefield", "water_model", "solvent_type", "is_periodic",
                "hmr", "softcore_alpha"):
        record(key, data.get(key))
    record("mutation", (data.get("mutation") or {}).get("label"))
    correction = data.get("charge_correction")
    record("charge_correction", correction.get("method") if isinstance(correction, dict) else correction)
    if protocol is not None:
        _validate_transformation(protocol)
        mutation = (protocol.get("mutation") or {}).get("label")
        record("protocol_sha256", _protocol_digest(protocol))
        record("schedule_sha256", _protocol_digest(protocol, schedule_only=True))
        record("system_sha256", protocol.get("system_sha256"))
        record("mutation", mutation)
        record("softcore_alpha", protocol.get("softcore_alpha"))
        record("schedules", protocol.get("schedules"))
        for key in ("kind", "leg", "ligand"):
            record(key, (protocol.get("transformation") or {}).get(key))
    system = data.get("system_xml_file")
    if system and Path(system).is_file():
        try:
            record("system_sha256", sha256_file(system))
        except OSError as exc:
            raise FepRunError("fep_windows_missing", f"cannot read {system}: {exc}") from exc
    for path in manifest_paths(data):
        manifest = read_manifest(path, system_sha256=identity.get("system_sha256"))
        if manifest.get("restraint_required"):
            raise FepRunError(code, f"restraint required in {path}")
        if protocol is not None and (protocol.get("transformation") or {}).get("kind") != manifest.get("kind"):
            raise FepRunError(code, f"transformation kind differs from {path}")
        for key in ("kind", "leg", "ligand", "boresch", "schedules", "system_sha256", "protocol_sha256",
                    "schedule_sha256", "dummy_signature", "forcefield", "water_model", "solvent_type", "is_periodic",
                    "hmr", "softcore_alpha", "ligand_charges"):
            record(key, manifest.get(key))
        if manifest.get("kind") and manifest.get("leg") == "complex" and not manifest.get("boresch"):
            raise FepRunError(code, f"complex leg lacks its Boresch restraint in {path}")
        record("mutation", (manifest.get("mutation") or {}).get("label"))
        record("dummy_counts", dummy_counts(manifest))
        detail = manifest.get("charge_correction_detail") or {}
        record("charge_correction", manifest.get("charge_correction") or detail.get("method") or "none")
        record("charge_correction", detail.get("method"))
        record("charge_correction_detail", detail or None)
    # A legacy report may have lost its protocol. Its own transformation
    # still has to agree with the ligand identified by the manifest.
    from mdclaw.fep.abfe import ABFE_KIND

    if identity.get("kind") == ABFE_KIND:
        ligand = identity.get("ligand")
        if not isinstance(ligand, dict) or not ligand.get("residue_name"):
            raise FepRunError(code, "missing ligand identity for decoupling")
        record("mutation", f"decouple:{ligand['residue_name']}")
        if protocol and isinstance(identity.get("schedules"), dict) and identity["schedules"]:
            from mdclaw.fep.abfe import verify_abfe_schedule
            from mdclaw.fep.protocol import ProtocolError

            try:
                verify_abfe_schedule(protocol, identity["schedules"], identity["leg"])
            except ProtocolError as exc:
                raise FepRunError(exc.code, str(exc)) from exc
    if identity.get("mutation") is not None and not isinstance(identity["mutation"], str):
        raise FepRunError(code, "mutation label must be a string")
    for key in ("charge_correction_detail", "schedules", "boresch", "ligand", "ligand_charges"):
        if identity.get(key) is not None and not isinstance(identity[key], dict):
            raise FepRunError(code, f"{location}: expected an object for {key}")
    if identity.get("charge_correction_detail"):
        record("charge_correction", identity["charge_correction_detail"].get("method"))
    if identity.get("water_model") is not None:
        record("solvent_type", "explicit")
    if identity.get("solvent_type") not in (None, "vacuum", "explicit", "implicit"):
        raise FepRunError(code, f"invalid solvent_type for {location}")
    for key in ("hmr", "is_periodic"):
        if identity.get(key) is not None and not isinstance(identity[key], bool):
            raise FepRunError(code, f"{key} must be boolean")
    identity.setdefault("dummy_signature", None)
    identity.setdefault("dummy_counts", None)
    return identity


def require_same_leg(reference: dict, other: dict, path: str, *, preparing: bool = False) -> None:
    """Protocol equivalence is checked separately with numerical tolerances."""
    for key in ("system_sha256", "dummy_signature", "dummy_counts", "mutation", "kind", "leg", "ligand",
                "charge_correction", "boresch", "forcefield", "water_model", "solvent_type", "hmr",
                "is_periodic", "softcore_alpha"):
        if preparing and key in ("hmr", "is_periodic") and reference.get(key) is None:
            # The parent settings will be checked against the System below.
            if other.get(key) is not None:
                reference[key] = other[key]
            continue
        if reference.get(key) != other.get(key):
            raise FepRunError("fep_windows_incompatible", f"{path}: missing or different {key}; use one hybrid topology")
