"""Ion and solvent identities must agree with the templates that build the system."""

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.amber.build_system import build_amber_system
from mdclaw.openmm_system.build import build_openmm_system
from mdclaw.solvation import water
from tests.test_crystal_water_builds import _CELL
from tests.test_crystal_water_contracts import _atom
from tests.test_crystal_waters import _job, _water
from tests.test_openmm_system_server import _hydrogenated_dipeptide


def _ion(name, charge, element):
    return _atom(1, 101, 0, res=name)[:76] + f"{element:>2}{charge:>2}\n"


def _openmm(pdb, *xml):
    return build_openmm_system(pdb_file=str(pdb), output_dir=str(pdb.parent / "topo"),
                               forcefield_xml=list(xml), minimize=False, pablo_auto_download=False)


@pytest.mark.parametrize("name, charge, element", [
    ("AG1", "1+", "AG"), ("TL1", "1+", "TL"), ("AG1", "", "AG"), ("TL1", "", "TL"),
    ("CU", "1+", "CU"), ("A01", "1+", "AG"),
])
def test_fallback_rejects_incompatible_monoatomic_charge(tmp_path, monkeypatch, name, charge, element):
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    pdb = tmp_path / "ion.pdb"
    pdb.write_text(_ion(name, charge, element) + "END\n")
    r = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip3p",
                                salt=True, saltcon=0, dist=12)
    assert r.get("code") == "unsupported_ion_for_water_model", r.get("ion_counts")
    assert r["next_action"] and not r.get("output_file")


@pytest.mark.parametrize("tool", ["openmm", "amber"])
@pytest.mark.parametrize("name, element", [("AG1", "AG"), ("TL1", "TL"), ("CU", "CU"), ("A01", "AG")])
def test_preexisting_box_cannot_reassign_formal_charge(tmp_path, tool, name, element):
    pdb = tmp_path / "box.pdb"
    pdb.write_text(_CELL + _ion(name, "1+", element) + _atom(2, 102, 10, res="CL") + _water(1, 5) + "END\n")
    if tool == "openmm":
        result = _openmm(pdb, "amber14/tip3p.xml")
    else:
        (tmp_path / "box_dimensions.json").write_text(json.dumps(dict(box_a=32, box_b=32, box_c=32)))
        result = build_amber_system(pdb_file=str(pdb), output_dir=str(tmp_path / "topo"),
                                    water_model="tip3p", forcefield="ff14SB",
                                    pablo_auto_download=False, minimize_max_iterations=1)
    assert result.get("code") == "unsupported_ion_for_water_model", result.get("errors")
    assert result["next_action"] and not result.get("system_xml")


@pytest.mark.parametrize("xml", ["amber99sb.xml", "amber10.xml"])
def test_monatomic_aliases_resolve_nonbonded_type_charges(tmp_path, xml):
    pdb = tmp_path / "box.pdb"
    pdb.write_text(_CELL + _ion("NA", "1+", "NA") + _atom(2, 102, 10, res="CL") + _water(1, 5) + "END\n")
    r = _openmm(pdb, xml, "tip3p.xml")
    assert r["success"], r.get("errors")
    ions = ElementTree.parse(r["system_xml"]).findall("./Forces/Force[@type='NonbondedForce']/Particles/Particle")
    assert [float(p.get("q")) for p in ions[:2]] == pytest.approx([1, -1])


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("model", ["tip5p", "wrapped", "custom"])
def test_water_sites_must_match_the_solvation_bundle(tmp_path, direct, model):
    import openmm.app

    job, prep = _job(tmp_path, _hydrogenated_dipeptide(tmp_path).read_text(), x=10, source="argument")
    solv = create_node(job, "solv", parent_node_ids=[prep])["node_id"]
    pdb = tmp_path / "box.pdb"
    wet = Path(job, "nodes", prep, "artifacts/merged.pdb").read_text().split("END")[0]
    pdb.write_text(_CELL + wet + _water(2, -8) + "END\n")
    meta = {"water_model": "tip3p", "crystal_waters": {"count": 1, "residue_indices": [2]}}
    complete_node(job, solv, artifacts={"solvated_pdb": str(pdb)}, metadata=meta)
    (tmp_path / "solvation_metadata.json").write_text(json.dumps({"output_file": str(pdb), **meta}))
    xml = "tip5p.xml"
    if model == "wrapped":
        xml = str(tmp_path / "included.xml")
        (tmp_path / "included.xml").write_text('<ForceField><Include file="tip5p.xml"/></ForceField>')
    elif model == "custom":
        src = Path(openmm.app.__file__).parent / "data/tip5p.xml"
        xml = str(tmp_path / "custom.xml")
        Path(xml).write_text(src.read_text().replace("tip5p-", "lab-"))
    topo = create_node(job, "topo", parent_node_ids=[solv])["node_id"]
    if direct:
        result = _openmm(pdb, "amber14-all.xml", xml)
    else:
        result = build_openmm_system(job_dir=job, node_id=topo, minimize=False,
                                     pablo_auto_download=False, forcefield_xml=["amber14-all.xml", xml])
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert "tip3p" in result["next_action"]
    assert read_node(job, topo)["status"] == "pending"


