"""The ZAFF zinc model: matching, refusals, isolation and energies.

``tests/data/zaff_sites/site_N.pdb`` is one site cut from the structure ZAFF
built it from, each ligand capped.  Matching and refusals need no ZAFF files.
Tests that read the files are skipped unless ``MDCLAW_ZAFF_DIR`` is set; the
energy tests also need tleap.
"""

import os
import shutil
from pathlib import Path

import pytest

from mdclaw.amber import zaff

DATA = Path(__file__).parent / "data"
needs_files = pytest.mark.skipif(not os.environ.get(zaff.ZAFF_ENV),
                                 reason=f"{zaff.ZAFF_ENV} is not set")


def fixture(number):
    return DATA / "zaff_sites" / f"site_{number}.pdb"


def edited(tmp_path, number, change):
    """The site with each atom line passed through ``change`` (None drops it)."""
    lines = [change(line) if line.startswith(("ATOM", "HETATM")) else line
             for line in fixture(number).read_text().splitlines()]
    path = tmp_path / "edited.pdb"
    path.write_text("\n".join(line for line in lines if line is not None) + "\n")
    return path


def moved(line, dx=0.0, dy=0.0, dz=0.0):
    xyz = [float(line[k:k + 8]) + d for k, d in zip((30, 38, 46), (dx, dy, dz))]
    return line[:30] + "".join(f"{value:8.3f}" for value in xyz) + line[54:]


def refusal(path, code, **kwargs):
    with pytest.raises(zaff.ZaffError) as caught:
        zaff.match_sites(path, **kwargs)
    assert caught.value.code == code, str(caught.value)
    assert caught.value.next_action
    return caught.value


# --- matching -----------------------------------------------------------------


@pytest.mark.parametrize("number", sorted(zaff.SITES))
def test_every_site_is_recognised_in_its_own_structure(number):
    (site,) = zaff.match_sites(fixture(number))["sites"]
    assert site["site_id"] == number
    assert [item["template"] for item in site["ligands"]] == [
        name for _, name in zaff.SITES[number]["ligands"]]
    if number in zaff.REFERENCE_GEOMETRY:
        assert site["reference_rmsd_angstrom"] < 0.1


def test_the_two_hid_of_carbonic_anhydrase_follow_the_published_table():
    (site,) = zaff.match_sites(fixture(6))["sites"]
    names = {item["template"]: item["residue"] for item in site["ligands"]}
    # The fixture's chain A holds His94, (95), His96 as residues 2, 3 and 4.
    assert (names["HD4"], names["HD5"]) == ("A:HID2", "A:HID4")


def test_a_mirror_image_takes_the_other_order(tmp_path):
    path = edited(tmp_path, 6, lambda line: line[:30] + f"{-float(line[30:38]):8.3f}" + line[38:])
    names = {item["template"]: item["residue"]
             for item in zaff.match_sites(path)["sites"][0]["ligands"]}
    assert (names["HD4"], names["HD5"]) == ("A:HID4", "A:HID2")


def test_an_unclear_arrangement_asks_and_takes_the_answer(monkeypatch):
    monkeypatch.setattr(zaff, "REFERENCE_MARGIN_ANGSTROM", 99.0)
    error = refusal(fixture(6), "zaff_site_ambiguous")
    assert "Z:1=6/2,4" in error.next_action
    (site,) = zaff.match_sites(fixture(6), requests=["Z:1=6/4,2"])["sites"]
    assert [item["residue"] for item in site["ligands"][:2]] == ["A:HID4", "A:HID2"]
    refusal(fixture(6), "zaff_site_ambiguous", requests=["Z:1=6/4,9"])


# --- refusals: exact match or nothing --------------------------------------------


def test_three_histidines_without_their_water_are_sent_back_to_preparation(tmp_path):
    path = edited(tmp_path, 6, lambda line: None if line[17:20] == "HOH" else line)
    assert "--keep-metal-waters" in refusal(path, "zaff_water_required").next_action


def test_bulk_water_packed_near_the_zinc_is_not_its_ligand():
    """In a job the prep record says which water was kept."""
    kept = [{"metal_resnum": "1", "distance_angstrom": 1.89}]
    (site,) = zaff.match_sites(fixture(6), waters=None)["sites"]
    kept[0]["distance_angstrom"] = site["ligands"][3]["distance_angstrom"]
    assert zaff.match_sites(fixture(6), waters=kept)["sites"]
    refusal(fixture(6), "zaff_water_required", waters=[])


