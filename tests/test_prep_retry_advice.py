"""A mismatched prep invocation can still honor the original conditions."""

import shlex

import pytest

from tests.test_md_run_guard import _cli
from tests.test_water_route_constraints import _zinc_study


@pytest.mark.parametrize("mode", ["none", "all"])
def test_rejected_default_offers_original_node(tmp_path, capsys, mode):
    opts = _zinc_study(tmp_path, "explicit", keep_waters=mode)
    job, node = opts["job_dir"], opts["node_id"]
    code, result = _cli(["--job-dir", job, "--node-id", node, "prepare_complex", "--no-process-proteins"], capsys)
    assert code == 1 and result["code"] == "node_execution_context_invalid"
    assert "create_node" not in result["next_action"]
    assert f"--keep-waters {mode}" in result["next_action"]
    argv = shlex.split(result["next"]["run_command"])
    assert argv[argv.index("--node-id") + 1] == node
    assert argv[argv.index("--keep-waters") + 1] == mode