def test_ion_name_from_external_xml_must_match_pdb_charge(tmp_path):
    # A name outside the Amber catalog can be valid for the loaded XML.
    for charge in ("2+", "1+"):
        folder = tmp_path / charge
        folder.mkdir()
        pdb = folder / "box.pdb"
        pdb.write_text(_CELL + _ion("CAL", charge, "CA") + _atom(2, 102, 6, res="CL")
                       + _atom(3, 103, 12, res="CL") + _water(1, -5) + "END\n")
        result = _openmm(pdb, "charmm36/water.xml")
        if charge == "1+":
            assert result.get("code") == "unsupported_ion_for_water_model"
        else:
            assert result["success"], result.get("errors")
            ions = ElementTree.parse(result["system_xml"]).findall(
                "./Forces/Force[@type='NonbondedForce']/Particles/Particle")
            assert [float(p.get("q")) for p in ions[:3]] == pytest.approx([2, -1, -1])


@pytest.mark.parametrize("model", ["tip5pew", "tip4p2005"])
def test_non_hoh_templates_cannot_change_the_number_of_water_sites(tmp_path, model):
    pdb = tmp_path / "box.pdb"
    pdb.write_text(_CELL + _water(1, 0) + _water(2, 5) + "END\n")
    (tmp_path / "solvation_metadata.json").write_text(json.dumps({
        "output_file": str(pdb), "water_model": "tip3p",
        "crystal_waters": {"count": 1, "residue_indices": [0]},
    }))
    result = _openmm(pdb, f"charmm36/{model}.xml")
    assert result.get("code") == "solvation_topology_water_model_mismatch", result.get("errors")
    assert not result.get("system_xml")


@pytest.mark.parametrize("name,element", [("CU", "CU"), ("A01", "AG")])
@pytest.mark.parametrize("stage", ["topo", "solv"])
def test_alternate_ion_positions_preserve_formal_charge(tmp_path, monkeypatch, name, element, stage):
    pdb = tmp_path / "box.pdb"
    ions = "".join(_atom(i, 101, x, alt=a, res=name, occ=occ)[:76] + f"{element}1+\n"
                   for i, x, a, occ in [(1, 0, "A", .6), (2, .6, "B", .4)])
    if stage == "solv":
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
        pdb.write_text(ions + "END\n")
        r = water.solvate_structure(pdb_file=str(pdb), output_dir=str(tmp_path), water_model="tip3p",
                                    salt=True, saltcon=0, dist=12)
    else:
        pdb.write_text(_CELL + ions + _atom(3, 102, 6, res="CL") + _atom(4, 103, 12, res="CL")
                       + _water(1, -5) + "END\n")
        r = _openmm(pdb, "amber14/tip3p.xml")
    assert r.get("code") == "unsupported_ion_for_water_model", r.get("errors")