@pytest.mark.parametrize("number, change, words", [
    (1, lambda line: None if line[21] == "D" else line, "B:CYM2"),                  # three ligands
    (1, lambda line: line.replace(" HB2 CYM A", " HG  CYM A"), "with its proton"),
    (6, lambda line: line.replace(" HD1 HID A   2", " HE2 HID A   2"), "HIE via NE2"),
    (1, lambda line: line.replace(" HB2 CYM A", " OXT CYM A"), "chain-terminal"),
])
def test_a_site_that_is_not_published_is_refused(tmp_path, number, change, words):
    error = refusal(edited(tmp_path, number, change), "zaff_site_unsupported")
    assert words in str(error) and "=ion" in error.next_action


def test_a_bidentate_aspartate_is_refused(tmp_path):
    lines = fixture(9).read_text().splitlines()
    zinc = next(line for line in lines if line[17:20] == " ZN")

    def near(line):
        if line[12:20] == " OD1 ASP":
            return moved(line[:30] + zinc[30:54] + line[54:], dx=2.2)
        return line

    assert "both oxygens" in str(refusal(edited(tmp_path, 9, near), "zaff_site_unsupported"))


def test_a_zinc_can_be_left_as_an_ion_but_not_all_of_them(tmp_path):
    second = fixture(4).read_text().replace("END", "")
    shifted = "\n".join(
        moved(line, dx=60)[:21] + {"A": "E", "B": "F", "C": "G", "D": "H", "Z": "Y"}[line[21]]
        + moved(line, dx=60)[22:] if line.startswith("ATOM") else line
        for line in fixture(1).read_text().splitlines())
    path = tmp_path / "two.pdb"
    path.write_text(second + shifted)
    assert [item["site_id"] for item in zaff.match_sites(path)["sites"]] == [4, 1]
    plan = zaff.match_sites(path, requests=["Y:1=ion"])
    assert [item["site_id"] for item in plan["sites"]] == [4]
    assert plan["ions"] == [{"zinc": "Y:1", "reason": "requested"}]
    refusal(path, "zaff_site_unsupported", requests=["Y:1=ion", "Z:1=ion"])


@pytest.mark.parametrize("request_text", ["Z:1=9", "Q:7=6", "Z:1", "Z:1=12", "Z:1=6/94"])
def test_a_request_that_does_not_fit_is_refused(request_text):
    refusal(fixture(6), "zaff_site_unsupported", requests=[request_text])


def test_the_files_must_be_present_and_unmodified(tmp_path, monkeypatch):
    monkeypatch.delenv(zaff.ZAFF_ENV, raising=False)
    for folder, code in ((None, "zaff_files_missing"), (tmp_path, "zaff_files_missing")):
        with pytest.raises(zaff.ZaffError) as caught:
            zaff.locate_files(folder)
        assert caught.value.code == code and zaff.ZAFF_URL in caught.value.next_action
    for name in zaff.ZAFF_SHA256:
        (tmp_path / name).write_text("edited")
    with pytest.raises(zaff.ZaffError) as caught:
        zaff.locate_files(tmp_path)
    assert caught.value.code == "zaff_files_mismatch"


@pytest.mark.parametrize("forcefield, water, solvent", [
    ("ff19SB", "tip3p", "explicit"), ("ff14SB", "opc", "explicit"), ("ff14SB", None, "vacuum")])
def test_only_ff14sb_with_tip3p_is_accepted(forcefield, water, solvent):
    with pytest.raises(zaff.ZaffError) as caught:
        zaff.plan_zaff(fixture(6), zaff_dir=None, requests=None, waters=None,
                       forcefield=forcefield, water_model=water, solvent_type=solvent)
    assert caught.value.code == "zaff_forcefield_unsupported"


def test_a_coordinated_metal_as_a_plain_ion_is_named():
    (warning,) = zaff.plain_ion_warnings(fixture(1), None)
    assert "plain ion" in warning and "site 1" in warning and "--metal-model zaff" in warning


@pytest.mark.parametrize("number, warned", [(8, True), (9, False)])
def test_a_site_with_a_known_defect_says_so(number, warned):
    plan = {"plan": zaff.match_sites(fixture(number))}
    assert bool(zaff.site_warnings(plan)) is warned


# --- the time step -----------------------------------------------------------------


