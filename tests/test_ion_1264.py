"""The 12-6-4 ion model of build_amber_system (``ion_lj_model="12-6-4"``).

The reference is the route Amber users take: tleap with the 12-6-4 frcmods,
ParmEd's ``add12_6_4``, and OpenMM's own prmtop reader.
"""

import importlib
import json
import os
import shutil
import subprocess
import sys

import pytest

pytest.importorskip("openmm")
pytest.importorskip("openmmforcefields")
pytest.importorskip("parmed")

import numpy as np  # noqa: E402
import openmm as mm  # noqa: E402
from openmm import app, unit  # noqa: E402

from mdclaw.amber import ion_1264  # noqa: E402
from mdclaw.amber.build_system import build_amber_system  # noqa: E402
from mdclaw.amber.openmm_build import _standard_ion_residue_templates  # noqa: E402
from mdclaw.forcefield_catalog import resolve_xml_bundle  # noqa: E402
from tests.test_crystal_waters import _water  # noqa: E402

_ELEMENTS = {"NA": "Na", "CL": "Cl", "TB": "Tb", "ZN": "Zn", "MG": "Mg", "EU": "Eu", "YT3": "Y", "IOD": "I"}
_BOX = {"box_a": 30.0, "box_b": 30.0, "box_c": 30.0}


def _is_c4(force):
    return isinstance(force, mm.CustomNonbondedForce)


def _is_nonbonded(force):
    return isinstance(force, mm.NonbondedForce)


def _energy_forces(system, positions, select):
    for force in system.getForces():
        force.setForceGroup(1 if select(force) else 0)
    context = mm.Context(system, mm.VerletIntegrator(0.001), mm.Platform.getPlatformByName("CPU"))
    context.setPositions(positions)
    state = context.getState(getEnergy=True, getForces=True, groups={1})
    return (state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole),
            state.getForces(asNumpy=True).value_in_unit(unit.kilojoule_per_mole / unit.nanometer))


def _ions_in_a_box(names, coords, water="opc", protein="ff14SB"):
    """A periodic System of bare ions converted to 12-6-4, with its positions."""
    topology = app.Topology()
    chain = topology.addChain()
    for name in names:
        residue = topology.addResidue(name, chain)
        topology.addAtom(name, app.Element.getBySymbol(_ELEMENTS.get(name, name)), residue)
    topology.setUnitCellDimensions(mm.Vec3(3, 3, 3))
    forcefield = app.ForceField(*resolve_xml_bundle(protein=protein, water=water))
    templates = _standard_ion_residue_templates(topology, water)
    system = forcefield.createSystem(topology, nonbondedMethod=app.PME, residueTemplates=templates)
    report = ion_1264.apply_ion_1264(system, topology, forcefield, water_model=water,
                                     residue_templates=templates)
    return system, report, coords


def test_ion_pairs_sum_both_directions_and_count_one_species_once():
    table = importlib.import_module("parmed.tools.add1264").DEFAULT_C4_PARAMS["OPC"]
    pol = ion_1264._read_polarizabilities(ion_1264._leap_parm_dir() / ion_1264.POLARIZABILITY_FILE)
    water = ion_1264.WATER_POLARIZABILITY
    expected = {
        ("Nd", "MG"): (table["Nd3"] * pol["Mg2+"] + table["Mg2"] * pol["Nd3+"]) / water,
        ("Nd", "Nd"): table["Nd3"] * pol["Nd3+"] / water,
    }
    for pair, c4 in expected.items():
        system, _, coords = _ions_in_a_box(pair, [(1.0, 1.0, 1.0), (1.4, 1.0, 1.0)])
        next(f for f in system.getForces() if _is_c4(f)).setUseLongRangeCorrection(False)
        energy, _ = _energy_forces(system, coords, _is_c4)
        assert energy == pytest.approx(-c4 * 4.184 / 4.0 ** 4, rel=1e-4), pair


def test_the_ion_lj_is_replaced_along_with_c4():
    system, report, _ = _ions_in_a_box(["Nd"], [(1, 1, 1)])
    _, sigma, epsilon = next(f for f in system.getForces() if _is_nonbonded(f)).getParticleParameters(0)
    values = report["ion_parameters"]["Nd3+"]
    assert (values["rmin_half_angstrom"], values["epsilon_kcal_mol"]) == (1.699, 0.13750834)
    assert sigma.value_in_unit(unit.angstrom) * 2 ** (1 / 6) / 2 == pytest.approx(1.699)
    assert epsilon.value_in_unit(unit.kilocalorie_per_mole) == pytest.approx(0.13750834)
    assert report["ion_counts"] == {"Nd3+": 1}


