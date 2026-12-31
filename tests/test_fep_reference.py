"""Positional targets belong to the Hamiltonian even for identical XML inputs."""

import pytest

from mdclaw.fep.analysis import FepAnalysisError, collect_windows
from mdclaw.fep.run import run_fep
from tests import test_fep


@pytest.mark.slow
@pytest.mark.parametrize("operation", ["restart", "collect"])
def test_different_restraint_targets_cannot_share_a_leg(tmp_path, operation):
    topo = test_fep.TestVacuumPipeline._hybrid_triple(tmp_path)
    original = topo / "topology.pdb"
    shifted = topo / "shifted.pdb"
    shifted.write_text("".join(
        line[:30] + f"{float(line[30:38]) + 1:8.3f}" + line[38:]
        if line.startswith(("HETATM", "ATOM  ")) else line
        for line in original.read_text().splitlines(keepends=True)
    ))
    common = dict(system_xml_file=str(topo / "system.xml"), fep_protocol_file=str(topo / "fep_protocol.json"),
                  platform="Reference", sampling_time_ns=0.0001, equilibration_time_ns=0.0, sample_interval_ps=0.01,
                  lambda_indices="0", timestep_fs=1.0, hmr=False, random_seed=3,
                  restraint_atoms="CA", restraint_force_constant=50.0, output_dir=str(tmp_path / "run"))
    first = run_fep(**common, topology_pdb_file=str(original))
    assert first["success"], first
    if operation == "restart":
        other = run_fep(**common, topology_pdb_file=str(shifted), restart_windows_file=first["fep_windows"])
        assert other.get("code") == "fep_windows_incompatible", other
    else:
        other = run_fep(**common, topology_pdb_file=str(shifted))
        assert other["success"], other
        with pytest.raises(FepAnalysisError) as exc:
            collect_windows([first["fep_windows"], other["fep_windows"]])
        assert exc.value.code == "fep_windows_incompatible"
