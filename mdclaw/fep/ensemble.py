"""Thermodynamic ensemble checks shared by FEP extension and analysis."""

from __future__ import annotations

import math
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from mdclaw._common import sha256_file
from mdclaw.fep.identity import FepRunError
from mdclaw.fep.samples import reconcile_total, verify_segment, verify_window


def ensemble_settings(data: dict) -> tuple[str | None, float | None]:
    """An explicit null or zero pressure specifies NVT. Absence is unknown."""
    name = data.get("ensemble")
    if "pressure_bar" not in data and name is None:
        return None, None
    pressure = data.get("pressure_bar")
    if pressure == 0:
        pressure = None
    inferred = "NPT" if pressure is not None else "NVT"
    if (name is not None and name != inferred) or (pressure is not None and
            (not isinstance(pressure, (int, float)) or not math.isfinite(pressure) or pressure <= 0)):
        raise FepRunError("fep_windows_incompatible", f"invalid ensemble={name!r}, pressure_bar={pressure!r}")
    return inferred, pressure


def compare_ensembles(left: dict, right: dict, warnings: list[str]) -> list[str]:
    """Compare two legs, retaining legacy reports without ensemble metadata."""
    try:
        a, b = ensemble_settings(left), ensemble_settings(right)
    except FepRunError as exc:
        return [str(exc)]
    if a != b:
        return [f"ensemble/pressure_bar: {a} vs {b}"]
    if a[0] is None:
        warnings.append("could not verify ensemble and pressure_bar: both legacy reports lack ensemble metadata")
    return []


def state_box(path: Path):
    """Use the same box that the portable XML restart loader will restore."""
    from openmm import XmlSerializer, unit

    try:
        state = XmlSerializer.deserialize(path.read_text())
        return state.getPeriodicBoxVectors(asNumpy=True).value_in_unit(unit.nanometer)
    except Exception as exc:
        raise FepRunError("fep_windows_incompatible", f"cannot verify NVT box in {path}: {exc}") from exc


def verify_box(expected, actual, source):
    """Return a JSON-safe cell. Equal volume is insufficient for triclinic boxes."""
    try:
        box = np.asarray(actual, dtype=float)
    except (TypeError, ValueError) as exc:
        raise FepRunError("fep_windows_incompatible", f"{source}: invalid NVT box") from exc
    if (box.shape != (3, 3) or not np.isfinite(box).all() or np.linalg.det(box) <= 0
            or (expected is not None and not np.allclose(box, expected, atol=1e-9, rtol=1e-9))):
        raise FepRunError("fep_windows_incompatible", f"{source}: invalid or different fixed NVT box vectors")
    return box.tolist()