def test_an_ion_outside_the_set_is_refused():
    with pytest.raises(ion_1264.Ion1264Error) as refused:
        _ions_in_a_box(["EU"], [(1, 1, 1)])
    assert refused.value.code == "ion_1264_parameters_unavailable"
    assert "Eu2+" in str(refused.value)


def _pdb(path, residues):
    lines = [f"HETATM{n:5d} {name:<4s} {resname:>3s} A{n:4d}    {8.0 * n:8.3f}{5.0:8.3f}{5.0:8.3f}  1.00  0.00"
             f"          {element:>2s}\n" for n, (resname, name, element) in enumerate(residues, start=1)]
    path.write_text("".join(lines) + "END\n")
    return str(path)


def test_requests_that_cannot_be_met_are_refused_before_the_node_runs(tmp_path):
    from mdclaw._node import create_node, read_node

    ions = _pdb(tmp_path / "ions.pdb", [("ND", "ND", "ND"), ("CL", "CL", "CL")])
    europium = _pdb(tmp_path / "eu.pdb", [("EU", "EU", "EU"), ("CL", "CL", "CL")])
    cases = {
        "invalid_parameter_value": dict(pdb_file=ions, ion_lj_model="1264", box_dimensions=_BOX),
        "ion_1264_requires_explicit_solvent": dict(pdb_file=ions, ion_lj_model="12-6-4"),
        "ion_1264_parameters_unavailable": dict(pdb_file=europium, ion_lj_model="12-6-4", box_dimensions=_BOX),
    }
    for code, kwargs in cases.items():
        refused = build_amber_system(output_dir=str(tmp_path), **kwargs)
        assert refused["success"] is False and refused["code"] == code, (code, refused.get("code"), refused.get("errors"))
    refusal = ion_1264.check_ion_1264_request(solvent_type="explicit", water_model="tip3pfb", has_waters=True,
                                               ion_residue_names=["Nd"])
    assert refusal.code == "ion_1264_water_model_unsupported"

    job = tmp_path / "job"
    job.mkdir()
    source = create_node(str(job), "source")["node_id"]
    prep = create_node(str(job), "prep", parent_node_ids=[source])["node_id"]
    topo = create_node(str(job), "topo", parent_node_ids=[prep])["node_id"]
    assert build_amber_system(job_dir=str(job), node_id=topo, ion_lj_model="1264")["code"] == "invalid_parameter_value"
    assert read_node(str(job), topo)["status"] == "pending"


def test_sst2_refuses_the_c4_force(tmp_path):
    from mdclaw.simulation.tempering import run_sst2

    system, _, _ = _ions_in_a_box(["Nd"], [(1, 1, 1)])
    xml, pdb = tmp_path / "system.xml", tmp_path / "topology.pdb"
    xml.write_text(mm.XmlSerializer.serialize(system))
    pdb.write_text("END\n")
    refused = run_sst2(system_xml_file=str(xml), topology_pdb_file=str(pdb), output_dir=str(tmp_path),
                       temperatures_kelvin=[300.0, 320.0], hmr=False, timestep_fs=2.0)
    assert refused["code"] == "sst2_ion_1264_unsupported", refused.get("errors")


def test_ligand_decoupling_refuses_the_c4_force():
    from mdclaw.fep.decouple import decouple_ligand
    from mdclaw.fep.hybrid import HybridBuildError

    system, _, _ = _ions_in_a_box(["Nd", "CL"], None)
    with pytest.raises(HybridBuildError) as refused:
        decouple_ligand(system, [1])
    assert refused.value.code == "fep_unsupported_force"


@pytest.mark.parametrize("resname, template, charge", [
    ("ND", "Nd", 3), ("DY", "Dy", 3), ("TH", "Th", 4), ("ZR", "Zr", 4), ("FE3", "FE", 3)])
