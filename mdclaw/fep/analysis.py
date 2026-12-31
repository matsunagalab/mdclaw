"""``analyze_fep`` (MBAR over the windows of one leg) and ``estimate_ddg``.

``analyze_fep`` is an ``analyze`` node whose parents are ``fep`` nodes of one
job. It gathers every window's reduced-potential matrix (following the
``fep -> fep`` segment chain recorded in ``fep_windows.json``), discards the
initial part of each window, subsamples to statistically independent frames,
and runs MBAR. The result is the free energy of the wild type -> mutant
transformation *in that environment* (folded protein, or the capped
tripeptide standing in for the unfolded state).

``estimate_ddg`` is the ``comparison`` analyze node over the two legs'
``analyze_fep`` nodes: it checks that both legs sampled the same mutation
under the same protocol / force field / ensemble, subtracts them,
``ddG = dG(folded) - dG(unfolded)``, and records the result on the node.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Optional

import numpy as np

from mdclaw._common import ensure_directory
from mdclaw._tool_meta import node_tool
from mdclaw.fep.ensemble import archive_identity, compare_ensembles, energy_archive, ensemble_settings, verify_box
from mdclaw.fep.identity import FepRunError, compare_environments, manifest_paths, leg_identity, require_same_leg
from mdclaw.fep.protocol import PHASE_BOUNDS, ProtocolError, load_protocol, protocols_equivalent, schedules_equivalent
from mdclaw.fep.run import load_sampled_leg, same_restraint
from mdclaw.fep.samples import KB_KJ_MOL_K

logger = logging.getLogger(__name__)

_KJ_PER_KCAL = 4.184
MIN_NEIGHBOUR_OVERLAP = 0.03


class FepAnalysisError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parent_recovery(node_mode: bool, *, comparison: bool = False) -> dict:
    """A different set of completed parents needs a new analysis node."""
    advice = ("If a legacy result lacks is_periodic or temperature_kelvin, rerun analyze_fep on its original windows "
              "with the matching System XML before comparing legs. " if comparison else "")
    if node_mode:
        return {"retry_same_node": False,
                "next_action": advice + "Select compatible completed parents, repeating sampling if necessary, "
                               "and create a new analyze node with those parents."}
    return {"next_action": advice + "Supply valid compatible input files from the same physical protocol."}


# --------------------------------------------------------------------------- #
# Window collection                                                             #
# --------------------------------------------------------------------------- #

def collect_windows(window_index_files: list[str], *, hybrid_manifest_file: Optional[str] = None) -> dict:
    """Merge the ``fep_windows.json`` files of several fep nodes.

    Returns ``{"protocol", "protocol_file", "phase_partition", "temperature_kelvin",
    "pressure_bar", "ensemble", "n_protocol_windows", "windows": {index:
    [segment, ...]}, "sources"}``. The same index appearing in two parents
    (independent replicas) pools its segments. Paths are resolved relative to
    each index file (:func:`mdclaw.fep.run.load_windows_index`); protocols are
    compared by content, ensembles (temperature, pressure) must match because
    the reduced potential carries ``pV/kT``.
    """
    merged: dict[int, list[dict]] = {}
    reference: Optional[dict] = None
    protocol: Optional[dict] = None
    phase_partition = {}
    sources = []
    owners = {}
    warnings: list[str] = []
    for path in window_index_files:
        try:
            data = load_sampled_leg(path, hybrid_manifest_file, owners=owners)
            if reference is not None:
                require_same_leg(reference["identity"], data["identity"], path)
                if (reference["fixed_box_nm"] is None) != (data["fixed_box_nm"] is None):
                    raise FepRunError("fep_windows_incompatible", f"{path}: different or missing fixed NVT box")
                if data["fixed_box_nm"] is not None:
                    verify_box(reference["fixed_box_nm"], data["fixed_box_nm"], path)
        except FepRunError as exc:
            raise FepAnalysisError(code=exc.code, message=str(exc)) from exc
        warnings.extend(w for w in data["warnings"] if w not in warnings)
        sources.append({"file": data["index_file"], "node_id": data.get("node_id"),
                        "lambda_indices": data.get("lambda_indices"), "complete": data.get("complete", True)})
        if not data.get("complete", True):
            logger.warning("%s is a partial index (run_fep did not finish); using its finished windows", path)
        this_protocol = data["protocol"]
        if reference is None:
            reference, protocol = data, this_protocol
            phase_partition = _phase_partition(protocol)
        else:
            if not protocols_equivalent(protocol, this_protocol):
                raise FepAnalysisError(
                    code="fep_windows_incompatible",
                    message=f"{path} was sampled with a different lambda protocol than {reference['index_file']}; "
                    "analyze one hybrid topology at a time")
            # Phase labels describe a breakdown, not the sampled Hamiltonians.
            # A disagreement invalidates only the breakdown, in either order.
            if phase_partition != _phase_partition(this_protocol):
                phase_partition = {}
            if abs(data["temperature_kelvin"] - reference["temperature_kelvin"]) > 1e-6:
                raise FepAnalysisError(code="fep_windows_incompatible", message=f"{path} was sampled at a different temperature")
            if ensemble_settings(data) != ensemble_settings(reference):
                raise FepAnalysisError(
                    code="fep_windows_incompatible",
                    message=f"{path} was sampled at pressure_bar={data.get('pressure_bar')} ({data.get('ensemble')}) but "
                    f"{reference['index_file']} at {reference.get('pressure_bar')}; the reduced potential includes pV/kT, "
                    "so NPT and NVT windows cannot be pooled")
            if not same_restraint(data.get("restraint"), reference.get("restraint")):
                raise FepAnalysisError(
                    code="fep_windows_incompatible",
                    message=f"{path} was sampled with restraint {data.get('restraint')} but {reference['index_file']} with "
                    f"{reference.get('restraint')}; one leg has one Hamiltonian")
        for key, record in data["windows"].items():
            merged.setdefault(int(key), []).extend(record.get("segments") or [])
    if not merged or reference is None:
        raise FepAnalysisError(code="fep_windows_missing", message="no windows found in the fep parents")
    # A fep -> fep child's index already chains its parent's segments. When
    # the analyze node is parented to both (against the advice in
    # skills/md-fep/windows.md) the same energies.npz would enter MBAR twice
    # and shrink the error estimate. A verified digest also identifies a
    # copied file. Older unbound archives can only be deduplicated by inode.
    n_dup = 0
    for k, segments in merged.items():
        seen: set[str | tuple[int, int]] = set()
        unique = []
        for seg in segments:
            try:
                key = seg.get("energies_sha256") or archive_identity(Path(seg["energies_file"]))
            except OSError as exc:
                raise FepAnalysisError(code="fep_windows_missing", message=str(exc)) from exc
            if key in seen:
                n_dup += 1
                continue
            seen.add(key)
            unique.append(seg)
        merged[k] = unique
    if n_dup:
        warnings.append(
            f"{n_dup} segment(s) were listed by more than one parent index (a fep node and its extension child); "
            "each was counted once. Parent the analyze node to the leaf of each fep chain only.")
    paths = manifest_paths(reference)
    return {
        "warnings": warnings,
        "protocol": protocol,
        "phase_partition": phase_partition,
        "protocol_file": reference.get("fep_protocol_file"),
        "identity": reference["identity"],
        "hybrid_manifest_file": str(paths[0]) if paths else None,
        "temperature_kelvin": float(reference["temperature_kelvin"]),
        "pressure_bar": reference.get("pressure_bar"),
        "ensemble": reference.get("ensemble"),
        "restraint": reference.get("restraint"),
        "n_protocol_windows": len(protocol["windows"]),
        "windows": merged,
        "sources": sources,
    }


def _load_segment(seg: dict, own_index: int, n_states: int, discard_fraction: float) -> np.ndarray:
    """One segment's ``u_kn`` with the first ``discard_fraction`` dropped
    (each restart re-equilibrates a little)."""
    path = seg.get("energies_file")
    if not path or not Path(path).is_file():
        raise FepAnalysisError(code="fep_windows_missing", message=f"energies file missing for a segment: {path}")
    try:
        with energy_archive(Path(path), own_index, n_states, seg) as (_, u):
            return u[:, int(math.floor(u.shape[1] * discard_fraction)):]
    except FepRunError as exc:
        raise FepAnalysisError(exc.code, str(exc)) from exc


def _subsample(u_k: np.ndarray, own_index: int, timeseries) -> tuple[np.ndarray, dict]:
    """Statistically independent subset of one *contiguous* time series,
    using the window's own reduced potential."""
    series = u_k[own_index]
    if series.size < 10:
        return u_k, {"g": 1.0, "n_used": int(series.size)}
    try:
        t0, g, _neff = timeseries.detect_equilibration(series)
        indices = timeseries.subsample_correlated_data(series[t0:], g=g)
        indices = [int(t0) + int(i) for i in indices]
    except Exception:  # noqa: BLE001 - fall back to the full set
        return u_k, {"g": 1.0, "n_used": int(series.size), "subsampling": "failed"}
    if len(indices) < 5:
        return u_k, {"g": float(g), "n_used": int(series.size), "subsampling": "too_few_kept"}
    return u_k[:, indices], {"g": float(g), "t0": int(t0), "n_used": len(indices)}


