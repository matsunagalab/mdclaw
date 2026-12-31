"""A malformed FEP parent must never enter sampling or MBAR."""

import json
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.analysis import analyze_fep
from mdclaw.fep.run import run_fep
from tests.test_fep import _harmonic_windows


@pytest.mark.parametrize("damage", [
    [], {"windows": [1]}, {"windows": {"bad": {}}}, {"windows": {"-1": {}}},
    {"windows": {"5": {}}}, {"windows": {"0": []}}, {"windows": {"0": {"segments": [1]}}},
    {"windows": {"0": {"segments": [{}]}}}, {"windows": {"0": {"segments": {"x": {}}}}},
    {"windows": {"0": {"index": 1}}}, {"windows": {"0": {"state_file": 7}}},
    {"system_xml_file": [1]}, {"temperature_kelvin": "hot"}, {"restraint": [1]},
    {"lambda_indices": [0, "bad"]}, {"lambda_indices": [1, 1]}, {"carried_over_windows": [99]},
    {"windows": {"0": {"segments": [{"energies_file": "a.npz", "sampling_time_ns": -1}]}}},
])
@pytest.mark.parametrize("operation", ["analyze", "extend"])
def test_invalid_window_index_refused_before_output(tmp_path, damage, operation):
    paths, protocol, _ = _harmonic_windows(tmp_path)
    path = paths[0]
    data = json.loads(path.read_text())
    if isinstance(damage, dict):
        if "windows" in damage and isinstance(damage["windows"], dict):
            for key, record in damage["windows"].items():
                data["windows"][key] = {**data["windows"]["0"], **record} if isinstance(record, dict) else record
        else:
            data.update(damage)
    else:
        data = damage
    path.write_text(json.dumps(data))
    out = tmp_path / "out"
    if operation == "analyze":
        result = analyze_fep(fep_windows_files=[str(path)], output_dir=str(out))
    else:
        result = run_fep(system_xml_file=str(tmp_path / "unused.xml"), fep_protocol_file=str(protocol),
                         topology_pdb_file=str(tmp_path / "unused.pdb"), platform="Reference",
                         restart_windows_file=str(path), output_dir=str(out))
    assert result.get("code") == "fep_windows_missing", result
    assert str(path) in result["message"]
    assert result["next_action"]
    assert not out.exists()


@pytest.mark.parametrize("error", ["temperature", "box", "argument", "incomplete"])
def test_analysis_retry_requires_correctable_input(tmp_path, error):
    from mdclaw._envelope import dag_context
    from mdclaw._node import complete_node, create_node, init_progress_v3, read_node
    from mdclaw.node.failure import trace_failure

    job = str(tmp_path / "job")
    init_progress_v3(job)
    eq = create_node(job, "eq")["node_id"]
    complete_node(job, eq, artifacts={})
    indexes, _, _ = _harmonic_windows(tmp_path, split_nodes=True)
    if error == "incomplete":
        indexes = indexes[:1]
    parents = []
    for i, path in enumerate(indexes):
        fep = create_node(job, "fep", parent_node_ids=[eq])["node_id"]
        parents.append(fep)
        base = Path(job) / "nodes" / fep / "artifacts"
        base.mkdir(exist_ok=True)
        data = json.loads(path.read_text())
        box = np.eye(3)
        if i and error == "temperature":
            data["temperature_kelvin"] = 310
        if i and error == "box":
            box[1, 0] = 0.1
        data["fixed_box_nm"] = box.tolist()
        for record in data["windows"].values():
            energy = Path(record["segments"][0]["energies_file"])
            np.savez(energy, u_kn=np.zeros((5, 12)), fixed_box_nm=box, volume_nm3=np.ones(12))
        (base / "fep_windows.json").write_text(json.dumps(data))
        complete_node(job, fep, artifacts={"fep_windows": "artifacts/fep_windows.json"})
    node = create_node(job, "analyze", parent_node_ids=parents, conditions={"analysis_data_scope": "alchemical"})["node_id"]
    correctable = error == "argument"
    result = analyze_fep(job_dir=job, node_id=node, discard_fraction=2 if correctable else 0)
    expected = {"argument": "invalid_parameter_value", "incomplete": "fep_windows_incomplete"}
    assert result["code"] == expected.get(error, "fep_windows_incompatible")
    assert read_node(job, node)["status"] == "pending"
    step = dag_context(job, node, {})["next"]
    trace = trace_failure(job, node)
    assert step["action"] == ("run" if correctable else "branch")
    assert trace["can_retry_same_node"] is correctable
    if not correctable:
        assert result["retry_same_node"] is False
        assert "compatible" in result["next_action"] and "analyze" in result["next_action"]
        assert "create_command" not in step
        assert trace["recovery_options"][-1]["message"] == step["note"] == result["next_action"]