def test_wwpdb_ion_ids_are_counted_and_matched(tmp_path, resname, template, charge):
    """8FNS (lanmodulin, ND): solvation missed +12 e and topo then refused the cell."""
    from mdclaw.amber.content_detection import _scan_pdb_ion_residue_names
    from mdclaw.solvation.pdb_identity import _auto_metal_ion_packmol_charge_pdb_delta

    pdb = tmp_path / "ion.pdb"
    _pdb(pdb, [(resname, resname[:2], resname[:2])])
    assert _scan_pdb_ion_residue_names(pdb) == [template]
    assert _auto_metal_ion_packmol_charge_pdb_delta(pdb)["charge_pdb_delta"] == charge


@pytest.mark.parametrize("name, kind", [("YT3", "Y3+"), ("IOD", "I-")])
def test_ions_with_unlisted_names_are_converted_too(name, kind):
    """OPC pins neither name, and OpenMM matches both by element: they stayed 12-6."""
    system, report, _ = _ions_in_a_box([name, "MG"], None)
    assert report["ion_counts"] == {kind: 1, "Mg2+": 1}
    sigma = next(f for f in system.getForces() if _is_nonbonded(f)).getParticleParameters(0)[1]
    assert sigma.value_in_unit(unit.angstrom) * 2 ** (1 / 6) / 2 == pytest.approx(
        report["ion_parameters"][kind]["rmin_half_angstrom"])


@pytest.mark.parametrize("resname, charge", [("Na+", 1), ("Cl-", -1), ("NA", 1), ("K+", 1), ("MG", 2), ("MG2", 2), ("ND", 3)])
def test_no_ion_is_counted_twice(tmp_path, resname, charge):
    """packmol-memgen's own table already counts Na+ / Cl-."""
    from mdclaw.solvation.preflight import estimate_solute_charge

    pdb = _pdb(tmp_path / "ion.pdb", [(resname, resname[:2].strip("+-"), resname[:2].strip("+-0123456789").upper())])
    report = estimate_solute_charge(pdb)
    assert report["success"], report
    assert report["charge"] == charge


def test_systems_that_cannot_carry_c4_are_refused(monkeypatch):
    read = ion_1264._read_polarizabilities
    topology = app.Topology()
    chain = topology.addChain()
    topology.addAtom("MG", app.Element.getBySymbol("Mg"), topology.addResidue("MG", chain))
    water = topology.addResidue("HOH", chain)
    oxygen, *hydrogens = [topology.addAtom(n, app.Element.getBySymbol(n[0]), water) for n in ("O", "H1", "H2")]
    for hydrogen in hydrogens:
        topology.addBond(oxygen, hydrogen)
    topology.setUnitCellDimensions(mm.Vec3(3, 3, 3))
    forcefield = app.ForceField(*resolve_xml_bundle(protein="ff14SB", water="tip3p"))
    system = forcefield.createSystem(topology, nonbondedMethod=app.PME)
    before = mm.XmlSerializer.serialize(system)
    monkeypatch.setattr(ion_1264, "_read_polarizabilities",
                        lambda path: {k: v for k, v in read(path).items() if k != "OW"})
    with pytest.raises(ion_1264.Ion1264Error) as refused:
        ion_1264.apply_ion_1264(system, topology, forcefield, water_model="tip3p")
    assert refused.value.code == "ion_1264_polarizability_unknown" and "OW (HOH:O)" in str(refused.value)
    assert mm.XmlSerializer.serialize(system) == before

    system.addForce(mm.CustomNonbondedForce("0"))
    with pytest.raises(ion_1264.Ion1264Error) as refused:
        ion_1264.apply_ion_1264(system, topology, forcefield, water_model="tip3p")
    assert refused.value.code == "ion_1264_unsupported_system"


def test_an_incomplete_amberhome_falls_back_to_the_environment(tmp_path, monkeypatch):
    complete = ion_1264._leap_parm_dir(("frcmod.ionslm_1264_opc",))
    stale = tmp_path / "dat" / "leap" / "parm"
    stale.mkdir(parents=True)
    shutil.copy(complete / ion_1264.POLARIZABILITY_FILE, stale)
    monkeypatch.setenv("AMBERHOME", str(tmp_path))
    monkeypatch.setattr(sys, "prefix", str(complete.parents[2]))
    assert ion_1264._leap_parm_dir(("frcmod.ionslm_1264_opc",)) == complete
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    with pytest.raises(ion_1264.Ion1264Error) as refused:
        ion_1264._leap_parm_dir(("frcmod.ionslm_1264_opc",))
    assert refused.value.code == "ion_1264_parameters_unavailable"