def _window_samples(segments: list[dict], own_index: int, n_states: int, discard_fraction: float,
                    subsample: bool, timeseries) -> tuple[np.ndarray, dict]:
    """Load, discard, subsample each segment *separately*, then pool.

    Segments are separate trajectories (an extension continues from the
    parent's last frame, replicas are unrelated), so equilibration detection
    and the statistical inefficiency are computed per segment; concatenating
    first would let ``detect_equilibration`` discard a whole replica.
    """
    blocks, per_segment = [], []
    n_raw = 0
    for seg in segments:
        u = _load_segment(seg, own_index, n_states, discard_fraction)
        n_after_discard = int(u.shape[1])
        n_raw += n_after_discard
        if n_after_discard == 0:
            continue
        if subsample:
            u, info = _subsample(u, own_index, timeseries)
        else:
            info = {"g": 1.0, "n_used": n_after_discard}
        per_segment.append({"node_id": seg.get("node_id"), "n_after_discard": n_after_discard, **info})
        blocks.append(u)
    if not blocks:
        raise FepAnalysisError(code="fep_windows_missing", message="a window has no samples left after discarding")
    u_k = np.concatenate(blocks, axis=1)
    g_max = max(float(x.get("g", 1.0)) for x in per_segment)
    return u_k, {"n_raw": n_raw, "n_segments": len(blocks), "n_used": int(u_k.shape[1]), "g": g_max,
                 "segments": per_segment}


# --------------------------------------------------------------------------- #
# MBAR                                                                          #
# --------------------------------------------------------------------------- #

def _require_complete_windows(windows, n_states):
    missing = [k for k in range(n_states) if k not in windows]
    if missing:
        raise FepAnalysisError(
            code="fep_windows_incomplete", message=f"protocol has {n_states} windows but indices {missing} were not sampled; "
            "add fep nodes for them (same eq parent) and create a new analyze node with all compatible parents",
        )


def _phase_intervals(protocol: dict) -> dict[str, tuple[float, float]]:
    """Return a partition of the lambda path, or no partition for ambiguous labels."""
    if "phases" not in protocol and not protocol.get("transformation"):
        p1, p2 = protocol.get("phase_bounds", PHASE_BOUNDS)
        return {"decharge_old": (0., p1), "sterics_swap": (p1, p2), "recharge_new": (p2, 1.)}
    # An absolute binding leg has its own stages. Never substitute mutation
    # labels if they have been lost or if two stages claim the same interval.
    phases = protocol.get("phases")
    if not isinstance(phases, list):
        return {}
    intervals = {}
    previous = 0.
    for phase in phases:
        if not isinstance(phase, dict):
            return {}
        name, lo, hi = phase.get("name"), phase.get("lambda_lo"), phase.get("lambda_hi")
        if (not isinstance(name, str) or not name.strip() or name == "mixed" or name in intervals
                or not _finite_number(lo) or not _finite_number(hi) or not previous == lo < hi <= 1.):
            return {}
        for key, boundary in (("first_window", lo), ("last_window", hi)):
            if key in phase:
                index = phase[key]
                if (type(index) is not int or not 0 <= index < len(protocol["windows"])
                        or protocol["windows"][index]["lambda"] != boundary):
                    return {}
        intervals[name] = (lo, hi)
        previous = hi
    return intervals if previous == 1. else {}


