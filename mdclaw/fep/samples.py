"""File-independent sampling identity and cross-checks for a lambda segment."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from mdclaw._common import sha256_file
from mdclaw.fep.identity import FepRunError
from mdclaw.fep.protocol import KNOWN_PARAMETERS, parameters_equivalent

KB_KJ_MOL_K = 0.008314462618
BAR_NM3_TO_KJ_MOL = 0.0602214076
GRID_KEYS = ("timestep_fs", "equilibration_steps", "sample_interval_steps")


def interval_steps(interval_ps: float, timestep_fs: float) -> int:
    return max(1, round(interval_ps * (1000.0 / timestep_fs)))


@dataclass(frozen=True)
class SamplingClock:
    """The grid actually integrated, including the timestep of a successful retry."""

    timestep_fs: float
    equilibration_steps: int
    sample_interval_steps: int

    @classmethod
    def from_request(cls, dt, equilibration_ns, interval_ps):
        # Preserve the original writer's order of operations at half-step ties.
        eq = round(equilibration_ns * 1000.0 * (1000.0 / dt))
        return cls(dt, eq, interval_steps(interval_ps, dt))

    def times_ps(self, count):
        steps = self.equilibration_steps + np.arange(1, count + 1) * self.sample_interval_steps
        return steps / (1000.0 / self.timestep_fs)

    def grid(self):
        return {key: getattr(self, key) for key in GRID_KEYS}

    def record(self, count):
        sampled = count * self.sample_interval_steps
        return {**self.grid(), "steps": self.equilibration_steps + sampled,
                "sample_interval_ps": self.sample_interval_steps * self.timestep_fs / 1000,
                "sampling_time_ns": sampled * self.timestep_fs / 1e6,
                "equilibration_time_ns": self.equilibration_steps * self.timestep_fs / 1e6}


def sampling_digest(identity, index, temperature, pressure, restraint, state_sha256):
    """The NPZ binds this window's physical inputs and its paired portable state.

    The index in turn records the NPZ and state digests. Paths, job IDs
    and diagnostic metadata play no role in a move or a continuation.
    """
    physical = {
        "system": identity.get("system_sha256"), "protocol": identity.get("protocol_sha256"),
        "boresch": identity.get("boresch"), "hmr": identity.get("hmr"), "index": index,
        "temperature": float(temperature), "pressure": float(pressure) if pressure else None,
        "restraint": {k: restraint.get(k) for k in ("selection", "force_constant", "targets_sha256")} if restraint else None,
        "state": state_sha256,
    }
    return hashlib.sha256(json.dumps(physical, sort_keys=True).encode()).hexdigest()


def _incompatible(path, reason):
    raise FepRunError("fep_windows_incompatible", f"{path}: {reason}")


def verify_window(record, window, path):
    """Check explicit protocol labels and whichever restart is available."""
    for key in ("lambda", "parameters"):
        if key in record and record[key] != window[key]:
            _incompatible(path, f"window {window['index']} {key} differs from the protocol")
    if not record.get("state_file"):
        return
    state_file = Path(record["state_file"])
    if not state_file.is_file():
        # Only an extension of this window actually requires the state.
        return
    digest = record["segments"][-1].get("state_sha256")
    if digest is not None:
        try:
            if sha256_file(state_file) != digest:
                _incompatible(state_file, "restart state differs from its sampled segment")
        except OSError as exc:
            _incompatible(state_file, str(exc))
        return
    # Earlier writers stored the global parameters in OpenMM State XML.
    # Inspect them before the restart loader replaces them for a new run.
    from openmm import XmlSerializer

    try:
        state = XmlSerializer.deserialize(state_file.read_text())
        actual = {k: v for k, v in state.getParameters().items() if k in KNOWN_PARAMETERS}
    except Exception as exc:
        _incompatible(state_file, f"cannot verify restart parameters: {exc}")
    if not parameters_equivalent(actual, window["parameters"]):
        _incompatible(state_file, f"restart parameters differ from window {window['index']}")


def _verify_legacy_steps(record, times, path):
    """Do not reinterpret a historical HMR flag on the strength of a request alone."""
    if not isinstance(record, dict) or times is None:
        _incompatible(path, "missing legacy HMR timing evidence")
    dt, steps = record.get("timestep_fs"), record.get("steps")
    if (type(dt) not in (int, float) or not 0 < dt <= 2 or type(steps) is not int or steps <= 0
            or not math.isclose(times[-1], steps * dt / 1000, abs_tol=1e-10)):
        _incompatible(path, "cannot verify a non-HMR timestep against the executed steps")


def _same_time(actual, expected):
    return type(actual) in (int, float) and math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-13)


def _legacy_clock(segment, record, path):
    """Recover a grid only from the segment's own execution record."""
    if not record:
        return None
    dt, steps = record.get("timestep_fs"), record.get("steps")
    eq, interval = segment.get("equilibration_time_ns"), record.get("sample_interval_ps")
    if None in (dt, steps, eq, interval):
        return None
    if (type(steps) is not int or steps < 1
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in (dt, eq, interval))
            or dt <= 0 or interval <= 0 or eq < 0):
        _incompatible(path, "invalid legacy timing evidence")
    grid = SamplingClock.from_request(dt, eq, interval)
    # The segment can already carry the recovered duration after extension.
    offset = record.get("equilibration_time_ns", eq)
    if (type(offset) not in (int, float) or not math.isfinite(offset) or offset < 0
            or SamplingClock.from_request(dt, offset, interval) != grid):
        _incompatible(path, "conflicting legacy equilibration steps")
    return grid