def _topo_under_solv(tmp_path, pdb_text):
    from mdclaw._node import complete_node, create_node

    job = tmp_path / "job"
    job.mkdir()
    parent = None
    for node_type in ("source", "prep", "solv"):
        parent = create_node(str(job), node_type, parent_node_ids=[parent] if parent else None)["node_id"]
        artifacts, metadata = {}, {}
        if node_type == "solv":
            folder = job / "nodes" / parent / "artifacts"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "solvated.pdb").write_text(pdb_text)
            (folder / "box_dimensions.json").write_text(json.dumps(_BOX))
            artifacts = {"solvated_pdb": "artifacts/solvated.pdb", "box_dimensions": "artifacts/box_dimensions.json"}
            metadata = {"water_model": "opc", "solvent_type": "explicit", "box_dimensions": _BOX}
        complete_node(str(job), parent, artifacts=artifacts, metadata=metadata)
    return str(job), create_node(str(job), "topo", parent_node_ids=[parent])["node_id"]


@pytest.mark.slow
def test_packmol_salt_in_water_builds_and_the_model_is_recorded(tmp_path):
    """Detect the packmol salt written as ATOM records in the apo arm."""
    from mdclaw._node import read_node

    text = open(_pdb(tmp_path / "salt.pdb", [("Na+", "Na+", "Na"), ("Cl-", "Cl-", "Cl")])).read()

    text = text.replace("END\n", _water(1, -7) + "END\n")
    job, topo = _topo_under_solv(tmp_path, text.replace("HETATM", "ATOM  "))
    built = build_amber_system(job_dir=job, node_id=topo, ion_lj_model="12-6-4")
    assert built["success"], built.get("errors")
    system = mm.XmlSerializer.deserialize(open(built["system_xml"]).read())
    assert [f.getName() for f in system.getForces() if _is_c4(f)] == [ion_1264.FORCE_NAME]
    metadata = read_node(job, topo)["metadata"]
    assert metadata["ion_lj_model"] == "12-6-4"
    assert metadata["forcefield_provenance"]["ion_lj_model"]["ion_counts"] == {"Na+": 1, "Cl-": 1}


@pytest.mark.slow
def test_a_refused_ion_leaves_the_node_pending(tmp_path):
    from mdclaw._node import read_node

    text = open(_pdb(tmp_path / "eu.pdb", [("EU", "EU", "EU"), ("CL", "CL", "CL"), ("CL", "CL", "CL")])).read()

    job, topo = _topo_under_solv(tmp_path, text.replace("END\n", _water(1, -7) + "END\n"))
    refused = build_amber_system(job_dir=job, node_id=topo, ion_lj_model="12-6-4")
    assert refused["code"] == "ion_1264_parameters_unavailable" and "pending node" in refused["next_action"]
    assert read_node(job, topo)["status"] == "pending"
    assert build_amber_system(job_dir=job, node_id=topo)["success"]


def test_the_export_names_the_ion_parameter_files():
    from mdclaw.evidence.mddb import _recorded_conditions

    def conditions(ion_model):
        topo = {"artifacts": {}, "recorded_metadata": {"forcefield_provenance": {"openmm_xml": ["amber/opc_standard.xml"],
                                                                "ion_lj_model": ion_model}}}
        return _recorded_conditions({"recorded_metadata": {}, "runtime": {}}, topo)["ff"]

    assert conditions({"model": "12-6"}) == ["amber/opc_standard.xml"]
    assert conditions({"model": "12-6-4", "parameter_files": ["frcmod.ionslm_1264_opc"]}) == [
        "amber/opc_standard.xml", "frcmod.ionslm_1264_opc"]