@pytest.mark.parametrize("model, timestep, hmr, refused", [
    ("zaff", 4.0, None, True), ("zaff", None, True, True), ("zaff", 2.0, None, False),
    ("zaff", None, False, False), ("ion", 4.0, True, False), (None, 4.0, True, False)])
def test_a_zaff_topology_runs_at_two_femtoseconds(model, timestep, hmr, refused):
    assert bool(zaff.timestep_problem({"metal_model": model}, timestep, hmr)) is refused


def test_the_run_guard_refuses_before_the_node_begins(tmp_path):
    import json

    from mdclaw._node import create_node, read_node
    from mdclaw.simulation.production import run_production

    job = tmp_path / "job"
    ids = [create_node(str(job), "source")["node_id"]]
    for kind in ("prep", "solv", "topo", "min", "eq", "prod"):
        path = job / "nodes" / ids[-1] / "node.json"
        node = json.loads(path.read_text())
        node["status"] = "completed"
        if ids[-1].startswith("topo"):
            node["metadata"] = {**node.get("metadata", {}), "metal_model": "zaff"}
        path.write_text(json.dumps(node))
        index = job / "progress.json"
        progress = json.loads(index.read_text())
        progress["nodes"][ids[-1]]["status"] = "completed"
        index.write_text(json.dumps(progress))
        made = create_node(str(job), kind, parent_node_ids=[ids[-1]])
        assert made["success"], made
        ids.append(made["node_id"])
    from mdclaw.simulation.run_guard import md_preflight

    refused = md_preflight(run_production, {"timestep_fs": 4.0, "platform": "CPU"},
                           str(job), ids[-1])
    assert refused["code"] == "zaff_timestep_unsupported"
    assert "--timestep-fs" not in refused["next_action"]
    assert read_node(str(job), ids[-1])["status"] == "pending"


# --- the topology tool ---------------------------------------------------------------


@pytest.mark.parametrize("kwargs, code", [
    ({"metal_model": "bonded"}, "invalid_parameter_value"),
    ({"metal_model": "zaff", "hmr": True}, "zaff_timestep_unsupported"),
    ({"zaff_site": ["B:1=6"]}, "zaff_model_not_selected")])
def test_the_topology_tool_refuses_a_bad_request_before_it_begins(kwargs, code, tmp_path):
    from mdclaw.amber.build_system import build_amber_system

    result = build_amber_system(pdb_file=str(fixture(6)), output_dir=str(tmp_path), **kwargs)
    assert not result["success"] and result["code"] == code
    assert not list(tmp_path.iterdir())


# --- with the ZAFF files ----------------------------------------------------------------


@needs_files
def test_no_zaff_type_reaches_the_rest_of_the_protein():
    """The published file redefines Amber's O2, N2 and N3; the templates must not."""
    pytest.importorskip("openmmforcefields")
    from openmm.app import ForceField

    field = ForceField("amber/protein.ff14SB.xml", "amber/tip3p_standard.xml")
    before = {name: tuple(atom.type for atom in template.atoms)
              for name, template in field._templates.items()}
    zaff.load_templates(field, zaff.forcefield_xml(zaff.locate_files(), sorted(zaff.SITES)))
    added = set(field._templates) - set(before)
    assert added and all(name.startswith("ZAFF-") for name in added)
    assert before == {name: tuple(atom.type for atom in field._templates[name].atoms)
                      for name in before}
    candidates = {template.name for group in field._templateSignatures.values()
                  for template in group}
    assert not candidates & added, "only an explicit assignment may use a ZAFF template"


@needs_files
def test_every_site_sums_to_its_published_charge():
    residues = zaff.read_prep(zaff.locate_files()["ZAFF.prep"])
    for number, site in zaff.SITES.items():
        names = [site["zinc"], *(name for _, name in site["ligands"])]
        total = sum(atom[2] for name in names for atom in residues[name]["atoms"])
        assert total == pytest.approx(site["charge"], abs=0.01), number


@needs_files
@pytest.mark.skipif(not shutil.which("tleap"), reason="tleap is not installed")
@pytest.mark.parametrize("number", sorted(zaff.SITES))
def test_energies_match_tleap(number, tmp_path):
    pytest.importorskip("openmmforcefields")
    from tests.zaff_energies import compare

    passed, lines = compare(os.environ[zaff.ZAFF_ENV], fixture(number), tmp_path)
    assert passed, "\n".join(lines)