def _phase_partition(protocol: dict) -> dict:
    """Bind intervals to edge indices before pooling compatible parent grids.

    Two lambdas can be numerically equivalent for pooling but fall on
    different sides of a phase boundary. Both labels and ownership matter.
    """
    intervals = _phase_intervals(protocol)
    if not intervals:
        return {}
    edges = {name: [] for name in intervals}
    windows = protocol["windows"]
    for i, (left, right) in enumerate(zip(windows, windows[1:])):
        # Widening both sides by a tolerance could count a narrow edge twice.
        for name, (lo, hi) in intervals.items():
            if lo <= left["lambda"] and right["lambda"] <= hi:
                edges[name].append(i)
                break
        else:
            edges.setdefault("mixed", []).append(i)
    return {"intervals": intervals, "edges": edges}


def _phase_contributions(protocol: dict, cumulative: list[float], warnings: list[str],
                         partition: dict | None = None) -> dict[str, Optional[float]]:
    """Assign each adjacent MBAR difference once, without interpolation."""
    if partition is None:
        partition = _phase_partition(protocol)
    if not partition:
        warnings.append("Phase decomposition unavailable: missing or inconsistent phase assignments in the parent protocols.")
        return {}
    edges = partition["edges"]
    if "mixed" in edges:
        pairs = ", ".join(f"{i}-{i + 1}" for i in edges["mixed"])
        warnings.append(f"Window pairs {pairs} cross phase boundaries. Their combined contribution is in mixed_kj_mol. "
                        "Named phases include only pairs entirely within one phase. Sample the boundaries to separate them.")
    return {f"{name}_kj_mol": math.fsum(cumulative[i + 1] - cumulative[i] for i in indices) if indices else None
            for name, indices in edges.items()}