@pytest.mark.slow
def test_gaff_ligand_types_have_polarizabilities(tmp_path):
    from tests.test_ligand_charge_method import _indole

    pdb, ligands = _indole(tmp_path)
    body = [line for line in pdb.read_text().splitlines() if line.startswith(("ATOM", "HETATM"))]
    ions = [f"HETATM{90 + n:5d} {name:<4s} {name:>3s} B{n:4d}    {12.0 + 5 * n:8.3f}{12.0:8.3f}{12.0:8.3f}  1.00  0.00"
            f"          {name:>2s}" for n, name in enumerate(("MG", "CL", "CL"), start=1)]
    both = tmp_path / "both.pdb"
    both.write_text("\n".join([*body, *ions, _water(1, -7).rstrip(), "END"]) + "\n")
    built = build_amber_system(pdb_file=str(both), ligand_chemistry=ligands, box_dimensions=_BOX,
                               ion_lj_model="12-6-4", output_dir=str(tmp_path / "out"))
    assert built["success"], built.get("errors")
    assert built["forcefield_provenance"]["ion_lj_model"]["ion_counts"] == {"Mg2+": 1, "Cl-": 2}
    assert built["parameters"]["ion_lj_model"] == "12-6-4"


_REFERENCE = {
    "opc": ("ff19SB", "OPCBOX", ["frcmod.ionslm_1264_opc"], "Nd"),
    "opc3": ("ff19SB", "OPC3BOX", ["frcmod.ionslm_1264_opc3"], "MG"),
    "tip3p": ("ff14SB", "TIP3PBOX", ["frcmod.ions1lm_1264_tip3p", "frcmod.ions234lm_1264_tip3p"], "TB"),
    "spce": ("ff14SB", "SPCBOX", ["frcmod.ions1lm_1264_spce", "frcmod.ions234lm_1264_spce"], "Nd"),
    "tip4pew": ("ff14SB", "TIP4PEWBOX", ["frcmod.ions1lm_1264_tip4pew", "frcmod.ions234lm_1264_tip4pew"], "ZN"),
}


@pytest.mark.slow
@pytest.mark.parametrize("water", sorted(_REFERENCE))
def test_forces_match_tleap_and_parmed(tmp_path, water):
    """Charged peptide, metal and salt in water: LJ/charge and C4 forces equal Amber's."""
    import parmed
    from parmed.tools import add12_6_4

    tleap = shutil.which("tleap", path=os.pathsep.join([os.path.join(sys.prefix, "bin"), os.environ.get("PATH", "")]))
    if tleap is None:
        pytest.skip("tleap not available")
    protein, box, frcmods, ion = _REFERENCE[water]
    parm_dir = ion_1264._leap_parm_dir()
    (tmp_path / "ion.pdb").write_text(
        f"HETATM    1 {ion:<4s} {ion:>3s} A   1       4.000   9.000   4.000  1.00  0.00\nEND\n")
    (tmp_path / "leap.in").write_text("\n".join([
        f"source leaprc.protein.{protein}", f"source leaprc.water.{water}",
        *(f"loadamberparams {name}" for name in frcmods),
        "m = sequence { ACE GLU ASP SER NME }", "q = loadpdb ion.pdb", "m = combine { m q }",
        f"solvatebox m {box} 8.0 iso", "addionsrand m Cl- 0", "addionsrand m Na+ 2 Cl- 2",
        "saveamberparm m sys.prmtop sys.inpcrd", "quit"]))
    subprocess.run([tleap, "-f", "leap.in"], cwd=tmp_path, check=True, capture_output=True,
                   env={**os.environ, "AMBERHOME": str(parm_dir.parents[2])})
    parm = parmed.amber.AmberParm(str(tmp_path / "sys.prmtop"), str(tmp_path / "sys.inpcrd"))
    mask = "@" + ",".join(str(r.atoms[0].idx + 1) for r in parm.residues if len(r.atoms) == 1)
    add12_6_4(parm, mask, "watermodel", water.upper(), "polfile",
              str(parm_dir / ion_1264.POLARIZABILITY_FILE)).execute()
    parm.save(str(tmp_path / "ref.prmtop"))

    prmtop = app.AmberPrmtopFile(str(tmp_path / "ref.prmtop"))
    inpcrd = app.AmberInpcrdFile(str(tmp_path / "sys.inpcrd"))
    topology = prmtop.topology
    topology.setPeriodicBoxVectors(inpcrd.boxVectors)
    options = dict(nonbondedMethod=app.PME, nonbondedCutoff=1.0 * unit.nanometer, constraints=app.HBonds, rigidWater=True)
    reference = prmtop.createSystem(**options)

    # The prmtop topology spelled the way the XML templates expect it.
    topology._bonds = [b for b in topology._bonds if None not in (b[0].element, b[1].element)
                       and not (b[0].residue.name == "WAT" and b[0].element == b[1].element)]
    for residue in topology.residues():
        residue.name = {"Na+": "NA", "Cl-": "CL", "WAT": "HOH"}.get(residue.name, residue.name)
        atoms = list(residue.atoms())
        if len(atoms) == 1:
            atoms[0].element = app.Element.getBySymbol(_ELEMENTS.get(residue.name, residue.name))
    forcefield = app.ForceField(*resolve_xml_bundle(protein=protein, water=water))
    templates = _standard_ion_residue_templates(topology, water)
    system = forcefield.createSystem(topology, residueTemplates=templates, **options)
    ion_1264.apply_ion_1264(system, topology, forcefield, water_model=water, residue_templates=templates)

    for select, tolerance in ((_is_c4, 5e-3), (_is_nonbonded, 1.0)):
        _, expected = _energy_forces(reference, inpcrd.positions, select)
        _, found = _energy_forces(system, inpcrd.positions, select)
        assert np.abs(expected).max() > 10.0
        assert np.abs(found - expected).max() < tolerance