def archive_identity(path: Path) -> tuple[int, int]:
    """Use the same physical file identity for ownership and deduplication."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino


@contextmanager
def energy_archive(path: Path, index: int, n_states: int, segment: dict, *, owners=None):
    """Validate a segment before either extending it or reading it for MBAR."""
    try:
        if owners is not None:
            owner = owners.setdefault(archive_identity(path), index)
            if owner != index:
                raise FepRunError("fep_windows_incompatible", f"{path}: shared by windows {owner} and {index}")
        if "energies_sha256" in segment and sha256_file(path) != segment["energies_sha256"]:
            raise FepRunError("fep_windows_incompatible", f"{path}: archive differs from its sampled segment")
        n_samples = segment.get("n_samples")
        with np.load(path, allow_pickle=False) as energies:
            if "u_kn" not in energies.files:
                raise ValueError("missing u_kn samples")
            samples = np.asarray(energies["u_kn"], dtype=float)
            if samples.ndim != 2 or not samples.shape[1] or not np.isfinite(samples).all():
                raise ValueError("expected a nonempty finite u_kn matrix")
            if samples.shape[0] != n_states:
                raise FepRunError("fep_windows_incompatible",
                                  f"{path} has {samples.shape[0]} states, protocol has {n_states}")
            if n_samples is not None and (type(n_samples) is not int or n_samples != samples.shape[1]):
                raise FepRunError("fep_windows_incompatible", f"{path}: sample count differs from its segment")
            # Schema-1 files can lack a window label. Never disregard one
            # that is present, even for an NPT or carried-over window.
            label = energies.get("lambda_index")
            if label is not None and (label.ndim or label.dtype.kind not in "iu" or label.item() != index):
                raise FepRunError("fep_windows_incompatible", f"{path}: lambda_index differs from window {index}")
            yield energies, samples
    except (OSError, EOFError, TypeError, KeyError, ValueError, OverflowError, zipfile.BadZipFile, zlib.error) as exc:
        raise FepRunError("fep_windows_missing", f"cannot read {path}: {exc}") from exc


def _legacy_periodicity(data: dict) -> bool:
    """Only the indexed System can distinguish a placeholder from a real cell."""
    import hashlib

    from openmm import XmlSerializer

    path = data.get("system_xml_file")
    if not path:
        raise FepRunError("fep_windows_incompatible",
                          f"{data['index_file']}: legacy NVT samples require the indexed system.xml")
    try:
        xml = Path(path).read_bytes()
        if hashlib.sha256(xml).hexdigest() != data["identity"].get("system_sha256"):
            raise ValueError("different System digest")
        return XmlSerializer.deserialize(xml.decode()).usesPeriodicBoundaryConditions()
    except Exception as exc:
        raise FepRunError("fep_windows_incompatible",
                          f"{data['index_file']}: cannot verify legacy NVT periodicity from {path}: {exc}") from exc


def sampled_box(data: dict, *, owners=None):
    """Validate every segment and recover the fixed NVT box, when present.

    Older energy files have only volumes. For periodic samples their paired
    per-segment state.xml is needed to recover the full fixed cell.
    """
    ensemble, _ = ensemble_settings(data)
    if any(record.get("ensemble", ensemble) != ensemble for record in data["windows"].values()):
        raise FepRunError("fep_windows_incompatible", "window ensemble differs from its index")
    expected = data.get("fixed_box_nm")
    if expected is not None:
        expected = verify_box(None, expected, data.get("index_file"))
    identity = data["identity"]
    legacy_periodic = None
    missing_volume = False
    periodic = identity.get("is_periodic")

    def check_periodic(value, source):
        nonlocal periodic
        if periodic is not None and periodic != value:
            raise FepRunError("fep_windows_incompatible", f"{source}: inconsistent NVT box or periodicity")
        periodic = value

    if expected is not None or ensemble == "NPT":
        check_periodic(True, data.get("index_file"))
    if owners is None:
        owners = {}
    n_states = len(data["protocol"]["windows"])
    for index, record in data["windows"].items():
        verify_window(record, data["protocol"]["windows"][index], data["index_file"])
        for segment in record["segments"]:
            path = Path(segment["energies_file"])
            with energy_archive(path, index, n_states, segment, owners=owners) as (energies, samples):
                volumes = verify_segment(data, index, segment, energies, samples,
                                         latest=segment is record["segments"][-1])
                if ensemble == "NPT":
                    continue
                box = energies.get("fixed_box_nm")
            if box is None and volumes is None:
                # Schema-1 analytical data can lack any evidence of periodicity.
                missing_volume = True
                continue
            if box is None and np.all(volumes == 0):
                check_periodic(False, path)
                continue
            if box is None:
                if legacy_periodic is None:
                    legacy_periodic = _legacy_periodicity(data)
                check_periodic(legacy_periodic, path)
                if not legacy_periodic:
                    continue
                box = state_box(path.with_name("state.xml"))
            check_periodic(True, path)
            expected = verify_box(expected, box, path)
            if volumes is None or not np.allclose(volumes, np.linalg.det(expected), atol=1e-8, rtol=1e-8):
                raise FepRunError("fep_windows_incompatible", f"{path}: sampled volumes contradict the fixed NVT box")
        reconcile_total(record, data["index_file"])
    if periodic and missing_volume:
        raise FepRunError("fep_windows_incompatible", "periodic NVT samples lack a verifiable box")
    if periodic is not None:
        identity["is_periodic"] = periodic
    return expected


def starting_box(xml_inputs, ensemble, parent: dict, indices: list[int], eq_restart: Path | None):
    """Validate all periodic NVT starts before claiming the node or sampling."""
    expected = parent.get("fixed_box_nm")
    if ensemble != "NVT" or not xml_inputs.is_periodic:
        return None
    windows = parent.get("windows") or {}
    if windows and expected is None:
        raise FepRunError("fep_windows_incompatible", "parent NVT samples lack a verifiable periodic box")
    # Only starts that actually supply new frames enter the comparison.
    # Binary checkpoints are checked inside the live Context instead.
    starts = {Path(windows[i]["state_file"]) if i in windows else eq_restart for i in indices}
    for start in starts:
        if start is None:
            from openmm import unit

            box = [v.value_in_unit(unit.nanometer) for v in xml_inputs.box_vectors]
        elif start.suffix == ".xml":
            box = state_box(start)
        else:
            continue
        expected = verify_box(expected, box, start or "topology")
    return expected