def run_mbar(
    windows: dict[int, list[dict]],
    protocol: dict,
    temperature_kelvin: float,
    *,
    discard_fraction: float = 0.1,
    subsample: bool = True,
    phase_partition: dict | None = None,
) -> dict:
    try:
        import pymbar
        from pymbar import timeseries
    except ImportError as exc:  # pragma: no cover - environment
        raise FepAnalysisError(code="pymbar_not_installed", message=f"pymbar is required for analyze_fep: {exc}") from exc

    n_states = len(protocol["windows"])
    _require_complete_windows(windows, n_states)
    u_blocks = []
    n_k = np.zeros(n_states, dtype=int)
    per_window = []
    for k in range(n_states):
        u_k, info = _window_samples(windows[k], k, n_states, discard_fraction, subsample, timeseries)
        n_k[k] = u_k.shape[1]
        u_blocks.append(u_k)
        per_window.append({"index": k, "lambda": protocol["windows"][k]["lambda"], **info})
    u_kn = np.concatenate(u_blocks, axis=1)
    mbar = pymbar.MBAR(u_kn, n_k)
    fe = mbar.compute_free_energy_differences()
    delta_f, d_delta_f = np.asarray(fe["Delta_f"]), np.asarray(fe["dDelta_f"])
    overlap = np.asarray(mbar.compute_overlap()["matrix"])
    kT = KB_KJ_MOL_K * temperature_kelvin
    if (not all(np.isfinite(v).all() for v in (delta_f * kT, d_delta_f * kT, overlap))
            or (d_delta_f < 0).any()):
        raise FepAnalysisError("fep_result_invalid", "MBAR returned nonfinite estimates or invalid uncertainties")

    neighbour = [float(overlap[k, k + 1]) for k in range(n_states - 1)]
    cumulative = [float(delta_f[0, k] * kT) for k in range(n_states)]
    cumulative_err = [float(d_delta_f[0, k] * kT) for k in range(n_states)]
    warnings = []
    phases = _phase_contributions(protocol, cumulative, warnings, phase_partition)
    low = [(k, o) for k, o in enumerate(neighbour) if o < MIN_NEIGHBOUR_OVERLAP]
    if low:
        warnings.append(
            "Low phase-space overlap between neighbouring windows "
            + ", ".join(f"{k}-{k + 1} ({o:.3f})" for k, o in low)
            + f" (< {MIN_NEIGHBOUR_OVERLAP}); add windows there (--lambda-schedule) or sample longer."
        )
    thin = [k for k in range(n_states) if n_k[k] < 20]
    if thin:
        warnings.append(f"Windows {thin} have fewer than 20 independent samples; the error estimate is unreliable.")
    dg = float(delta_f[0, -1] * kT)
    ddg = float(d_delta_f[0, -1] * kT)
    return {
        "estimator": f"MBAR (pymbar {getattr(pymbar, '__version__', '?')})",
        "temperature_kelvin": float(temperature_kelvin),
        "kT_kj_mol": kT,
        "n_states": n_states,
        "n_samples_per_state": [int(x) for x in n_k],
        "n_samples_total": int(n_k.sum()),
        "dG_kj_mol": dg,
        "dG_error_kj_mol": ddg,
        "dG_kcal_mol": dg / _KJ_PER_KCAL,
        "dG_error_kcal_mol": ddg / _KJ_PER_KCAL,
        "cumulative_dG_kj_mol": cumulative,
        "cumulative_dG_error_kj_mol": cumulative_err,
        "phases": phases,
        "neighbour_overlap": neighbour,
        "min_neighbour_overlap": min(neighbour) if neighbour else None,
        "overlap_matrix": overlap.tolist(),
        "per_window": per_window,
        "discard_fraction": discard_fraction,
        "subsampled": bool(subsample),
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# Tools                                                                         #
# --------------------------------------------------------------------------- #

@node_tool(node_type="analyze")
def analyze_fep(
    fep_windows_files: Optional[list[str]] = None,
    discard_fraction: float = 0.1,
    subsample: bool = True,
    output_name: str = "fep_result",
    output_dir: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """MBAR free energy of one alchemical leg from its ``fep`` windows.

    Node mode: an ``analyze`` node created with
    ``--conditions '{"analysis_data_scope": "alchemical"}'`` whose
    parents are the ``fep`` nodes covering every window of the protocol
    (one node, or the members of a job array). Extension chains
    (``fep -> fep``) are followed automatically through each window's
    segment list. Direct mode: pass ``--fep-windows-files``.

    Args:
        fep_windows_files: ``fep_windows.json`` paths (direct mode).
        discard_fraction: Fraction of each segment dropped as equilibration
            before subsampling (default 0.1).
        subsample: Subsample each window to statistically independent frames
            with ``pymbar.timeseries`` (default on).
        output_name / output_dir / job_dir / node_id: standard knobs.

    Returns:
        ``dG_kj_mol`` / ``dG_error_kj_mol`` (and kcal/mol), per-phase
        contributions (pairs crossing boundaries share ``mixed_kj_mol``,
        phases without an internal pair are null, unavailable decomposition
        yields an empty mapping and a warning), neighbour overlaps, sample counts and the
        ``fep_result`` JSON path. Failure codes: ``fep_windows_missing``,
        ``fep_windows_incomplete``, ``fep_windows_incompatible``,
        ``pymbar_not_installed``.
    """
    from mdclaw._node import fail_tool

    result: dict = {"success": False, "tool": "analyze_fep", "errors": [], "warnings": []}
    node_mode = bool(job_dir and node_id)
    parent_ids: list[str] = []
    hybrid_manifest_file = None
    if not isinstance(discard_fraction, (int, float)) or not 0.0 <= discard_fraction < 1.0:
        return fail_tool(result, code="invalid_parameter_value", message=f"discard_fraction must be in [0, 1), got {discard_fraction!r}",
                         job_dir=job_dir, node_id=node_id)
    try:
        if node_mode:
            from mdclaw._node import resolve_node_inputs

            inputs = resolve_node_inputs(job_dir, node_id, "analyze")
            if "input_resolution_error" in inputs:
                raise FepAnalysisError(code="fep_windows_missing", message=inputs["input_resolution_error"])
            records = inputs.get("fep_window_records") or []
            if not records:
                raise FepAnalysisError(
                    code="fep_windows_missing", message="the analyze node has no fep parents; parent it to the completed run_fep nodes",
                )
            fep_windows_files = [r["fep_windows_file"] for r in records]
            parent_ids = [r["fep_node_id"] for r in records]
            hybrid_manifest_file = inputs.get("hybrid_manifest_file")
        elif not fep_windows_files:
            raise FepAnalysisError(
                code="fep_windows_missing", message="pass --job-dir/--node-id (fep parents) or --fep-windows-files")
        collected = collect_windows(fep_windows_files, hybrid_manifest_file=hybrid_manifest_file)
        _require_complete_windows(collected["windows"], collected["n_protocol_windows"])
        protocol = collected["protocol"]
        result["warnings"].extend(collected["warnings"])
    except FepAnalysisError as exc:
        return fail_tool(result, exc.code, str(exc), job_dir=job_dir, node_id=node_id,
                         extra=parent_recovery(node_mode) if parent_ids or not node_mode else None)

    if node_mode:
        from mdclaw._node import begin_node

        out_dir = ensure_directory(Path(job_dir) / "nodes" / node_id / "artifacts")
        begin_node(job_dir, node_id)
    else:
        from mdclaw._common import create_unique_subdir

        out_dir = create_unique_subdir(Path(output_dir) if output_dir else Path("outputs").resolve(), "fep_analysis")

    try:
        mbar = run_mbar(
            collected["windows"], protocol, collected["temperature_kelvin"],
            discard_fraction=discard_fraction, subsample=subsample, phase_partition=collected["phase_partition"],
        )
    except FepAnalysisError as exc:
        return fail_tool(result, exc.code, str(exc), job_dir=job_dir, node_id=node_id,
                         extra=parent_recovery(node_mode) if exc.code.startswith("fep_windows_") else None)
    except Exception as exc:  # noqa: BLE001
        return fail_tool(result, code="fep_analysis_failed", message=f"{type(exc).__name__}: {exc}", job_dir=job_dir, node_id=node_id)

    result["warnings"].extend(mbar.pop("warnings"))
    identity = collected["identity"]
    charge_correction = None
    if identity.get("charge_correction") is not None:
        charge_correction = {**(identity.get("charge_correction_detail") or {}), "method": identity["charge_correction"]}
    report = {
        "schema_version": 1,
        "mutation": protocol.get("mutation"),
        "protocol_file": collected["protocol_file"],
        "hybrid_manifest_file": collected["hybrid_manifest_file"],
        "leg_identity": identity,
        "dummy_signature": identity["dummy_signature"],
        "dummy_counts": identity["dummy_counts"],
        "pressure_bar": collected["pressure_bar"],
        "ensemble": collected["ensemble"],
        "restraint": collected.get("restraint"),
        "charge_correction": charge_correction,
        "fep_parent_node_ids": parent_ids,
        "fep_windows_files": fep_windows_files,
        "sources": collected["sources"],
        "job_dir": str(Path(job_dir).resolve()) if job_dir else None,
        "node_id": node_id,
        **mbar,
        "warnings": list(result["warnings"]),
    }
    report_file = out_dir / f"{output_name}.json"
    report_file.write_text(json.dumps(report, indent=2))
    result.update({
        "success": True,
        "fep_result": str(report_file),
        "mutation": protocol.get("mutation", {}).get("label"),
        "dG_kj_mol": mbar["dG_kj_mol"],
        "dG_error_kj_mol": mbar["dG_error_kj_mol"],
        "dG_kcal_mol": mbar["dG_kcal_mol"],
        "dG_error_kcal_mol": mbar["dG_error_kcal_mol"],
        "phases": mbar["phases"],
        "n_states": mbar["n_states"],
        "n_samples_per_state": mbar["n_samples_per_state"],
        "min_neighbour_overlap": mbar["min_neighbour_overlap"],
        "restraint": collected.get("restraint"),
        "charge_correction": charge_correction,
        "output_dir": str(out_dir),
    })
    if node_mode:
        from mdclaw._node import complete_node

        complete_node(
            job_dir, node_id,
            artifacts={"fep_result": f"artifacts/{output_name}.json"},
            metadata={
                "analysis": "fep_mbar",
                "mutation": result["mutation"],
                "dG_kj_mol": mbar["dG_kj_mol"],
                "dG_error_kj_mol": mbar["dG_error_kj_mol"],
                "dG_kcal_mol": mbar["dG_kcal_mol"],
                "dG_error_kcal_mol": mbar["dG_error_kcal_mol"],
                "n_states": mbar["n_states"],
                "n_samples_total": mbar["n_samples_total"],
                "min_neighbour_overlap": mbar["min_neighbour_overlap"],
                "discard_fraction": discard_fraction,
                "subsampled": bool(subsample),
                "charge_correction": (charge_correction or {}).get("method"),
                "fep_parent_node_ids": parent_ids,
            },
            warnings=result["warnings"] or None,
        )
    return result


# --------------------------------------------------------------------------- #
# ddG = dG(folded) - dG(unfolded): the comparison analyze node                  #
# --------------------------------------------------------------------------- #

LEG_ROLES = ("folded", "unfolded")
FEP_LEG_ANALYSIS = "fep_mbar"
DDG_ANALYSIS = "fep_ddg"
# ddG = dG_mut(reference leg) - dG_mut(comparison leg). The reference leg is the
# one whose prep carries no leg_role marker (the protein as prepared); the
# comparison leg is derived from it (extract_tripeptide -> "unfolded"; an apo
# derivation would write "apo").
DDG_CYCLES: dict[str, dict] = {
    "folding": {
        "legs": ("folded", "unfolded"),
        "quantity": "ddG_folding = dG_fold(mutant) - dG_fold(wild type)",
        "sign_convention": "ddG > 0: mutation destabilises the folded state",
    },
    "binding": {
        "legs": ("complex", "apo"),
        "quantity": "ddG_binding = dG_bind(mutant) - dG_bind(wild type)",
        "sign_convention": "ddG > 0: mutation weakens binding",
    },
}


def _finite_number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def cycle_difference(positive: dict, negative: dict, correction: float = 0.0) -> tuple[float, float | None]:
    """Combine validated legs before opening the output node."""
    delta = float(positive["dG_kj_mol"]) - float(negative["dG_kj_mol"]) + correction
    uncertainties = [leg.get("dG_error_kj_mol") for leg in (positive, negative)]
    error = None if None in uncertainties else math.hypot(*uncertainties)
    if not math.isfinite(delta) or (error is not None and not math.isfinite(error)):
        raise FepAnalysisError("fep_result_invalid", "the combined free energy or uncertainty is not finite")
    return delta, error


def cycle_summary(delta: float, error: float | None) -> str:
    if error is None:
        return f"{delta / _KJ_PER_KCAL:+.2f} kcal/mol (uncertainty unknown)"
    return (f"{delta / _KJ_PER_KCAL:+.2f} +/- {error / _KJ_PER_KCAL:.2f} kcal/mol "
            f"({delta:+.2f} +/- {error:.2f} kJ/mol)")


def _resolve_energy_units(data, label, *, uncertainty=False):
    """Check the two representations before combining signed energies or errors."""
    name = "dG_error" if uncertainty else "dG"
    kj, kcal = f"{name}_kj_mol", f"{name}_kcal_mol"
    for key in (kj, kcal):
        if key in data and (not _finite_number(data[key]) or (uncertainty and data[key] < 0)):
            domain = "finite and nonnegative" if uncertainty else "finite"
            raise FepAnalysisError("fep_result_invalid", f"{label}: {key} must be {domain}")
    if kcal in data:
        converted = data[kcal] * _KJ_PER_KCAL
        if not math.isfinite(converted) or (kj in data and not math.isclose(data[kj], converted)):
            raise FepAnalysisError("fep_result_invalid", f"{label}: inconsistent {name} units")
        data.setdefault(kj, converted)
    if uncertainty and kj not in data:
        if "schema_version" in data or "estimator" in data:
            raise FepAnalysisError("fep_result_invalid", f"{label}: missing free-energy uncertainty")
        data["warnings"] = [*(data.get("warnings") or []), "Legacy result lacks an uncertainty estimate."]


def _temperature(leg: dict, label: str) -> float | None:
    """Validate the recorded sampling temperature and its optional energy scale."""
    temp = leg.get("temperature_kelvin")
    if "temperature_kelvin" in leg and (not _finite_number(temp) or temp <= 0):
        raise FepAnalysisError("fep_result_invalid", f"{label}: temperature_kelvin must be finite and positive")
    if "kT_kj_mol" in leg:
        kt = leg["kT_kj_mol"]
        if not _finite_number(kt) or kt <= 0:
            raise FepAnalysisError("fep_result_invalid", f"{label}: kT_kj_mol must be finite and positive")
        if temp is not None and not math.isclose(kt, KB_KJ_MOL_K * temp, rel_tol=1e-6):
            raise FepAnalysisError("fep_result_invalid", f"{label}: kT disagrees with temperature_kelvin")
    return temp


def compare_temperatures(left: dict, right: dict, roles: tuple[str, str], warnings: list[str],
                         *, standard_state: bool = False) -> list[str]:
    """Compare measured temperatures without inferring one from a default or rounded kT."""
    a, b = _temperature(left, roles[0]), _temperature(right, roles[1])
    if a is not None and b is not None:
        # The standard-state correction uses one exact temperature. Mutation
        # cycles historically tolerate roundoff in recorded temperatures.
        if a == b or (not standard_state and math.isclose(a, b, abs_tol=1e-9)):
            return []
        return [f"temperature_kelvin: {roles[0]}={a!r}, {roles[1]}={b!r}"]
    if standard_state:
        return ["both legs require temperature_kelvin for the standard-state correction"]
    if "dG_kj_mol" not in left and "dG_kj_mol" not in right:
        return []  # Partial build manifests, before sampling.
    # Versioned summaries can carry only energies and uncertainty units.
    evidence = ("estimator", "kT_kj_mol", "n_samples_total", "n_samples_per_state", "fep_windows_files", "per_window")
    if a is None and b is None and not any(key in leg for leg in (left, right) for key in evidence):
        warnings.append("Could not verify temperature_kelvin: both legacy summaries lack temperature and kT.")
        return []
    return ["both sampled legs require temperature_kelvin"]


def _load_leg(path: str, label: str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise FepAnalysisError(code="file_not_found", message=f"{label}: {path} not found")
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as exc:
        raise FepAnalysisError(code="fep_result_invalid", message=f"{label}: {path} is not JSON: {exc}") from exc
    if not isinstance(data, dict) or "dG_kj_mol" not in data:
        raise FepAnalysisError(code="fep_result_invalid", message=f"{label}: {path} is not an analyze_fep result")
    for key in ("protocol_file", "hybrid_manifest_file"):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise FepAnalysisError("fep_result_invalid", f"{label}: invalid {key}")
    if not isinstance(data.get("warnings", []), list):
        raise FepAnalysisError("fep_result_invalid", f"{label}: expected a list of warnings")
    _resolve_energy_units(data, label)
    _resolve_energy_units(data, label, uncertainty=True)
    _temperature(data, label)
    return data


def leg_role_of(job_dir: str, node_id: str) -> Optional[str]:
    """``leg_role`` recorded on the nearest prep ancestor of *node_id* (the
    unfolded model's prep node writes ``"unfolded"``; a plain ``prepare_complex``
    prep writes nothing, which means the folded protein)."""
    from mdclaw._node import get_ancestors, read_node

    for anc in get_ancestors(job_dir, node_id):
        try:
            node = read_node(job_dir, anc)
        except Exception:  # noqa: BLE001 - unreadable ancestors are not leg markers
            continue
        if node.get("node_type") == "prep":
            role = (node.get("metadata") or {}).get("leg_role")
            if role:
                return str(role)
    return None


def _assign_leg_roles(job_dir: str, node: dict, parents: list[str], legs: tuple[str, str]) -> dict[str, str]:
    """``{reference_leg: node_id, comparison_leg: node_id}`` from the parents'
    prep ancestry, falling back to ``analysis_subjects`` order."""
    reference, comparison = legs
    roles = {pid: leg_role_of(job_dir, pid) for pid in parents}
    derived = [pid for pid, role in roles.items() if role == comparison]
    base = [pid for pid, role in roles.items() if role in (None, reference)]
    if len(derived) == 1 and len(base) == 1:
        return {reference: base[0], comparison: derived[0]}
    subjects = [s.get("label") for s in ((node.get("conditions") or {}).get("analysis_subjects") or [])
                if isinstance(s, dict)]
    if len(subjects) == len(parents) == 2 and set(subjects) == set(legs):
        return {label: pid for label, pid in zip(subjects, parents)}
    raise FepAnalysisError(
        code="fep_leg_role_ambiguous",
        message=f"cannot tell which parent is the {reference} and which the {comparison} leg (prep leg_role markers: "
        f"{roles}); derive the {comparison} leg from the {reference} leg's prep node (its prep then carries "
        f"leg_role={comparison!r}), or create the node with --conditions '{{\"analysis_data_scope\": \"comparison\", "
        f"\"analysis_subjects\": [{{\"label\": \"{reference}\"}}, {{\"label\": \"{comparison}\"}}]}}' listing "
        "--parent-node-ids in that order")


def _leg_settings(leg: dict) -> dict:
    """What must agree between the two legs, read from an analyze_fep result
    and the files it points at (missing pieces are reported, not assumed)."""
    out: dict = {"n_states": leg.get("n_states"), "protocol": None, "unverified": []}
    protocol_file = leg.get("protocol_file")
    if protocol_file and Path(protocol_file).is_file():
        try:
            out["protocol"] = load_protocol(protocol_file)
        except ProtocolError as exc:
            raise FepRunError(exc.code, str(exc)) from exc
    identity = leg_identity(leg, out["protocol"])
    out["identity"] = identity
    if identity.get("kind"):
        raise FepRunError("fep_legs_incompatible", "estimate_ddg requires mutation legs. For ABFE use estimate_binding_dg.")
    out["mutation"] = (identity.get("mutation") or "").split(":")[-1] or None
    if not manifest_paths(leg):
        out["unverified"].append("hybrid_manifest")
    for key in ("forcefield", "softcore_alpha", "charge_correction", "dummy_signature", "dummy_counts"):
        out[key] = identity.get(key)
    return out


def _same_schedule(left: dict, right: dict) -> Optional[bool]:
    """Prefer the numerical comparison. Fall back to directly comparable digests."""
    if left["protocol"] is not None and right["protocol"] is not None:
        return schedules_equivalent(left["protocol"], right["protocol"])
    a, b = left["identity"], right["identity"]
    if a.get("schedule_sha256") and b.get("schedule_sha256"):
        return a["schedule_sha256"] == b["schedule_sha256"]
    # The original digest includes the full mutation label, including chain.
    if (a.get("mutation") and a["mutation"] == b.get("mutation")
            and a.get("protocol_sha256") and b.get("protocol_sha256")):
        return a["protocol_sha256"] == b["protocol_sha256"]
    return None


def check_legs_compatible(leg_f: dict, leg_u: dict, legs: tuple[str, str] = LEG_ROLES) -> tuple[list[str], list[str]]:
    """``(mismatches, warnings)``: the two legs must transform the same
    mutation with the same lambda protocol, force field, water model, HMR,
    ensemble and net-charge treatment, otherwise ddG mixes two different
    thermodynamic cycles. (A
    positional restraint may differ: it is part of one leg's Hamiltonian at
    every lambda and cancels within that leg.)"""
    warnings: list[str] = []
    try:
        sf, su = _leg_settings(leg_f), _leg_settings(leg_u)
        mismatches = compare_temperatures(leg_f, leg_u, legs, warnings)
    except (FepRunError, FepAnalysisError) as exc:
        return [str(exc)], []
    ref_leg, cmp_leg = legs
    mismatches.extend(compare_ensembles(leg_f, leg_u, warnings))
    # The build-time helper also compares partial manifests before either
    # leg has been sampled. Only results require symmetric evidence.
    mismatches.extend(compare_environments(sf["identity"], su["identity"], warnings,
                                           partial="dG_kj_mol" not in leg_f and "dG_kj_mol" not in leg_u))
    for key in ("mutation", "n_states", "forcefield",
                "softcore_alpha", "charge_correction"):
        a, b = sf.get(key), su.get(key)
        if a is None or b is None:
            continue
        same = math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9) if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
            and not isinstance(a, bool) and not isinstance(b, bool) else a == b
        if not same:
            mismatches.append(f"{key}: {ref_leg}={a!r}, {cmp_leg}={b!r}")
    if sf["dummy_signature"] != su["dummy_signature"]:
        mismatches.append("dummy bonded terms or constraints differ or one leg lacks a signature. "
                          "Rebuild both legs with matching side-chain rotamers and dummy partitions")
    elif not sf["dummy_signature"]:
        if sf["dummy_counts"] != su["dummy_counts"]:
            mismatches.append(f"dummy atom counts (old, new): {ref_leg}={sf['dummy_counts']}, "
                              f"{cmp_leg}={su['dummy_counts']}")
        elif sf["dummy_counts"] is not None:
            warnings.append("Legacy builds: only dummy atom counts checked. Rebuild both legs to verify bonded terms.")
    same_schedule = _same_schedule(sf, su)
    if same_schedule is False:
        mismatches.append("lambda protocol differs (window lambdas / global parameters)")
    unverified = sorted(set(sf["unverified"]) | set(su["unverified"]))
    if same_schedule is None:
        unverified.append("protocol")
    if unverified:
        warnings.append(f"could not verify {', '.join(unverified)} agreement between the legs (files missing or unreadable)")
    return mismatches, warnings


def _study_dir_from_job(job_dir: str) -> Optional[str]:
    from mdclaw.node.progress import _load_progress_v3

    try:
        progress = _load_progress_v3(Path(job_dir) / "progress.json") or {}
    except Exception:  # noqa: BLE001
        return None
    value = (progress.get("params") or {}).get("study_dir")
    return str(value) if value else None


@node_tool(node_type="analyze")
def estimate_ddg(
    folded: Optional[str] = None,
    unfolded: Optional[str] = None,
    cycle: str = "folding",
    output_file: Optional[str] = None,
    output_name: str = "ddg",
    study_dir: Optional[str] = None,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """ddG of a point mutation from the two legs' ``analyze_fep`` results.

    ``ddG = dG_mut(reference leg) - dG_mut(comparison leg)``. With
    ``cycle="folding"`` (default) the legs are ``folded`` / ``unfolded`` and
    ``ddG_folding = dG_fold(mutant) - dG_fold(wild type)``: positive means the
    mutation destabilises the fold. With ``cycle="binding"`` the legs are
    ``complex`` / ``apo`` and positive means the mutation weakens binding.
    Errors add in quadrature.

    Node mode: an ``analyze`` node with
    ``--conditions '{"analysis_data_scope": "comparison"}'`` whose two parents
    are the legs' ``analyze_fep`` nodes (any order). The comparison leg is the
    one whose prep ancestor carries ``leg_role`` (``extract_tripeptide`` writes
    ``"unfolded"``); the other is the reference leg. Otherwise declare
    ``analysis_subjects`` with the two leg names in ``--parent-node-ids``
    order. Before subtracting, the legs are checked for the same mutation,
    lambda protocol, force field, water model, HMR, temperature and pressure
    (``fep_legs_incompatible`` otherwise). Direct mode: pass ``--folded`` /
    ``--unfolded`` result files (for ``cycle="binding"`` these are the
    complex and apo results, in that order).

    Args:
        folded / unfolded: ``fep_result.json`` of the reference and
            comparison leg (direct mode).
        cycle: ``"folding"`` (folded / unfolded) or ``"binding"`` (complex /
            apo); names the legs and the sign convention.
        output_file: Where to write the report in direct mode (default:
            ``<study_dir>/evidence/ddg_<mutation>.json`` when ``study_dir`` is
            given, else ``outputs/ddg_<mutation>.json``; node mode always
            writes ``artifacts/<output_name>.json``).
        output_name: Artifact stem in node mode (default ``ddg``).
        study_dir: Study whose log receives a decision entry (node mode reads
            it from the job's progress params when omitted).
        job_dir / node_id: node mode.

    Returns:
        ``ddG_kj_mol`` / ``ddG_error_kj_mol`` (and kcal/mol), both legs'
        dG, the leg node ids, warnings carried from the legs, ``ddg_file``.
        Codes: ``fep_ddg_scope_invalid``, ``fep_ddg_parents_invalid``,
        ``fep_leg_role_ambiguous``, ``fep_legs_incompatible``,
        ``fep_result_invalid``, ``file_not_found``.
    """
    from mdclaw._node import fail_tool

    result: dict = {"success": False, "tool": "estimate_ddg", "errors": [], "warnings": []}
    node_mode = bool(job_dir and node_id)

    def _fail(code: str, message: str) -> dict:
        return fail_tool(result, code, message, job_dir=job_dir, node_id=node_id)

    if cycle not in DDG_CYCLES:
        return _fail(code="invalid_parameter_value", message=f"cycle must be one of {sorted(DDG_CYCLES)}, got {cycle!r}")
    spec = DDG_CYCLES[cycle]
    ref_leg, cmp_leg = spec["legs"]
    leg_nodes: dict[str, Optional[str]] = {ref_leg: None, cmp_leg: None}

    try:
        if node_mode:
            from mdclaw._node import read_node, resolve_node_inputs

            inputs = resolve_node_inputs(job_dir, node_id, "analyze")
            if "input_resolution_error" in inputs:
                raise FepAnalysisError(code="fep_ddg_parents_invalid", message=inputs["input_resolution_error"])
            node = read_node(job_dir, node_id)
            scope = (node.get("conditions") or {}).get("analysis_data_scope")
            if scope != "comparison":
                raise FepAnalysisError(
                    code="fep_ddg_scope_invalid",
                    message=f"estimate_ddg consumes two legs; create the analyze node with --conditions "
                    f"'{{\"analysis_data_scope\": \"comparison\"}}' (got {scope!r})")
            parents = list(node.get("parent_node_ids") or [])
            legs: dict[str, str] = {}
            for pid in parents:
                pnode = read_node(job_dir, pid)
                analysis = (pnode.get("metadata") or {}).get("analysis")
                artifact = (pnode.get("artifacts") or {}).get("fep_result")
                if pnode.get("node_type") != "analyze" or analysis != FEP_LEG_ANALYSIS or not artifact:
                    raise FepAnalysisError(
                        code="fep_ddg_parents_invalid",
                        message=f"parent {pid} is not a completed analyze_fep node (node_type={pnode.get('node_type')!r}, "
                        f"analysis={analysis!r}); parent this node to the two legs' analyze_fep nodes")
                legs[pid] = str((Path(job_dir) / "nodes" / pid / artifact).resolve())
            if len(parents) != 2:
                raise FepAnalysisError(
                    code="fep_ddg_parents_invalid",
                    message=f"estimate_ddg takes exactly two analyze_fep parents (folded and unfolded), got {len(parents)}")
            roles = _assign_leg_roles(job_dir, node, parents, spec["legs"])
            leg_nodes = dict(roles)
            folded, unfolded = legs[roles[ref_leg]], legs[roles[cmp_leg]]
            if study_dir is None:
                study_dir = _study_dir_from_job(job_dir)
        elif not (folded and unfolded):
            raise FepAnalysisError(code="fep_result_invalid",
                                   message=f"pass the {ref_leg} and {cmp_leg} fep_result.json files (--folded / --unfolded), "
                                   "or --job-dir/--node-id on a comparison analyze node over the two analyze_fep nodes")
        leg_f = _load_leg(folded, ref_leg)
        leg_u = _load_leg(unfolded, cmp_leg)
        mismatches, compat_warnings = check_legs_compatible(leg_f, leg_u, legs=spec["legs"])
        if mismatches:
            raise FepAnalysisError(
                code="fep_legs_incompatible",
                message=f"cannot verify matching settings for {ref_leg} and {cmp_leg}: " + "; ".join(mismatches))
        ddg, err = cycle_difference(leg_f, leg_u)
    except FepAnalysisError as exc:
        if exc.code in ("fep_legs_incompatible", "fep_result_invalid"):
            result.update(parent_recovery(node_mode, comparison=True))
        return _fail(exc.code, str(exc))
    result["warnings"].extend(compat_warnings)

    if node_mode:
        from mdclaw._node import begin_node

        out_dir = ensure_directory(Path(job_dir) / "nodes" / node_id / "artifacts")
        begin_node(job_dir, node_id)

    mut_f = (leg_f.get("mutation") or {}).get("label")
    mut_u = (leg_u.get("mutation") or {}).get("label")
    if mut_f and mut_u and mut_f != mut_u:
        result["warnings"].append(f"the two legs carry different mutation labels ({mut_f} vs {mut_u}); same residue, different chain id")
    for label, leg in ((ref_leg, leg_f), (cmp_leg, leg_u)):
        for w in leg.get("warnings") or []:
            result["warnings"].append(f"[{label}] {w}")

    def _leg_block(path: str, leg: dict, node: Optional[str]) -> dict:
        return {"file": str(Path(path).resolve()), "node_id": node, "dG_kj_mol": leg["dG_kj_mol"],
                "dG_error_kj_mol": leg.get("dG_error_kj_mol"), "n_samples_total": leg.get("n_samples_total"),
                "min_neighbour_overlap": leg.get("min_neighbour_overlap"), "n_states": leg.get("n_states"),
                "restraint": leg.get("restraint")}

    report = {
        "schema_version": 2,
        "analysis": DDG_ANALYSIS,
        "cycle": cycle,
        "quantity": spec["quantity"],
        "mutation": mut_f or mut_u,
        "ddG_kj_mol": ddg,
        "ddG_error_kj_mol": err,
        "ddG_kcal_mol": ddg / _KJ_PER_KCAL,
        "ddG_error_kcal_mol": err / _KJ_PER_KCAL if err is not None else None,
        "sign_convention": spec["sign_convention"],
        "legs": {ref_leg: _leg_block(folded, leg_f, leg_nodes[ref_leg]),
                 cmp_leg: _leg_block(unfolded, leg_u, leg_nodes[cmp_leg])},
        "job_dir": str(Path(job_dir).resolve()) if job_dir else None,
        "node_id": node_id,
        "warnings": list(result["warnings"]),
    }
    tag = (report["mutation"] or "ddg").replace(":", "_")
    if node_mode:
        out = out_dir / f"{output_name}.json"
    elif output_file:
        out = Path(output_file)
    elif study_dir:
        out = Path(study_dir) / "evidence" / f"ddg_{tag}.json"
    else:
        out = Path("outputs").resolve() / f"ddg_{tag}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    result.update({"success": True, "ddg_file": str(out), **{k: v for k, v in report.items() if k != "warnings"}})
    if study_dir:
        try:
            from mdclaw.study import record_study_log

            record_study_log(
                study_dir=study_dir,
                record_type="decision",
                phase="analysis",
                decision=f"estimate_ddg {report['mutation']}: ddG = {cycle_summary(ddg, err)}",
                reason=f"difference of the {ref_leg} and {cmp_leg} MBAR legs ({cycle} cycle)",
                inputs=[str(Path(folded).resolve()), str(Path(unfolded).resolve())],
                outputs=[str(out)],
                metadata={"ddG_kj_mol": ddg, "ddG_error_kj_mol": err, "job_dir": report["job_dir"], "node_id": node_id},
            )
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"study log not updated: {type(exc).__name__}: {exc}")
    if node_mode:
        from mdclaw._node import complete_node

        complete_node(
            job_dir, node_id,
            artifacts={"ddg": f"artifacts/{output_name}.json"},
            metadata={
                "analysis": DDG_ANALYSIS,
                "cycle": cycle,
                "mutation": report["mutation"],
                "ddG_kj_mol": ddg,
                "ddG_error_kj_mol": err,
                "ddG_kcal_mol": ddg / _KJ_PER_KCAL,
                "ddG_error_kcal_mol": report["ddG_error_kcal_mol"],
                "legs": {role: {"node_id": leg_nodes[role], "dG_kj_mol": leg["dG_kj_mol"],
                                "dG_error_kj_mol": leg.get("dG_error_kj_mol")}
                         for role, leg in ((ref_leg, leg_f), (cmp_leg, leg_u))},
            },
            warnings=result["warnings"] or None,
        )
    return result


__all__ = [
    "DDG_ANALYSIS", "DDG_CYCLES", "FEP_LEG_ANALYSIS", "FepAnalysisError", "LEG_ROLES", "analyze_fep",
    "check_legs_compatible", "collect_windows", "estimate_ddg", "leg_role_of", "run_mbar",
]