def _legacy_record(segment, latest, original, times, path):
    """Reconcile the original per-archive record with a possibly extended index."""
    saved = "equilibration_steps" in segment or "sample_interval_steps" in segment
    if saved and not all(key in segment for key in (*GRID_KEYS, "steps", "sample_interval_ps")):
        _incompatible(path, "incomplete inherited sampling grid")
    if not original:
        return latest or (segment if saved else None)
    grid = _legacy_clock(original, original, path)
    if grid is None or times is None:
        return latest or original
    count = len(times)
    timing = grid.record(count)
    if (original.get("n_samples", count) != count or original["steps"] != timing["steps"]
            or not np.allclose(times, grid.times_ps(count), rtol=1e-12, atol=1e-13)):
        _incompatible(path, "legacy window record contradicts the archived times")
    record = latest if latest is not None else original
    for key in ("timestep_fs", "steps", "sample_interval_ps", "equilibration_time_ns"):
        record.setdefault(key, original[key])
    # One older reader recomputed a single-frame offset with a different
    # rounding order. Repair only the exact derived cache, never raw inputs.
    if count == 1 and not saved and original.get("n_samples") == 1:
        dt = grid.timestep_fs
        rounded = round(original["equilibration_time_ns"] * 1e6 / dt)
        offset = rounded * dt / 1e6
        interval = float(times[0]) - offset * 1000
        cached = {"equilibration_time_ns": offset, "sampling_time_ns": interval / 1000}
        if (rounded != grid.equilibration_steps and interval > 0
                and all(_same_time(segment.get(k), v) for k, v in cached.items())
                and (latest is None or all(_same_time(latest.get(k), v)
                     for k, v in {**cached, "sample_interval_ps": interval}.items()))):
            segment.update(timing)
            record.update({k: timing[k] for k in (*cached, "sample_interval_ps")})
    if _legacy_clock(segment, record, path) != grid:
        _incompatible(path, "legacy window record differs from the index")
    return record


def _resolve_clock(segment, record, times, path, archive=None):
    """Validate archived steps when present, then recover earlier clock formats."""
    bound = "energies_sha256" in segment
    if times is None:
        if bound:
            _incompatible(path, "missing bound time series")
        segment.pop("sampling_time_ns", None)
        return
    count = len(times)
    if record and record.get("n_samples", count) != count:
        _incompatible(path, "window sample count differs from its archive")
    if bound and archive is not None and any(key in archive for key in GRID_KEYS):
        values = [archive.get(key) for key in GRID_KEYS]
        if any(v is None or v.ndim for v in values):
            _incompatible(path, "incomplete sampling grid")
        dt, eq, interval = (v.item() for v in values)
        if (type(dt) not in (int, float) or not math.isfinite(dt) or dt <= 0
                or type(eq) is not int or eq < 0 or type(interval) is not int or interval < 1):
            _incompatible(path, "invalid sampling grid")
        grid = SamplingClock(dt, eq, interval)
    else:
        grid = None if bound else _legacy_clock(segment, record, path)
    if grid is not None:
        clock = grid.record(count)
        if not np.allclose(times, grid.times_ps(count), rtol=1e-12, atol=1e-13):
            _incompatible(path, "sample times differ from the executed steps")
        if bound:
            for item in (segment, record):
                if item is not None and any(item.get(k) != v or type(item[k]) is bool for k, v in clock.items()):
                    _incompatible(path, "sampling grid differs from the archive")
        else:
            if record["steps"] != clock["steps"]:
                _incompatible(path, "legacy step count differs from the executed schedule")
            for item in (segment, record):
                for key in (*GRID_KEYS, "steps"):
                    if key in item and (type(item[key]) is bool or item[key] != clock[key]):
                        _incompatible(path, "conflicting inherited sampling grid")
            segment.update(clock)
            record.update(clock)
        return
    # Early bound archives only stored effective durations and times. Legacy
    # samples lacking a window record still establish spacing with two frames.
    if count > 1:
        interval = float((times[-1] - times[0]) / (len(times) - 1))
        if not np.allclose(np.diff(times), interval, rtol=1e-8, atol=1e-10):
            _incompatible(path, "nonuniform sample times")
    else:
        if not bound:
            segment.pop("sampling_time_ns", None)
            return
        eq = segment.get("equilibration_time_ns")
        if type(eq) not in (int, float) or not math.isfinite(eq):
            _incompatible(path, "missing single-sample equilibration offset")
        interval = float(times[0] - eq * 1000)
    if interval <= 0 or times[0] < interval - 1e-10:
        _incompatible(path, "invalid sample interval or equilibration offset")
    clock = {"equilibration_time_ns": max(0., float(times[0] - interval)) / 1000,
             "sampling_time_ns": len(times) * interval / 1000}
    if bound:
        if any(not _same_time(segment.get(k), v) for k, v in clock.items()):
            _incompatible(path, "segment durations differ from the archived time series")
        if record and any(not _same_time(record.get(k), v)
                          for k, v in {**clock, "sample_interval_ps": interval}.items()):
            _incompatible(path, "window durations differ from the archived time series")
    else:
        segment.update(clock)
        if record:
            record.update(clock, sample_interval_ps=interval)


