"""A derived Boresch topology may only reissue verified parent settings."""

import json
from pathlib import Path

import pytest

from mdclaw.fep.abfe import ABFE_KIND, add_boresch_restraint
from mdclaw.fep.decouple import decouple_ligand
from mdclaw.fep.identity import write_manifest
from mdclaw.fep.run import run_fep
from tests.test_abfe import _complex_topology, _frames
from tests.test_fep_sampling_contract import _RUN, _state


@pytest.mark.slow
@pytest.mark.parametrize("alpha", [0.5, 0.9])
def test_restraint_cannot_rebind_another_system(tmp_path, alpha):
    openmm = pytest.importorskip("openmm")
    from openmm import app

    top, ligand = _complex_topology()
    xyz = _frames(0.01)[0]
    system = openmm.System()
    nb = openmm.NonbondedForce()
    bonds = openmm.HarmonicBondForce()
    for i in range(top.getNumAtoms()):
        system.addParticle(12.0)
        nb.addParticle(0.0, 0.08, 0.01)
    for i, j in zip(ligand, ligand[1:]):
        bonds.addBond(i, j, 0.15, 100.0)
    system.addForce(nb)
    system.addForce(bonds)
    with (tmp_path / "top.pdb").open("w") as f:
        app.PDBFile.writeFile(top, xyz, f)
    state = _state(system, xyz, tmp_path / "state.xml")
    for value in (0.5, 0.9):
        built, report = decouple_ligand(system, ligand, softcore_alpha=value)
        files = {"system_xml": tmp_path / f"system{value}.xml", "hybrid_manifest": tmp_path / f"manifest{value}.json"}
        files["system_xml"].write_text(openmm.XmlSerializer.serialize(built))
        write_manifest(files, dict(kind=ABFE_KIND, leg="complex", ligand={"residue_name": "LIG"}, ligand_atom_indices=ligand,
                                   decoupling_report=report, softcore_alpha=value, restraint_required=True,
                                   schedules={"elec_lambdas": [1., 0.], "sterics_lambdas": [1., 0.]}))
    result = add_boresch_restraint(
        system_xml_file=str(tmp_path / f"system{alpha}.xml"), topology_pdb_file=str(tmp_path / "top.pdb"),
        state_xml_file=state, hybrid_manifest_file=str(tmp_path / "manifest0.5.json"), platform="Reference",
        output_dir=str(tmp_path / "boresch"), sampling_time_ps=0.02, frame_interval_ps=0.002, random_seed=1234)
    if alpha != 0.5:
        assert result.get("code") == "abfe_topology_required", result
        assert not (tmp_path / "boresch").exists()
    else:
        assert result["success"], result
        assert json.loads(Path(result["hybrid_manifest"]).read_text())["softcore_alpha"] == alpha
        sampled = run_fep(**_RUN, lambda_indices="0", system_xml_file=result["system_xml"],
                          topology_pdb_file=result["topology_pdb"], state_xml_file=result["state_xml"],
                          fep_protocol_file=result["fep_protocol"], pressure_bar=0, output_dir=str(tmp_path / "run"))
        assert sampled["success"], sampled
