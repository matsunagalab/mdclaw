"""Interrupted energy writes must not escape the FEP error contract."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.analysis import analyze_fep
from tests.test_fep import _harmonic_windows


@pytest.mark.parametrize("ensemble", ["NVT", "NPT"])
@pytest.mark.parametrize("damage", ["truncated", "empty", "no_samples"])
def test_unreadable_energy_archive(tmp_path, ensemble, damage):
    indexes, _, _ = _harmonic_windows(tmp_path)
    index = indexes[0]
    obj = json.loads(index.read_text())
    obj.update(ensemble=ensemble, pressure_bar=None if ensemble == "NVT" else 1.0)
    index.write_text(json.dumps(obj))
    path = Path(obj["windows"]["0"]["segments"][0]["energies_file"])
    if damage == "truncated":
        path.write_bytes(path.read_bytes()[:-32])
    elif damage == "empty":
        path.write_bytes(b"")
    else:
        np.savez(path, volume_nm3=np.zeros(5))
    result = analyze_fep(fep_windows_files=[str(index)], output_dir=str(tmp_path / "out"))
    assert result.get("code") == "fep_windows_missing", result
    assert str(path) in str(result["errors"])
    assert not (tmp_path / "out").exists()