def sampling_total(segments):
    if any("sampling_time_ns" not in seg for seg in segments):
        return None
    return math.fsum(seg["sampling_time_ns"] for seg in segments)


def reconcile_total(record, path):
    """Publish corrected legacy totals in memory only. Never invent missing times."""
    total = sampling_total(record["segments"])
    if all("energies_sha256" in seg for seg in record["segments"]):
        if not _same_time(record.get("total_sampling_time_ns"), total):
            _incompatible(path, "window total differs from its verified segment durations")
    record["total_sampling_time_ns"] = total


def verify_segment(data, index, segment, archive, samples, *, latest):
    """Check physical evidence even for archives predating content digests."""
    path = Path(segment["energies_file"])
    temp = data.get("temperature_kelvin")
    pressure = data.get("pressure_bar")
    record = data["windows"][index] if latest else None
    original = None
    if "sampling_sha256" in archive or "energies_sha256" in segment or "state_sha256" in segment:
        if not (temp and segment.get("state_sha256") and segment.get("energies_sha256")):
            _incompatible(path, "missing temperature or segment digests")
        stored = archive.get("sampling_sha256")
        expected = sampling_digest(data["identity"], index, temp, pressure, data.get("restraint"),
                                   segment["state_sha256"])
        if stored is None or stored.ndim or stored.item() != expected:
            _incompatible(path, "archive belongs to different sampling conditions or restart state")
    elif data.get("schema_version") == 2:
        data["legacy_segments"] = True
        # After extension the top-level record describes the newest samples.
        # The old writer kept each segment's own record next to its archive.
        sidecar = path.with_name("window.json")
        if sidecar.is_file():
            original = json.loads(sidecar.read_text())
            if not isinstance(original, dict) or original.get("index") != index:
                _incompatible(path, "invalid legacy segment record")

    def vector(name):
        raw = archive.get(name)
        if raw is None:
            return None
        values = np.asarray(raw, dtype=float)
        if values.shape != (samples.shape[1],) or not np.isfinite(values).all():
            _incompatible(path, f"invalid {name} length or values")
        return values

    times = vector("time_ps")
    if data.get("schema_version") == 2 and "energies_sha256" not in segment:
        record = _legacy_record(segment, record, original, times, path)
    if data.get("legacy_hmr_default"):
        _verify_legacy_steps(record, times, path)
    if data.get("schema_version") == 2 or "energies_sha256" in segment:
        _resolve_clock(segment, record, times, path, archive)
    volumes = vector("volume_nm3")
    if volumes is not None and (np.any(volumes < 0) or (pressure and np.any(volumes == 0))):
        _incompatible(path, "invalid sample volumes")
    potential = vector("potential_kj_mol")
    if potential is not None:
        if temp is None or (pressure and volumes is None):
            _incompatible(path, "temperature or pressure-volume evidence missing")
        pv = pressure * BAR_NM3_TO_KJ_MOL * volumes if pressure else 0.0
        if not np.allclose(samples[index] * (KB_KJ_MOL_K * temp), potential + pv, rtol=1e-9, atol=1e-8):
            _incompatible(path, "reduced potentials disagree with the indexed temperature or pressure")
        if record and "mean_potential_kj_mol" in record:
            value = record["mean_potential_kj_mol"]
            if type(value) not in (float, int) or not math.isclose(potential.mean(), value, abs_tol=1e-9):
                _incompatible(path, "sampled potential differs from the window record")
    return volumes
