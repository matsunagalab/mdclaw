"""Each energy archive belongs to exactly one sampled lambda window."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.analysis import analyze_fep, estimate_ddg
from mdclaw.fep.run import run_fep
from tests.test_fep import TestVacuumPipeline as _Vacuum, _harmonic_windows


@pytest.mark.slow
@pytest.mark.parametrize("damage", ["swap", "duplicate", "short", "detail", "index_array", "count"])
def test_bad_parent_rejected_before_sampling_or_analysis(tmp_path, damage):
    topo = _Vacuum._hybrid_triple(tmp_path)
    run = dict(system_xml_file=str(topo / "system.xml"), topology_pdb_file=str(topo / "topology.pdb"),
               fep_protocol_file=str(topo / "fep_protocol.json"), platform="Reference", hmr=False,
               sampling_time_ns=0.00008, sample_interval_ps=0.008, pressure_bar=0, equilibration_time_ns=0, random_seed=3)
    first = run_fep(**run, output_dir=str(tmp_path / "sampled"))
    assert first["success"], first
    path = Path(first["fep_windows"])
    data = json.loads(path.read_text())
    a, b = [data["windows"][str(i)]["segments"][0] for i in range(2)]
    if damage == "swap":
        a["energies_file"], b["energies_file"] = b["energies_file"], a["energies_file"]
    elif damage == "duplicate":
        b["energies_file"] = a["energies_file"]
    elif damage == "detail":
        data["leg_identity"].update(charge_correction="none", charge_correction_detail=["bad"])
    elif damage == "count":
        a["n_samples"] += 1
    else:
        archive = path.parent / a["energies_file"]
        with np.load(archive) as energies:
            obj = dict(energies)
        if damage == "short":
            obj["u_kn"] = obj["u_kn"][:2]
        else:
            obj["lambda_index"] = [0]
        np.savez(archive, **obj)
    path.write_text(json.dumps(data))
    out = tmp_path / "refused"
    extended = run_fep(**run, restart_windows_file=str(path), lambda_indices="2", output_dir=str(out))
    analyzed = analyze_fep(fep_windows_files=[str(path)], output_dir=str(out), subsample=False)
    for result in (extended, analyzed):
        assert result.get("code") == "fep_windows_incompatible", result
        assert result["next_action"]
    assert not out.exists()


def test_legacy_archive_may_repeat_only_in_its_own_window(tmp_path):
    files, _, _ = _harmonic_windows(tmp_path, split_nodes=True)
    left, right = [json.loads(p.read_text()) for p in files]
    right["windows"]["2"]["segments"] = left["windows"]["0"]["segments"]
    files[1].write_text(json.dumps(right))
    result = analyze_fep(fep_windows_files=list(map(str, files)), output_dir=str(tmp_path / "out"))
    assert result.get("code") == "fep_windows_incompatible", result
    assert not (tmp_path / "out").exists()


def test_missing_legacy_periodicity_recommends_reanalysis(tmp_path):
    paths = []
    for label, identity in [("old", {}), ("new", {"is_periodic": False})]:
        path = tmp_path / f"{label}.json"
        path.write_text(json.dumps(dict(dG_kj_mol=3, leg_identity=identity)))
        paths.append(str(path))
    result = estimate_ddg(*paths, output_file=str(tmp_path / "ddg.json"))
    assert result["code"] == "fep_legs_incompatible"
    assert "analyze_fep" in result["next_action"]


@pytest.mark.parametrize("kind", ["same", "symlink", "hardlink"])
def test_parent_alias_of_one_archive_is_counted_once(tmp_path, kind):
    from mdclaw.fep.analysis import collect_windows

    files, _, _ = _harmonic_windows(tmp_path, n_states=3, n_samples=5)
    other = json.loads(files[0].read_text())
    segment = other["windows"]["0"]["segments"][0]
    original = Path(segment["energies_file"])
    alias = tmp_path / "alias.npz"
    if kind != "same":
        if kind == "hardlink":
            alias.hardlink_to(original)
        else:
            alias.symlink_to(original)
        segment["energies_file"] = str(alias)
    parent = tmp_path / "parent.json"
    parent.write_text(json.dumps(other))
    pooled = collect_windows([str(files[0]), str(parent)])
    assert [len(row) for row in pooled["windows"].values()] == [1, 1, 1]
    assert pooled["warnings"]
