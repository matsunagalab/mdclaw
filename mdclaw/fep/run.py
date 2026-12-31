"""``run_fep`` — sample lambda windows of a hybrid topology (``fep`` node).

Each window is an independent equilibrium simulation of the hybrid System
with its five global parameters fixed at the window's values. Every
``sample_interval_ps`` the potential energy is re-evaluated at *all* windows
of the protocol, giving the reduced-potential matrix ``u_kn`` that
``analyze_fep`` feeds to MBAR. Windows run sequentially inside one node; a
job array covers the protocol with several ``fep`` nodes that each take a
subset via ``--lambda-indices`` and share the same ``eq`` parent.

Per-window artifacts (``artifacts/window_XX/``): ``state.xml`` (restart),
``energies.npz`` (``u_kn`` in kT, times, potential, volume), ``window.json``.
The node artifact ``fep_windows.json`` indexes them; it is rewritten after
every window so a node killed half-way still leaves a usable partial index
(``"complete": false``). For ``fep -> fep`` extension the parent node's
segments are chained into the child's index, so analysis sees the full
sample set without copying files. No artifact carries an absolute path: the
index and each ``window.json`` record paths relative to their own directory,
so the job directory can be moved or analysed from another host.

Starting a window from the equilibrated lambda=0 state: the appearing atoms
were non-interacting ghosts during ``eq``, so solvent may sit on top of them.
Each window therefore minimises briefly *at its own lambda* before the
discarded equilibration segment, which removes those overlaps before the
integrator sees them (windows continued from a parent fep node skip this).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np

from mdclaw._common import create_validation_error, sha256_file
from mdclaw._tool_meta import node_tool
from mdclaw.fep.ensemble import ensemble_settings, sampled_box, starting_box, verify_box
from mdclaw.fep.identity import (
    FepRunError, leg_identity, require_same_leg, validate_protocol_system, verify_sampling_system,
    sampled_identity, unsupported_restraint,
)
from mdclaw.fep.protocol import ProtocolError, load_protocol, parse_lambda_indices
from mdclaw.fep.samples import (
    BAR_NM3_TO_KJ_MOL, GRID_KEYS, KB_KJ_MOL_K, SamplingClock, interval_steps, sampling_digest, sampling_total,
)
from mdclaw.simulation._base import (
    WORKING_DIR,
    _resolve_topology_run_settings,
    resolve_platform_name,
)

logger = logging.getLogger(__name__)

WINDOWS_SCHEMA_VERSION = 2
START_MINIMISATION_ITERATIONS = 200


# --------------------------------------------------------------------------- #
# Index paths (relative to the index file's directory)                          #
# --------------------------------------------------------------------------- #

def _window_dirname(index: int) -> str:
    return f"window_{index:02d}"


def rel_to(path: str | Path, base: Path) -> str:
    return os.path.relpath(Path(path).resolve(), Path(base).resolve())


def resolve_index_path(rel: Optional[str], index_file: str | Path) -> Optional[Path]:
    """Absolute path of an entry recorded in a ``fep_windows.json``.

    Entries are relative to the index file's directory; absolute entries
    (schema 1) pass through unchanged.
    """
    if not rel:
        return None
    p = Path(rel)
    return p if p.is_absolute() else (Path(index_file).resolve().parent / p).resolve()


def _resolve_paths(data: dict, path: Path, keys: tuple[str, ...]) -> None:
    for key in keys:
        value = data.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError(f"{key} must be a file path")
            data[key] = str(resolve_index_path(value, path))


def _positive(value) -> bool:
    return type(value) in (int, float) and value > 0 and math.isfinite(value)


def _resolve_windows(data: dict, path: Path) -> dict[int, dict]:
    if not isinstance(data, dict) or not isinstance(data.get("windows"), dict):
        raise ValueError("expected an object with a windows object")
    _resolve_paths(data, path, ("fep_protocol_file", "system_xml_file", "topology_pdb_file", "extended_from",
                                "protocol_file"))
    if not data.get("fep_protocol_file"):
        raise ValueError("missing fep_protocol_file")
    count = data.get("n_protocol_windows")
    if count is not None and (type(count) is not int or count <= 0):
        raise ValueError("invalid n_protocol_windows")
    for name in ("lambda_indices", "carried_over_windows"):
        indices = data.get(name, [])
        if (not isinstance(indices, list)
                or any(type(i) is not int or i < 0 or (count is not None and i >= count) for i in indices)
                or len(set(indices)) != len(indices)):
            raise ValueError(f"invalid {name}")
    if "temperature_kelvin" in data and not _positive(data["temperature_kelvin"]):
        raise ValueError("invalid temperature_kelvin")
    restraint = data.get("restraint")
    if restraint is not None and (not isinstance(restraint, dict) or not isinstance(restraint.get("selection"), str)
                                  or not _positive(restraint.get("force_constant"))):
        raise ValueError("invalid restraint")
    windows = {}
    for key, record in data["windows"].items():
        if not key.isascii() or not key.isdecimal():
            raise ValueError(f"invalid window number {key!r}")
        index = int(key)
        if index in windows or (count is not None and index >= count):
            raise ValueError(f"duplicate or out-of-range window {key}")
        if (not isinstance(record, dict) or type(record.get("index", index)) is not int
                or record.get("index", index) != index):
            raise ValueError(f"invalid record or index for window {key}")
        _resolve_paths(record, path, ("state_file", "energies_file", "trajectory_file", "restarted_from"))
        segments = record.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError(f"window {key} requires a nonempty segments array")
        for segment in segments:
            if not isinstance(segment, dict) or not segment.get("energies_file"):
                raise ValueError(f"window {key} requires a segment with energies_file")
            _resolve_paths(segment, path, ("energies_file",))
            if "sampling_time_ns" in segment and not _positive(segment["sampling_time_ns"]):
                raise ValueError(f"invalid sampling_time_ns in window {key}")
        windows[index] = record
    return windows


def load_windows_index(path: str | Path) -> dict:
    """Read a ``fep_windows.json`` and resolve its paths to absolute ones.

    Returns the payload with ``windows`` as ``{int index: record}`` where
    ``state_file`` / ``energies_file`` / ``trajectory_file`` and each
    segment's ``energies_file`` are absolute. Raises ``FepRunError``
    (``fep_windows_missing``) when the file cannot be read.
    """
    try:
        path = Path(path).resolve()
        data = json.loads(path.read_text())
        data["windows"] = _resolve_windows(data, path)
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError) as exc:
        raise FepRunError(code="fep_windows_missing", message=f"cannot read {path}: {exc}") from exc
    data["index_file"] = str(path)
    return data


def load_sampled_leg(path: str | Path, hybrid_manifest_file: str | None = None, *, owners=None) -> dict:
    """Use the same parent evidence for extending samples and pooling them."""
    data = load_windows_index(path)
    if "temperature_kelvin" not in data:
        raise FepRunError("fep_windows_incompatible", f"{path}: missing sampling temperature_kelvin. "
                          "Recover the original index with its recorded temperature or repeat sampling.")
    try:
        protocol = load_protocol(data["fep_protocol_file"])
    except ProtocolError as exc:
        raise FepRunError("fep_windows_missing", f"{path}: protocol unreadable: {exc}") from exc
    count = len(protocol["windows"])
    indices = [*data["windows"], *data.get("lambda_indices", []), *data.get("carried_over_windows", [])]
    if data.get("n_protocol_windows", count) != count or any(i >= count for i in indices):
        raise FepRunError("fep_windows_incompatible", f"{path}: window numbers disagree with the protocol")
    data["hybrid_manifest_file"] = hybrid_manifest_file
    data["protocol"] = protocol
    data["warnings"] = []
    data["identity"] = sampled_identity(data, protocol)
    if reason := unsupported_restraint(data["identity"], data.get("restraint")):
        raise FepRunError("fep_windows_incompatible", reason)
    data["fixed_box_nm"] = sampled_box(data, owners=owners)
    if data.get("legacy_segments"):
        data["warnings"].append("Legacy samples lack content digests. Only recorded physical evidence was checked.")
    return data


def fep_time_budget(job_dir: str | Path, node_id: str, elapsed_s: float, time_limit_s: float) -> Optional[dict]:
    """Will this running ``fep`` node finish its windows inside the job's time limit?

    Read from the node's own ``fep_windows.json``, which is rewritten after
    every window with that window's measured ``wall_time_s``; nothing is
    estimated from the requested sampling time (on a shared GPU that guess is
    off by 5-10x). Returns ``None`` when there is nothing to judge yet (no
    finished window, not a fep node) or the node is already done.
    """
    index_file = Path(job_dir) / "nodes" / node_id / "artifacts" / "fep_windows.json"
    try:
        data = json.loads(index_file.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("complete"):
        return None
    requested = [int(i) for i in data.get("lambda_indices") or []]
    windows = data.get("windows") or {}
    walls = [float(windows[str(i)]["wall_time_s"]) for i in requested
             if isinstance(windows.get(str(i)), dict) and windows[str(i)].get("wall_time_s")]
    if not requested or not walls:
        return None
    mean = sum(walls) / len(walls)
    remaining = len(requested) - len(walls)
    # The window in progress has already spent part of its time.
    in_progress = max(0.0, min(mean, float(elapsed_s) - sum(walls)))
    needed = max(0.0, remaining * mean - in_progress)
    left = float(time_limit_s) - float(elapsed_s)
    return {
        "node_id": node_id, "windows_done": len(walls), "windows_total": len(requested),
        "mean_window_wall_time_s": round(mean, 1), "elapsed_s": round(float(elapsed_s), 1),
        "estimated_remaining_s": round(needed, 1), "time_limit_left_s": round(left, 1),
        "will_exceed_time_limit": needed > left,
        "index_file": str(index_file),
    }


# --------------------------------------------------------------------------- #
# Positional restraints (one per leg, identical in every window)                #
# --------------------------------------------------------------------------- #

def _positional_restraint_force(restraint: dict, is_periodic: bool):
    """``k*distance(r, r0)^2`` on the selected atoms, as ``run_equilibration`` does."""
    import openmm
    from openmm import unit

    distance = "periodicdistance(x, y, z, x0, y0, z0)" if is_periodic else "sqrt((x-x0)^2+(y-y0)^2+(z-z0)^2)"
    force = openmm.CustomExternalForce(f"k*{distance}^2")
    for name in ("k", "x0", "y0", "z0"):
        force.addPerParticleParameter(name)
    k = float(restraint["force_constant"]) * unit.kilojoules_per_mole / unit.nanometer ** 2
    ref = restraint["reference_positions_nm"]
    for index in restraint["atom_indices"]:
        x, y, z = (float(v) for v in ref[int(index)])
        force.addParticle(int(index), [k, x * unit.nanometer, y * unit.nanometer, z * unit.nanometer])
    return force


def resolve_restraint(*, selection: Optional[str], force_constant: float, xml_inputs, reference_state: Optional[Path],
                      chain_identity_map_file: Optional[str]) -> Optional[dict]:
    """Atom indices and reference coordinates of the leg's positional restraint.

    The reference is the equilibrated (``eq``) state every fresh window starts
    from, so the restraint is the same object in every window and in every
    ``fep -> fep`` extension of the leg. Returns ``None`` when no selection is
    requested. Raises ``FepRunError`` (``invalid_parameter_value`` /
    ``restraint_selection_empty``).
    """
    from mdclaw.simulation.restraints import RESTRAINT_SELECTIONS, select_restraint_atoms

    if not selection:
        return None
    if selection not in RESTRAINT_SELECTIONS:
        raise FepRunError(code="invalid_parameter_value",
                          message=f"restraint_atoms must be one of {list(RESTRAINT_SELECTIONS)}, got {selection!r}")
    if not isinstance(force_constant, (int, float)) or force_constant <= 0:
        raise FepRunError(code="invalid_parameter_value",
                          message=f"restraint_force_constant must be > 0 kJ/mol/nm^2, got {force_constant!r}")
    picked = select_restraint_atoms(xml_inputs.topology, selection, chain_identity_map_file=chain_identity_map_file)
    if not picked["atom_indices"]:
        raise FepRunError(code="restraint_selection_empty",
                          message=f"restraint_atoms={selection!r} matched zero atoms of the hybrid topology")
    if reference_state is not None:
        import openmm
        from openmm import unit

        state = openmm.XmlSerializer.deserialize(Path(reference_state).read_text())
        reference = np.asarray(state.getPositions(asNumpy=True).value_in_unit(unit.nanometer))
        source = "eq_state"
    else:
        from openmm import unit

        reference = np.asarray(xml_inputs.positions.value_in_unit(unit.nanometer))
        source = "topology_state"
    # Only restrained particles enter the external force. Unselected
    # positions and the order in which the selection was returned may vary.
    indices = sorted(int(i) for i in picked["atom_indices"])
    targets = hashlib.sha256(np.asarray(indices, dtype="<i8").tobytes())
    targets.update(np.asarray(reference[indices], dtype="<f8").tobytes())
    return {
        "selection": selection,
        "force_constant": float(force_constant),
        "atom_indices": indices,
        "targets_sha256": targets.hexdigest(),
        "reference_positions_nm": reference,
        "count": len(picked["atom_indices"]),
        "counts_by_component": picked.get("counts_by_component") or {},
        "selection_source": picked.get("selection_source"),
        "reference": source,
        "warnings": list(picked.get("warnings") or []),
    }


def _restraint_summary(restraint: Optional[dict]) -> Optional[dict]:
    """The index / metadata record: everything except the coordinates."""
    if not restraint:
        return None
    return {k: restraint[k] for k in ("selection", "force_constant", "count", "counts_by_component",
                                       "selection_source", "reference", "targets_sha256")}


def same_restraint(left: Optional[dict], right: Optional[dict]) -> bool:
    """Require evidence of identical harmonic targets before combining samples."""
    if not left or not right:
        return not left and not right
    return (bool(left.get("targets_sha256"))
            and left["targets_sha256"] == right.get("targets_sha256")
            and left.get("selection") == right.get("selection")
            and left.get("force_constant") == right.get("force_constant"))


# --------------------------------------------------------------------------- #
# One window                                                                    #
# --------------------------------------------------------------------------- #

def _evaluate_all_windows(context, protocol_windows: list[dict], current: dict[str, float]) -> np.ndarray:
    """Potential energy (kJ/mol) of the current configuration at every window."""
    from openmm import unit

    energies = np.empty(len(protocol_windows), dtype=float)
    for k, window in enumerate(protocol_windows):
        for name, value in window["parameters"].items():
            context.setParameter(name, value)
        energies[k] = context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(
            unit.kilojoule_per_mole)
    for name, value in current.items():
        context.setParameter(name, value)
    return energies


def sample_window(
    *,
    window: dict,
    identity: dict,
    protocol_windows: list[dict],
    xml_inputs,
    system_factory,
    out_dir: Path,
    restart_state: Optional[Path],
    minimise_start: bool,
    temperature_kelvin: float,
    pressure_bar: Optional[float],
    timestep_fs: float,
    equilibration_time_ns: float,
    sampling_time_ns: float,
    sample_interval_ps: float,
    trajectory_interval_ps: float,
    platform_name: Optional[str],
    platform_properties: dict,
    random_seed: Optional[int],
    restraint: Optional[dict] = None,
    fixed_box_nm: Optional[list] = None,
) -> dict:
    """Run one window and write its artifacts; returns the window record
    (paths absolute — the caller relativises them for the index).

    ``restraint`` (``atom_indices``, ``force_constant`` in kJ/mol/nm², and
    ``reference_positions_nm``) adds one harmonic positional restraint that
    is identical in every window of the leg: it is part of the Hamiltonian at
    every lambda, so it cancels in the reduced-potential differences MBAR
    uses, but it changes the ensemble (e.g. it holds a fold that the mutation
    would otherwise loosen during the transformation).

    A NaN during dynamics is retried once per halving of the timestep down
    to 1 fs (:func:`mdclaw.simulation.nan_retry.run_with_halved_timestep`).
    """
    import openmm
    from openmm import unit
    from openmm.app import DCDReporter

    from mdclaw._common import new_simulation
    from mdclaw.simulation.nan_retry import run_with_halved_timestep
    from mdclaw.simulation.restart import _load_state_into_simulation, _save_state_atomic

    out_dir.mkdir(parents=True, exist_ok=True)
    is_periodic = bool(xml_inputs.is_periodic)
    ensemble, pressure_bar = ensemble_settings({"pressure_bar": pressure_bar if is_periodic else None})
    params = dict(window["parameters"])
    kT = KB_KJ_MOL_K * temperature_kelvin
    pv_factor = (pressure_bar * BAR_NM3_TO_KJ_MOL) if ensemble == "NPT" else 0.0
    n_samples = int(round(sampling_time_ns * 1000.0 / sample_interval_ps))
    if n_samples < 1:
        raise FepRunError(code="invalid_parameter_value",
                          message="sampling_time_ns / sample_interval_ps gives no samples")
    outcome: dict[str, Any] = {}

    def _run(ts_fs: float) -> None:
        system = system_factory()
        if ensemble == "NPT":
            system.addForce(openmm.MonteCarloBarostat(pressure_bar * unit.bar, temperature_kelvin * unit.kelvin, 25))
        if restraint and restraint.get("atom_indices"):
            system.addForce(_positional_restraint_force(restraint, is_periodic))
        integrator = openmm.LangevinMiddleIntegrator(
            temperature_kelvin * unit.kelvin, 1.0 / unit.picosecond, ts_fs * unit.femtoseconds)
        if random_seed is not None:
            integrator.setRandomNumberSeed(int(random_seed) + int(window["index"]) + 1)
        kwargs: dict[str, Any] = {}
        if platform_name:
            kwargs["platform"] = openmm.Platform.getPlatformByName(platform_name)
            if platform_properties:
                kwargs["platformProperties"] = dict(platform_properties)
        simulation = new_simulation(xml_inputs.topology, system, integrator, **kwargs)
        platform_used = simulation.context.getPlatform().getName()

        if restart_state is not None:
            _load_state_into_simulation(
                simulation, restart_state, is_periodic=is_periodic,
                temperature_kelvin=temperature_kelvin, random_seed=random_seed)
        else:
            simulation.context.setPositions(xml_inputs.positions)
            if is_periodic and xml_inputs.box_vectors is not None:
                simulation.context.setPeriodicBoxVectors(*xml_inputs.box_vectors)
            simulation.context.setVelocitiesToTemperature(temperature_kelvin * unit.kelvin)
        cell = None
        if is_periodic and ensemble == "NVT":
            actual = simulation.context.getState().getPeriodicBoxVectors(asNumpy=True).value_in_unit(unit.nanometer)
            cell = verify_box(fixed_box_nm, actual, restart_state or "initial state")
        for name, value in params.items():
            simulation.context.setParameter(name, value)

        start_min = None
        if minimise_start:
            e0 = simulation.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
            openmm.LocalEnergyMinimizer.minimize(simulation.context, maxIterations=START_MINIMISATION_ITERATIONS)
            e1 = simulation.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
            simulation.context.setVelocitiesToTemperature(temperature_kelvin * unit.kelvin)
            start_min = {"iterations": START_MINIMISATION_ITERATIONS, "before_kj_mol": float(e0), "after_kj_mol": float(e1)}

        clock = SamplingClock.from_request(ts_fs, equilibration_time_ns, sample_interval_ps)
        t0 = time.time()
        if clock.equilibration_steps > 0:
            simulation.step(clock.equilibration_steps)
        if trajectory_interval_ps and trajectory_interval_ps > 0:
            traj_steps = interval_steps(trajectory_interval_ps, ts_fs)
            simulation.reporters.append(DCDReporter(str(out_dir / "trajectory.dcd"), traj_steps))

        u_kn = np.empty((len(protocol_windows), n_samples), dtype=float)
        potential = np.empty(n_samples, dtype=float)
        volume = np.empty(n_samples, dtype=float)
        for n in range(n_samples):
            simulation.step(clock.sample_interval_steps)
            energies = _evaluate_all_windows(simulation.context, protocol_windows, params)
            if not np.all(np.isfinite(energies)):
                raise RuntimeError(f"non-finite energy (NaN) at window {window['index']} sample {n}")
            box = simulation.context.getState().getPeriodicBoxVectors(asNumpy=True).value_in_unit(unit.nanometer)
            if cell is not None:
                verify_box(cell, box, f"window {window['index']} sample {n}")
            vol = float(abs(np.linalg.det(box))) if is_periodic else 0.0
            u_kn[:, n] = (energies + pv_factor * vol) / kT
            potential[n] = energies[window["index"]]
            volume[n] = vol
        simulation.reporters.clear()  # DCDReporter closes its file on garbage collection
        wall = time.time() - t0

        state_file = out_dir / "state.xml"
        _save_state_atomic(simulation, state_file)
        state_sha256 = sha256_file(state_file)
        digest = sampling_digest(identity, window["index"], temperature_kelvin, pressure_bar, restraint, state_sha256)
        energies_file = out_dir / "energies.npz"
        np.savez_compressed(energies_file, u_kn=u_kn, time_ps=clock.times_ps(n_samples), potential_kj_mol=potential,
                            volume_nm3=volume, lambda_index=int(window["index"]), sampling_sha256=digest,
                            **clock.grid(),
                            **({"fixed_box_nm": cell} if cell is not None else {}))
        timing = clock.record(n_samples)
        outcome.update({
            "index": int(window["index"]),
            "lambda": window.get("lambda"),
            "parameters": params,
            "ensemble": ensemble,
            "fixed_box_nm": cell,
            "platform": platform_used,
            "restarted_from": str(restart_state) if restart_state else None,
            "start_minimisation": start_min,
            **timing,
            "requested_equilibration_time_ns": float(equilibration_time_ns),
            "requested_sampling_time_ns": float(sampling_time_ns),
            "requested_sample_interval_ps": float(sample_interval_ps),
            "state_sha256": state_sha256,
            "energies_sha256": sha256_file(energies_file),
            "n_samples": int(n_samples),
            "wall_time_s": round(wall, 1),
            "ns_per_day": round(timing["steps"] * ts_fs / 1e6 / wall * 86400.0, 2) if wall > 0 else None,
            "mean_potential_kj_mol": float(potential.mean()),
            "mean_volume_nm3": float(volume.mean()) if is_periodic else None,
            "state_file": str(state_file),
            "energies_file": str(energies_file),
            "trajectory_file": str(out_dir / "trajectory.dcd") if trajectory_interval_ps else None,
        })
        del simulation, integrator, system

    retry = run_with_halved_timestep(f"fep window {window['index']}", timestep_fs, _run, log=logger)
    outcome["nan_retry"] = {"retried": retry["retried"], "attempts": retry["attempts"]} if retry["retried"] else None
    # window.json follows the same convention as the index: paths relative to
    # the file's own directory. The returned record keeps absolute paths for
    # the caller, which relativises them against the index.
    on_disk = {**outcome, **{k: rel_to(outcome[k], out_dir)
                             for k in ("state_file", "energies_file", "trajectory_file", "restarted_from")
                             if outcome.get(k)}}
    (out_dir / "window.json").write_text(json.dumps(on_disk, indent=2))
    return outcome


# --------------------------------------------------------------------------- #
# Tool                                                                          #
# --------------------------------------------------------------------------- #

def _write_index(index_file: Path, payload: dict, windows: dict[int, dict], *, complete: bool) -> None:
    base = index_file.parent
    rel_windows = {}
    for i, record in sorted(windows.items()):
        rec = dict(record)
        for key in ("state_file", "energies_file", "trajectory_file", "restarted_from"):
            if rec.get(key):
                rec[key] = rel_to(rec[key], base)
        rec["segments"] = [{**seg, "energies_file": rel_to(seg["energies_file"], base)} for seg in rec["segments"]]
        rel_windows[str(i)] = rec
    index_file.write_text(json.dumps({**payload, "complete": complete, "windows": rel_windows}, indent=2))


@node_tool(node_type="fep")
def run_fep(
    lambda_indices: Optional[str] = None,
    sampling_time_ns: float = 1.0,
    equilibration_time_ns: float = 0.1,
    sample_interval_ps: float = 1.0,
    temperature_kelvin: float = 300.0,
    pressure_bar: Optional[float] = None,
    timestep_fs: Optional[float] = None,
    hmr: Optional[bool] = None,
    trajectory_interval_ps: float = 0.0,
    restraint_atoms: Optional[str] = None,
    restraint_force_constant: float = 100.0,
    platform: str = "auto",
    device_index: Optional[str] = None,
    random_seed: Optional[int] = None,
    system_xml_file: Optional[str] = None,
    topology_pdb_file: Optional[str] = None,
    state_xml_file: Optional[str] = None,
    fep_protocol_file: Optional[str] = None,
    restart_from: Optional[str] = None,
    restart_windows_file: Optional[str] = None,
    output_dir: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """Sample one or more lambda windows of a hybrid topology.

    Node mode (``fep`` node under an ``eq`` or ``fep`` parent) resolves the
    hybrid XML triple, ``fep_protocol.json`` and the equilibrated restart
    state from the DAG. With a ``fep`` parent the same windows continue from
    that node's per-window states and the new samples are chained to the
    parent's (extension); pass ``--lambda-indices`` for a subset of *those*
    windows. To recover the windows of a failed / killed fep node, create a
    new fep node under the same ``eq`` parent and pass its partial index as
    ``--restart-windows-file``: windows it contains are continued, the
    others start from the eq state. Parent windows that are not re-sampled are
    carried into the new index unchanged, so the leaf always covers every
    window sampled so far.

    Args:
        lambda_indices: Windows to run: ``"all"`` (default; or the parent
            fep node's set when extending), ``"0-6"``, ``"0,3,7"``.
        sampling_time_ns: Production sampling per window (after
            ``equilibration_time_ns`` of discarded relaxation at that lambda;
            use ``--equilibration-time-ns 0`` when extending).
        sample_interval_ps: Interval between reduced-potential evaluations.
            Every sample costs one energy evaluation per protocol window
            (21 by default), so 1 ps at 4 fs is ~8 % overhead; halving the
            interval doubles that.
        temperature_kelvin / pressure_bar: Ensemble. ``pressure_bar`` omitted
            follows the eq node (NPT pressure, or NVT); ``0`` forces NVT.
        timestep_fs / hmr: Inherited from the topology (4 fs with HMR).
        trajectory_interval_ps: ``> 0`` writes ``trajectory.dcd`` per window
            (off by default; ddG needs only energies).
        restraint_atoms / restraint_force_constant: Optional harmonic
            positional restraint (``solute_heavy``, ``CA``, ``backbone``,
            ``heavy``; kJ/mol/nm²) on the equilibrated coordinates, the same
            in every window of the leg. Use it to hold a fold whose mutation
            would otherwise relax during the transformation; an extension
            inherits (and may not change) the parent's restraint.
        platform / device_index / random_seed: as ``run_production``.
        system_xml_file / topology_pdb_file / state_xml_file /
            fep_protocol_file / restart_from: explicit inputs outside node
            mode.
        restart_windows_file: ``fep_windows.json`` (complete or partial) whose
            windows are continued instead of starting from ``restart_from``.

    Returns:
        Dict with ``fep_windows`` (index file), per-window ``windows``
        records, ``lambda_indices`` (sampled here), ``carried_over_windows``
        (copied from the parent index), timing, and ``code`` on failure
        (``fep_hybrid_topology_required``, ``fep_lambda_index_invalid``,
        ``fep_protocol_invalid``, ``fep_windows_missing``,
        ``invalid_parameter_value``, ``fep_sampling_failed``). A sampling
        failure also reports ``fep_windows`` (the partial index, always on
        disk), ``indexed_windows`` (every window that index lists) and
        ``sampled_windows`` (the subset this node finished).
    """
    _call = dict(locals())
    from mdclaw._node import fail_tool

    result: dict = {"success": False, "tool": "run_fep", "errors": [], "warnings": [], "windows": []}
    node_mode = bool(job_dir and node_id)

    def _fail(code: str, message: str, details: Optional[dict] = None, **extra) -> dict:
        # ``details`` is a whole error dict (create_validation_error): it has
        # its own code / message, which cannot be splatted next to ours.
        extra = {k: v for k, v in {**(details or {}), **extra}.items()
                 if k not in ("success", "code", "message", "errors", "warnings")}
        return fail_tool(result, code, message, job_dir=job_dir, node_id=node_id, extra=extra or None)

    # --- argument checks that must not spend the node ---------------------
    for name, value, lo in (("sampling_time_ns", sampling_time_ns, 0.0), ("sample_interval_ps", sample_interval_ps, 0.0),
                            ("equilibration_time_ns", equilibration_time_ns, -1e-12), ("temperature_kelvin", temperature_kelvin, 0.0)):
        if type(value) not in (int, float) or not math.isfinite(value) or value <= lo:
            return _fail(code="invalid_parameter_value", message=f"{name} must be > {max(lo, 0.0):g}, got {value!r}")
    if int(round(sampling_time_ns * 1000.0 / sample_interval_ps)) < 1:
        return _fail(code="invalid_parameter_value", message=
                     f"sampling_time_ns={sampling_time_ns} at sample_interval_ps={sample_interval_ps} gives no samples")
    try:
        platform_name, platform_properties = resolve_platform_name(platform, device_index)
    except ValueError as exc:
        return _fail(code="invalid_parameter_value", message=str(exc))

    # --- DAG resolution ---------------------------------------------------
    eq_final_ensemble = eq_pressure_bar = topology_hmr = chain_identity_map_file = None
    if node_mode:
        from mdclaw._node import begin_node, resolve_node_inputs, validate_node_execution_context

        explicit = {key: _call[key] for key in ("system_xml_file", "topology_pdb_file", "state_xml_file",
                                                 "fep_protocol_file", "restart_from") if _call[key]}
        inputs = resolve_node_inputs(job_dir, node_id, "fep", explicit_paths=explicit)
        if "input_resolution_error" in inputs:
            # Nothing ran: the node stays pending (same as analyze_fep) so the
            # DAG can be fixed and the same node run again.
            err = inputs["input_resolution_error"]
            code = inputs.get("input_resolution_code") or (
                "fep_hybrid_topology_required" if explicit else "input_resolution_blocked")
            return _fail(
                code=code, message=err,
                details=create_validation_error(
                    "job_dir/node_id", err,
                    expected="fep node under an eq (or one fep) node of an alchemical topology "
                    "(build_hybrid_system, or build_decoupled_system / add_boresch_restraint)",
                    actual=f"job_dir={job_dir}, node_id={node_id}",
                    context_extra={"input_resolution_errors": inputs.get("input_resolution_errors", [])},
                    code=code,
                ),
            )
        # A sibling may supply a partial index. A child extends only its own parent.
        parent_index = inputs.get("fep_parent_windows_file")
        if parent_index and restart_windows_file and Path(restart_windows_file).resolve() != Path(parent_index).resolve():
            return _fail("fep_windows_incompatible", "Omit --restart-windows-file to extend this node's FEP parent.")
        system_xml_file = inputs.get("system_xml_file")
        topology_pdb_file = inputs.get("topology_pdb_file")
        state_xml_file = inputs.get("state_xml_file")
        fep_protocol_file = inputs.get("fep_protocol_file")
        restart_from = inputs.get("restart_from")
        restart_windows_file = parent_index or restart_windows_file
        eq_final_ensemble = inputs.get("eq_final_ensemble")
        eq_pressure_bar = inputs.get("eq_pressure_bar")
        topology_hmr = inputs.get("topology_hmr")
        chain_identity_map_file = inputs.get("chain_identity_map_file")
    if not (system_xml_file and topology_pdb_file and fep_protocol_file):
        return _fail(code="fep_hybrid_topology_required", message=
                     "the hybrid XML triple and fep_protocol.json are required "
                     "(node mode under build_hybrid_system, or explicit paths)")

    # --- protocol, parent windows, window selection -----------------------
    parent_windows: dict[int, dict] = {}
    parent_index_meta: dict = {}
    try:
        protocol = load_protocol(fep_protocol_file)
        protocol_windows = protocol["windows"]
        identity = leg_identity({"system_xml_file": system_xml_file, "fep_protocol_file": fep_protocol_file,
                                 "hybrid_manifest_file": inputs.get("hybrid_manifest_file") if node_mode else None}, protocol)
        if reason := unsupported_restraint(identity, restraint_atoms):
            from mdclaw.node.failure import condition_recovery

            return _fail("invalid_parameter_value", reason,
                         **condition_recovery(job_dir, node_id, "restraint_atoms", reason))
        if restart_windows_file:
            try:
                parent_index_meta = load_sampled_leg(restart_windows_file)
                result["warnings"].extend(parent_index_meta["warnings"])
                # The child's single index describes every inherited segment.
                # A nearby schedule can be compared, but cannot relabel them.
                if identity["protocol_sha256"] != parent_index_meta["identity"]["protocol_sha256"]:
                    raise FepRunError("fep_windows_incompatible", f"{restart_windows_file}: different lambda protocol or mutation")
                require_same_leg(identity, parent_index_meta["identity"], restart_windows_file, preparing=True)
            except FepRunError as exc:
                if node_mode and inputs.get("fep_parent_windows_file"):
                    return _fail(exc.code, str(exc), retry_same_node=False,
                                 next_action="Create a new fep node under a compatible completed fep or eq parent.")
                return _fail(exc.code, str(exc), next_action="Supply a valid compatible fep_windows.json or omit --restart-windows-file.")
            parent_windows = parent_index_meta["windows"]
        extending = bool(node_mode and inputs.get("fep_parent_windows_file"))
        if lambda_indices in (None, "", "all") and extending:
            # fep -> fep extension: the parent's set, unless the user narrows it.
            indices = sorted(parent_windows)
        else:
            indices = parse_lambda_indices(lambda_indices, len(protocol_windows))
        # Only windows that are continued need a restart state; carried-over
        # windows retain the cell alongside their energies in new indexes.
        for i in indices:
            rec = parent_windows.get(i)
            if rec is not None and not (rec.get("state_file") and Path(rec["state_file"]).is_file()):
                raise FepRunError(code="fep_windows_missing",
                                  message=f"window {i} of {restart_windows_file} has no restart state.xml; "
                                  "it cannot be continued (drop it from --lambda-indices to carry it over as is)")
        if extending:
            outside = [i for i in indices if i not in parent_windows]
            if outside:
                raise FepRunError(code="fep_lambda_index_invalid",
                                  message=f"windows {outside} are not in the parent fep node "
                                  f"({sorted(parent_windows)}); a fep -> fep child extends its parent's windows only. "
                                  "Sample new windows in a sibling node under the eq parent.")
    except (ProtocolError, FepRunError) as exc:
        if exc.code == "fep_protocol_invalid":
            if node_mode:
                return _fail(exc.code, str(exc), retry_same_node=False,
                             next_action="Create a new fep branch under an equilibrated topology with a valid protocol.")
            return _fail(exc.code, str(exc), next_action="Supply the original protocol matching the System or rebuild the topology.")
        return _fail(exc.code, str(exc))

    # --- hybrid System ----------------------------------------------------
    from mdclaw.simulation.xml_contract import _deserialize_xml_system, _load_xml_topology_inputs

    try:
        xml_inputs = _load_xml_topology_inputs(
            system_xml_file=system_xml_file, topology_pdb_file=topology_pdb_file, state_xml_file=state_xml_file)
        system = _deserialize_xml_system(xml_inputs)
        validate_protocol_system(protocol, system)
        verify_sampling_system(identity, system, xml_inputs.topology, topology_hmr=topology_hmr, requested_hmr=hmr)
        hmr, _implicit, timestep_fs = _resolve_topology_run_settings(
            hmr=hmr, implicit_solvent=None, topology_hmr=identity["hmr"], timestep_fs=timestep_fs)
        # A nonperiodic OpenMM State also serializes placeholder vectors.
        xml_inputs.is_periodic = identity["is_periodic"]
        if xml_inputs.is_periodic and xml_inputs.box_vectors is None:
            xml_inputs.box_vectors = system.getDefaultPeriodicBoxVectors()
        del system
    except FepRunError as exc:
        if exc.code == "modern_system_hmr_mismatch":
            return _fail(exc.code, str(exc), next_action="Omit --hmr to inherit the build setting. If the topology "
                         "and masses disagree, rebuild the hybrid topology before sampling.")
        return _fail(exc.code, str(exc))
    except Exception as exc:  # noqa: BLE001
        return _fail(code="fep_hybrid_topology_required", message=f"could not load the hybrid XML triple: {type(exc).__name__}: {exc}")

    if not _positive(timestep_fs):
        return _fail("invalid_parameter_value", "timestep_fs must be finite and positive")
    actual_interval = interval_steps(sample_interval_ps, timestep_fs) * timestep_fs / 1000
    if not math.isclose(actual_interval, sample_interval_ps, rel_tol=1e-12):
        message = (f"Sample interval {sample_interval_ps:g} ps rounds to {actual_interval:g} ps at "
                   f"{timestep_fs:g} fs. Sample count is preserved and times report executed steps.")
        logger.warning(message)
        result["warnings"].append(message)

    # --- ensemble -------------------------------------------------------
    if pressure_bar is None:
        if eq_final_ensemble == "NPT":
            pressure_bar = float(eq_pressure_bar) if eq_pressure_bar else 1.0
        elif eq_final_ensemble == "NVT":
            pressure_bar = None
        elif "pressure_bar" in parent_index_meta or parent_index_meta.get("ensemble"):
            pressure_bar = parent_index_meta.get("pressure_bar")
        else:
            pressure_bar = 1.0
            result["warnings"].append("eq ensemble unknown; sampling NPT at 1 bar (pass --pressure-bar 0 for NVT).")
    if pressure_bar is not None and not xml_inputs.is_periodic:
        pressure_bar = None  # vacuum: no box to couple a barostat to
    try:
        ensemble, pressure_bar = ensemble_settings({"pressure_bar": pressure_bar})
        if parent_index_meta and ensemble_settings(parent_index_meta) != (ensemble, pressure_bar):
            return _fail("fep_windows_incompatible", "parent ensemble or pressure_bar differs. Match --pressure-bar.")
    except FepRunError as exc:
        return _fail(exc.code, str(exc))
    parent_t = parent_index_meta.get("temperature_kelvin")
    if parent_t is not None and float(parent_t) != float(temperature_kelvin):
        return _fail(code="fep_windows_incompatible",
                     message=f"the parent windows were sampled at {parent_t} K, this node would use {temperature_kelvin} K; "
                     "one index chains one temperature — match --temperature-kelvin")

    # --- positional restraint (one per leg) ---------------------------------
    parent_restraint = (parent_index_meta or {}).get("restraint") or None
    if restraint_atoms is None and parent_restraint:
        # An extension keeps the parent's Hamiltonian; the flags need not be repeated.
        restraint_atoms = parent_restraint.get("selection")
        restraint_force_constant = float(parent_restraint.get("force_constant") or restraint_force_constant)
    eq_restart = Path(restart_from) if restart_from else None
    if eq_restart is not None and not eq_restart.is_file():
        return _fail(code="file_not_found", message=f"restart state not found: {eq_restart}")
    try:
        fixed_box_nm = starting_box(xml_inputs, ensemble, parent_index_meta, indices, eq_restart)
        restraint = resolve_restraint(selection=restraint_atoms, force_constant=restraint_force_constant,
                                      xml_inputs=xml_inputs, reference_state=eq_restart,
                                      chain_identity_map_file=chain_identity_map_file)
    except FepRunError as exc:
        return _fail(exc.code, str(exc))
    if parent_index_meta and not same_restraint(parent_restraint, restraint):
        return _fail(code="fep_windows_incompatible",
                     message="The positional restraint differs from the parent or its targets are unverified. "
                     "Use the same selection, force constant and equilibrium reference, or sample a new leg.")
    if restraint:
        result["warnings"].extend(restraint["warnings"])

    # --- node context -----------------------------------------------------
    from mdclaw.simulation.run_guard import context_refusal, md_preflight

    if node_mode:

        actual = {
            # Echo the user's own spelling ("0-6") so a declared condition
            # written the same way matches; the resolved list is recorded
            # in metadata.
            "lambda_indices": (str(lambda_indices) if lambda_indices not in (None, "", "all")
                               else ",".join(str(i) for i in indices)),
            "sampling_time_ns": sampling_time_ns,
            "equilibration_time_ns": equilibration_time_ns,
            "sample_interval_ps": sample_interval_ps,
            "temperature_kelvin": temperature_kelvin,
            "pressure_bar": pressure_bar,
            "timestep_fs": timestep_fs,
            "hmr": hmr,
            "restraint_atoms": restraint_atoms,
            "restraint_force_constant": restraint_force_constant if restraint_atoms else None,
            "platform": platform,
            "random_seed": random_seed,
        }
        ctx = validate_node_execution_context(job_dir, node_id, "fep", actual_conditions=actual)
        if not ctx["success"]:
            return context_refusal(run_fep, _call, job_dir, node_id, ctx, actual, keep_pending=True)
    # Apply device policy for both direct and workflow calls before writing artifacts.
    refusal = md_preflight(run_fep, _call, job_dir, node_id)
    if refusal is not None:
        return refusal
    if node_mode:
        out_dir = (Path(job_dir) / "nodes" / node_id / "artifacts").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        begin_node(job_dir, node_id)
    else:
        from mdclaw._common import create_unique_subdir

        out_dir = create_unique_subdir(Path(output_dir) if output_dir else WORKING_DIR, "fep").resolve()
    result["output_dir"] = str(out_dir)

    if eq_restart is None and not parent_windows:
        result["warnings"].append(
            "No equilibrated restart state: windows start from the topology state.xml with fresh velocities.")
    fresh = [i for i in indices if i not in parent_windows]
    if fresh and equilibration_time_ns < 0.05:
        result["warnings"].append(
            f"windows {fresh} start from the eq state and are minimised at their lambda first, which removes the "
            f"thermal energy of the whole box; equilibration_time_ns={equilibration_time_ns} leaves little time to "
            "re-heat before sampling. Use >= 0.1 ns for windows that do not continue a fep parent.")

    # --- sample ---------------------------------------------------------
    index_file = out_dir / "fep_windows.json"
    index_payload = {
        "schema_version": WINDOWS_SCHEMA_VERSION,
        "leg_identity": identity,
        "fixed_box_nm": fixed_box_nm,
        "node_id": node_id,
        "fep_protocol_file": rel_to(fep_protocol_file, out_dir),
        "system_xml_file": rel_to(xml_inputs.system_xml_path, out_dir),
        "topology_pdb_file": rel_to(xml_inputs.topology_pdb_path, out_dir),
        "n_protocol_windows": len(protocol_windows),
        "lambda_indices": indices,
        "temperature_kelvin": float(temperature_kelvin),
        "pressure_bar": pressure_bar,
        "ensemble": ensemble,
        "timestep_fs": float(timestep_fs),
        "hmr": bool(hmr),
        "extended_from": rel_to(parent_index_meta["index_file"], out_dir) if parent_index_meta else None,
        "restraint": _restraint_summary(restraint),
        # Parent windows this node does not re-sample are copied into its index
        # unchanged, so the leaf of a chain always lists every window sampled
        # so far (a partial recovery or a narrowed extension stays analysable
        # from the leaf alone).
        "carried_over_windows": sorted(i for i in parent_windows if i not in indices),
    }
    windows_index: dict[int, dict] = {i: dict(rec) for i, rec in parent_windows.items() if i not in indices}
    # Written before the first window and after every window: whatever is
    # in the index (carried-over or freshly sampled) is on disk when a window
    # fails, so the failure result never points at a file that does not exist.
    _write_index(index_file, index_payload, windows_index, complete=False)
    t_start = time.time()
    for i in indices:
        window = protocol_windows[i]
        parent = parent_windows.get(i)
        restart_state = Path(parent["state_file"]) if parent else eq_restart
        logger.info("run_fep: window %d/%d (lambda=%s)%s", i, len(protocol_windows), window.get("lambda"),
                    " continuing" if parent else "")
        try:
            record = sample_window(
                window=window, identity=identity, protocol_windows=protocol_windows, xml_inputs=xml_inputs,
                system_factory=lambda: _deserialize_xml_system(xml_inputs), out_dir=out_dir / _window_dirname(i),
                restart_state=restart_state, minimise_start=parent is None,
                temperature_kelvin=temperature_kelvin, pressure_bar=pressure_bar, timestep_fs=timestep_fs,
                equilibration_time_ns=equilibration_time_ns, sampling_time_ns=sampling_time_ns,
                sample_interval_ps=sample_interval_ps, trajectory_interval_ps=trajectory_interval_ps,
                platform_name=platform_name, platform_properties=platform_properties, random_seed=random_seed,
                restraint=restraint, fixed_box_nm=index_payload["fixed_box_nm"],
            )
        except Exception as exc:  # noqa: BLE001
            code = exc.code if isinstance(exc, FepRunError) else "fep_sampling_failed"
            # indexed_windows = everything the partial index lists (carried-over
            # plus sampled here); sampled_windows = the ones this node ran.
            return _fail(code, f"window {i} failed: {type(exc).__name__}: {exc}",
                         indexed_windows=sorted(windows_index),
                         sampled_windows=[w["index"] for w in result["windows"]],
                         fep_windows=str(index_file))
        index_payload["fixed_box_nm"] = record.get("fixed_box_nm")
        segments = list(parent.get("segments", [])) if parent else []
        segments.append({
            "node_id": node_id, "energies_file": record["energies_file"],
            "energies_sha256": record["energies_sha256"], "state_sha256": record["state_sha256"],
            **{key: record[key] for key in (*GRID_KEYS, "steps", "n_samples", "sample_interval_ps",
                                            "sampling_time_ns", "equilibration_time_ns")},
        })
        total = sampling_total(segments)
        windows_index[i] = {**record, "segments": segments, "total_sampling_time_ns": total}
        result["windows"].append(record)
        result["platform"] = record["platform"]
        # Partial index after every window: a node killed by the scheduler
        # still leaves its finished windows recoverable (--restart-windows-file).
        _write_index(index_file, index_payload, windows_index, complete=False)

    _write_index(index_file, index_payload, windows_index, complete=True)
    retried = [w["index"] for w in result["windows"] if w.get("nan_retry")]
    if retried:
        result["warnings"].append(f"windows {retried} hit a NaN and were rerun at a halved timestep; "
                                  "their samples are valid but slower")
    result.update({
        "success": True,
        "fep_windows": str(index_file),
        "lambda_indices": indices,
        "n_protocol_windows": len(protocol_windows),
        "ensemble": ensemble,
        "pressure_bar": pressure_bar,
        "temperature_kelvin": float(temperature_kelvin),
        "timestep_fs": float(timestep_fs),
        "hmr": bool(hmr),
        "extended_from_fep": bool(parent_windows),
        "carried_over_windows": index_payload["carried_over_windows"],
        "restraint": _restraint_summary(restraint),
        "wall_time_s": round(time.time() - t_start, 1),
    })
    if node_mode:
        from mdclaw._node import complete_node

        def uniform_value(key):
            values = {w[key] for w in result["windows"]}
            return values.pop() if len(values) == 1 else None

        complete_node(
            job_dir, node_id,
            artifacts={"fep_windows": "artifacts/fep_windows.json"},
            metadata={
                "tool": "run_fep",
                "lambda_indices": indices,
                "n_protocol_windows": len(protocol_windows),
                "sampling_time_ns": uniform_value("sampling_time_ns"),
                "equilibration_time_ns": uniform_value("equilibration_time_ns"),
                "sample_interval_ps": uniform_value("sample_interval_ps"),
                "requested_sampling_time_ns": float(sampling_time_ns),
                "requested_equilibration_time_ns": float(equilibration_time_ns),
                "requested_sample_interval_ps": float(sample_interval_ps),
                "temperature_kelvin": float(temperature_kelvin),
                "pressure_bar": pressure_bar,
                "ensemble": ensemble,
                "timestep_fs": float(timestep_fs),
                "hmr": bool(hmr),
                "platform": result.get("platform"),
                "extended_from_fep": bool(parent_windows),
                "carried_over_windows": index_payload["carried_over_windows"],
                "restraint_atoms": restraint_atoms,
                "restraint_force_constant": float(restraint_force_constant) if restraint_atoms else None,
                "restraint_count": restraint["count"] if restraint else 0,
                "ns_per_day": [w.get("ns_per_day") for w in result["windows"]],
            },
            warnings=result["warnings"],
        )
    return result


__all__ = ["FepRunError", "load_windows_index", "rel_to", "resolve_index_path", "resolve_restraint", "run_fep",
           "sample_window"]
