"""Local preparation → OPC box → topology with a cross-chain crystal water."""

import asyncio
from pathlib import Path

import pytest

from tests.pipeline_helpers import require_protein_preparation_stack, require_topology_builder_stack

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _calcium_site_job(tmp_path, small_pdb, sampling_stage):
    require_protein_preparation_stack()
    from mdclaw.research.fetch import fetch_structure
    from mdclaw.study.workflow import bootstrap_md_workflow

    # The artificial site tests identity and reporting, not binding stability.
    source = tmp_path / "site.pdb"
    source.write_text(Path(small_pdb).read_text().split("END")[0] +
                      "HETATM   24 CA    CA A 101       2.300   5.800   1.000  1.00 10.00          CA\n"
                      "HETATM   25  O   HOH W 201       2.300   8.200   1.000  1.00 10.00           O\nEND\n")
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Track a calcium-site water",
                                 sampling_stage=sampling_stage)
    job = boot["job_dir"]
    fetched = asyncio.run(fetch_structure(file_path=str(source), job_dir=job, node_id=boot["source_node_id"]))
    assert fetched["success"], fetched
    return job


def test_retained_water_through_opc_topology(tmp_path, small_pdb):
    require_topology_builder_stack()
    from mdclaw._node import create_node, read_node
    from mdclaw.amber.build_system import build_amber_system
    from mdclaw.solvation.water import solvate_structure
    from mdclaw.structure.prepare_complex import prepare_complex

    job = _calcium_site_job(tmp_path, small_pdb, "prod")

    def run(stage, tool, key, **kwargs):
        node = create_node(job, stage)["node_id"]
        result = tool(job_dir=job, node_id=node, **kwargs)
        assert result["success"], result
        assert read_node(job, node)["metadata"][key] == result[key]
        return result[key]

    prep = run("prep", prepare_complex, "crystal_waters")
    assert [w["resnum"] for w in prep["kept"]] == [201]
    solv = run("solv", solvate_structure, "crystal_waters", water_model="opc")
    assert solv["count"] == 1
    report = run("topo", build_amber_system, "metal_coordination")
    assert report["status"] == "compared"
    assert report["sites"][0]["waters"]["prepared"] == 1


def test_fep_solv_records_zero_retained_waters(tmp_path, small_pdb):
    from mdclaw._node import create_node, read_node
    from mdclaw.solvation.water import solvate_structure
    from mdclaw.structure.crystal_waters import topology_water_count
    from mdclaw.structure.prepare_complex import prepare_complex
    from tests.pipeline_helpers import require_packmol_memgen

    require_packmol_memgen()
    job = _calcium_site_job(tmp_path, small_pdb, "fep")
    prep = prepare_complex(job_dir=job, node_id=create_node(job, "prep")["node_id"])
    assert prep["success"] and prep["crystal_waters"]["kept_count"] == 0
    assert prep["crystal_waters"]["dropped"][0]["reason"] == "unsupported_fep"
    solv = create_node(job, "solv")["node_id"]
    box = solvate_structure(job_dir=job, node_id=solv, water_model="opc")
    assert box["success"] and box["statistics"]["bulk_waters"] > 0
    assert read_node(job, solv)["metadata"]["crystal_waters"] == {"count": 0}
    topo = create_node(job, "topo")["node_id"]
    assert topology_water_count(Path(box["output_file"]), job, topo) == 0
