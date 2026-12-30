"""Coordinate overrides, water-quality metadata and the recorded solvent route."""

from pathlib import Path

import gemmi
import pytest

from mdclaw._node import complete_node, create_node, read_node
from mdclaw.structure.crystal_waters import resolve_keep_waters
from mdclaw.structure.prepare_complex import prepare_complex
from mdclaw.study.workflow import bootstrap_md_workflow
from tests.test_crystal_water_contracts import _atom
from tests.test_crystal_water_inputs import _fep_study
from tests.test_md_run_guard import _cli
from tests.test_water_source_identity import _job


def _prep(tmp_path, bundle=True):
    source = tmp_path / "source.pdb"
    source.write_text(_atom(1, 101, 0, res="CU")[:78] + "2+\n" + _atom(2, 201, 15) + "END\n")
    if bundle:
        return _job(tmp_path, source)
    boot = bootstrap_md_workflow(str(tmp_path / "study"), "Use a coordinate override")
    job = boot["job_dir"]
    complete_node(job, boot["source_node_id"], artifacts={"structure_file": str(source)})
    return job, create_node(job, "prep")["node_id"]


def _override(tmp_path, field):
    pdb = tmp_path / "override.pdb"
    pdb.write_text(_atom(1, 101, 0, res="CU")[:78] + "2+\n" + _atom(2, 201, 2.4) + "END\n")
    if len(field) == 2:
        pdb.write_text(pdb.read_text().replace("2+\n", field + "\n"))
        return pdb
    cif = pdb.with_suffix(".cif")
    structure = gemmi.read_pdb(str(pdb))
    structure.setup_entities()
    doc = structure.make_mmcif_document()
    doc.sole_block().find_values("_atom_site.pdbx_formal_charge")[0] = field
    doc.write_file(str(cif))
    return cif


@pytest.mark.parametrize("bundle", [True, False])
@pytest.mark.parametrize("field", ["0+", "??", "0", "258", "-254", "1"])
def test_override_rejects_same_bad_charge_as_direct_prep(tmp_path, bundle, field):
    job, node = _prep(tmp_path, bundle)
    path = _override(tmp_path, field)
    direct = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "direct"))
    assert direct.get("code") == "unsupported_ion_for_water_model"
    result = prepare_complex(structure_file=str(path), job_dir=job, node_id=node)
    assert result.get("code") == direct["code"], result.get("errors")
    assert read_node(job, node)["status"] == "pending"
    assert result["next_action"] and not result.get("merged_pdb")


@pytest.mark.parametrize("bundle", [True, False])
def test_receipt_records_the_applied_coordinate_override(tmp_path, bundle, capsys):
    job, node = _prep(tmp_path, bundle)
    path = _override(tmp_path, "2+")
    status, result = _cli(["--job-dir", job, "--node-id", node, "prepare_complex",
                           "--structure-file", str(path)], capsys)
    assert status == 0, result.get("errors")
    assert result["crystal_waters"]["kept_count"] == 1
    receipt = result["applied"]
    assert "structure_file" not in {o["name"] for o in receipt["ignored_options"]}
    option, = [o for o in receipt["options"] if o["name"] == "structure_file"]
    assert option["status"] == "applied" and Path(option["effective"]).samefile(path)
    assert option["source"] == "coordinate_override"


@pytest.mark.parametrize("fault", ["transient", "missing", "unreadable", "malformed"])
def test_reading_progress_cannot_turn_fep_into_a_wet_prep(tmp_path, monkeypatch, fault):
    _, job = _fep_study(tmp_path)
    node = create_node(str(job), "prep")["node_id"]
    read = Path.read_text
    attempts = 0

    def unstable(path, *args, **kwargs):
        nonlocal attempts
        if path == job / "progress.json":
            attempts += 1
            if fault == "unreadable":
                raise PermissionError(path)
            if fault == "malformed":
                return "{"
            if attempts == 1 or fault == "missing":
                raise FileNotFoundError(path)
        return read(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", unstable)
        result = resolve_keep_waters(None, solvent_type="explicit", job_dir=str(job), node_id=node)
    if fault == "transient":
        assert result.get("mode") == "none" and attempts >= 2
    else:
        assert result.get("refusal", {}).get("code") == "study_plan_invalid"
        assert "progress.json" in result["refusal"]["next_action"]
    assert read_node(str(job), node)["status"] == "pending"


def _water_cif(tmp_path, occupancy, b_iso):
    structure = gemmi.read_pdb_string(
        _atom(1, 101, 0, res="MG") + _atom(2, 201, 2.4, alt="A") + _atom(3, 201, -2.4, alt="B") + "END\n")
    structure.setup_entities()
    doc = structure.make_mmcif_document()
    for name, fields in [("occupancy", occupancy), ("B_iso_or_equiv", b_iso)]:
        column = doc.sole_block().find_values(f"_atom_site.{name}")
        column[1], column[2] = fields
    path = tmp_path / "quality.cif"
    doc.write_file(str(path))
    return path


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("occupancies,bs,expected", [
    (("0.5000004", "0.4999996"), ("45", "10"), "A"),
    (("0.5", "0.5"), ("10.00004", "9.99996"), "B"),
    (("?", "0.6"), ("5", "40"), "B"),
    (("0.5", "0.5"), (".", "25"), "B"),
    (("?", "?"), ("?", "?"), "A"),
    (("0.0000001", "0"), ("10", "20"), "A"),
])
def test_water_quality_uses_the_deposited_values(tmp_path, override, occupancies, bs, expected):
    path = _water_cif(tmp_path, occupancies, bs)
    if override:
        job, node = _prep(tmp_path)
        result = prepare_complex(job_dir=job, node_id=node, structure_file=str(path))
    else:
        result = prepare_complex(structure_file=str(path), output_dir=str(tmp_path / "direct"))
    assert result["success"], result.get("errors")
    site, = result["crystal_waters"]["kept"]
    assert site["altloc"] == expected
    index = "AB".index(expected)
    for name, value in (("occupancy", occupancies[index]), ("b_iso", bs[index])):
        assert site[name] == (None if value in ("?", ".") else float(value))


@pytest.mark.parametrize("absent", [False, True])
def test_prep_refusal_does_not_reinitialize_a_job_index(tmp_path, monkeypatch, absent):
    _, job = _fep_study(tmp_path)
    node = create_node(str(job), "prep")["node_id"]
    index = job / "progress.json"
    original = index.read_bytes()
    if absent:
        index.rename(job / "saved-index")
    read = Path.read_text

    def persistent_miss(path, *args, **kwargs):
        if path == index:
            raise FileNotFoundError(index)
        return read(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        if not absent:
            mp.setattr(Path, "read_text", persistent_miss)
        result = prepare_complex(job_dir=str(job), node_id=node, process_proteins=False)
    assert read_node(str(job), node)["status"] == "pending"
    if absent:
        assert not index.exists()
    else:
        assert index.read_bytes() == original
    assert result.get("code") == "study_plan_invalid"
