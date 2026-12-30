"""A solvated parent must have one physically possible periodic cell."""

import json

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.amber.build_system import build_amber_system
from mdclaw.fep.abfe import build_decoupled_system
from mdclaw.fep.build import build_hybrid_system
from mdclaw.openmm_system.build import build_openmm_system
from tests.test_crystal_water_builds import _CELL
from tests.test_crystal_waters import _water
from tests.test_phosphorylation import _atom_line


def _box(tmp_path, header="", *, bundled=True, solute=""):
    pdb = tmp_path / "solvated.pdb"
    pdb.write_text(header + solute + _water(1, 12) + "END\n")
    if bundled:
        record = {"output_file": pdb.name, "water_model": "tip3p", "crystal_waters": {"count": 0}}
        if header:
            record["box_dimensions"] = dict(box_a=32, box_b=32, box_c=32)
        (tmp_path / "solvation_metadata.json").write_text(json.dumps(record))
    return pdb


def _assert_refusal(result):
    assert result.get("code") == "explicit_solvent_box_dimensions_missing", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("dag", [True, False], ids=["legacy-solv", "portable"])
@pytest.mark.parametrize("builder", ["hybrid-amber", "hybrid-openmm", "decoupled"])
def test_missing_alchemical_cell_is_not_vacuum(tmp_path, monkeypatch, dag, builder):
    solute = _atom_line(1, "CA", "ALA", "A", 1, 0, 0, 0, "C")
    pdb = _box(tmp_path, bundled=not dag, solute=solute)
    if dag:
        job = str(tmp_path / "job")
        prep = create_node(job, "prep")["node_id"]
        merged = tmp_path / "prepared.pdb"
        merged.write_text(solute + "END\n")
        complete_node(job, prep, artifacts={"merged_pdb": str(merged)})
        solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
        complete_node(job, solv, artifacts={"solvated_pdb": str(pdb)}, metadata={"water_model": "tip3p"})
        topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
        args = dict(job_dir=job, node_id=topo)
    else:
        args = dict(pdb_file=str(pdb), output_dir=str(tmp_path / "out"))

    def unexpected_build(*args, **kwargs):
        pytest.fail("Started an end-state build with no periodic cell for solvated input")

    monkeypatch.setattr("mdclaw.fep.build.write_mutant_pdb", unexpected_build)
    monkeypatch.setattr("mdclaw.amber.build_system.build_amber_system", unexpected_build)
    if builder == "decoupled":
        result = build_decoupled_system(**args, ligand_chemistry=[{"residue_name": "LIG", "net_charge": 0}])
    else:
        result = build_hybrid_system(**args, mutation="A:A1G", endstate_builder=builder.split("-")[1],
                                     forcefield_xml=["amber14-all.xml", "amber14/tip3p.xml"])
    _assert_refusal(result)
    if dag:
        assert read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("builder", [build_openmm_system, build_amber_system])
@pytest.mark.parametrize("bundled", [True, False])
def test_conflicting_cryst1_records_are_refused(tmp_path, builder, bundled):
    pdb = _box(tmp_path, _CELL + _CELL.replace("32.000", "35.000"), bundled=bundled)
    options = (dict(forcefield_xml=["amber14/tip3p.xml"], minimize=False) if builder is build_openmm_system
               else dict(minimize_max_iterations=1))
    result = builder(pdb_file=str(pdb), output_dir=str(tmp_path / "out"), pablo_auto_download=False, **options)
    _assert_refusal(result)


@pytest.mark.parametrize("angles", [(270, 90, 90), (90, 90, 180), (40, 40, 120), (120, 120, 120)])
@pytest.mark.parametrize("bundled", [True, False])
def test_openmm_invalid_cryst1_geometry_is_refused(tmp_path, bundled, angles):
    header = _CELL[:33] + "".join(f"{angle:7.2f}" for angle in angles) + _CELL[54:]
    pdb = _box(tmp_path, header, bundled=bundled)
    result = build_openmm_system(pdb_file=str(pdb), output_dir=str(tmp_path / "out"),
                                 forcefield_xml=["amber14/tip3p.xml"], minimize=False, pablo_auto_download=False)
    _assert_refusal(result)