@pytest.mark.slow
@pytest.mark.parametrize("fixed", ["12-6-4", ["12-6-4"]])
def test_fixed_ion_model_survives_next_and_refusal(tmp_path, capsys, fixed):
    import shlex

    from mdclaw._envelope import next_step
    from mdclaw._node import create_node, read_node
    from tests.test_envelope import _tools
    from tests.test_md_run_guard import _cli

    text = open(_pdb(tmp_path / "eu.pdb", [("EU", "EU", "EU"), ("CL", "CL", "CL"), ("CL", "CL", "CL")])).read()
    job, topo = _topo_under_solv(tmp_path, text.replace("END\n", _water(1, -7) + "END\n"))
    parents = read_node(job, topo)["parent_node_ids"]
    fixed_topo = create_node(job, "topo", parent_node_ids=parents, conditions={"ion_lj_model": fixed})["node_id"]
    command = next_step(job, fixed_topo, _tools())["run_command"]
    refused = build_amber_system(job_dir=job, node_id=fixed_topo, ion_lj_model="12-6-4")
    assert refused["code"] == "ion_1264_parameters_unavailable"
    assert "--ion-lj-model 12-6-4" in command, (command, refused.get("next_action"))
    assert "same node" not in refused["next_action"]
    step = next_step(job, fixed_topo, _tools())
    assert step["action"] == "branch" and read_node(job, fixed_topo)["status"] == "pending"
    code, sibling = _cli(shlex.split(step["create_command"])[1:], capsys)
    assert code == 0, sibling
    assert read_node(job, sibling["node_id"])["parent_node_ids"] == parents
    code, built = _cli(shlex.split(sibling["next"]["run_command"])[1:], capsys)
    assert code == 0 and built["parameters"]["ion_lj_model"] == "12-6", built


@pytest.mark.slow
@pytest.mark.parametrize("via_solv", [False, True])
def test_periodic_dry_salt_is_not_explicit_water(tmp_path, via_solv):
    from mdclaw._node import read_node

    pdb = _pdb(tmp_path / "salt.pdb", [("Na+", "Na+", "Na"), ("Cl-", "Cl-", "Cl")])
    if via_solv:
        job, topo = _topo_under_solv(tmp_path, open(pdb).read())
        kwargs = dict(job_dir=job, node_id=topo)
    else:
        kwargs = dict(pdb_file=pdb, box_dimensions=_BOX, output_dir=str(tmp_path / "out"))
    result = build_amber_system(**kwargs, ion_lj_model="12-6-4")
    assert not result["success"] and result["code"] == "ion_1264_requires_explicit_solvent"
    if via_solv:
        assert read_node(job, topo)["status"] == "pending"


@pytest.mark.parametrize("bad", ["1264", ["12-6", "12-6-4"], True, None])
def test_invalid_fixed_ion_model_cannot_create_a_topology(tmp_path, bad):
    from mdclaw._node import create_node, read_node

    job, topo = _topo_under_solv(tmp_path, "END\n")
    result = create_node(job, "topo", parent_node_ids=read_node(job, topo)["parent_node_ids"],
                         conditions={"ion_lj_model": bad})
    assert result["code"] == "invalid_parameter_value"
    assert "ion_lj_model" in result["next_action"] and "12-6-4" in result["next_action"]
