"""A deposited ion has one physical position throughout prep and solvation."""

from pathlib import Path

import gemmi
import pytest

from mdclaw.solvation import membrane, water
from mdclaw.structure.crystal_waters import _read_deposit
from mdclaw.structure.prepare_complex import prepare_complex
from tests.test_crystal_water_contracts import _atom
from tests.test_metal_site import METAL_SITE, zinc
from tests.test_water_source_identity import _job, _source
from tests.test_water_xml_identity import _openmm


@pytest.mark.parametrize("occ,bs", [
    (("0.499999999", "0.500000001"), ("15", "24")),
    (("0.5", "0.5"), ("20.0000001", "20")),
    (("?", "0.7"), ("15", "24")),
    (("0.5", "0.5"), (".", "24")),
])
def test_deposited_ion_precision_controls_both_coordination_and_water(tmp_path, occ, bs):
    # Only the lower-quality position A suppresses the disulfide. Only B
    # coordinates the water. Gemmi's single-precision fields cannot rank them.
    protein = METAL_SITE.read_text().split("HETATM")[0].replace("-73.746", "-72.646")
    near = zinc(7373, -72.359, 34.497, 40.498, "C", 402)
    far = zinc(7374, -68.359, 34.497, 40.498, "C", 402)
    pair = near[:16] + "A" + near[17:] + far[:16] + "B" + far[17:]
    oxygen = "HETATM 7375  O   HOH C 403     -66.059  34.497  40.498  1.00 23.87           O  \n"
    path = _source(tmp_path, protein + pair + oxygen, ".cif")
    doc = gemmi.cif.read(str(path))
    block = doc.sole_block()
    for i, alt in enumerate(block.find_values("_atom_site.label_alt_id")):
        if alt in {"A", "B"}:
            # Row identity must survive even if the file reuses atom IDs.
            block.find_values("_atom_site.id")[i] = "42"
            block.find_values("_atom_site.occupancy")[i] = occ["AB".index(alt)]
            block.find_values("_atom_site.B_iso_or_equiv")[i] = bs["AB".index(alt)]
    doc.write_file(str(path))
    job, node = _job(tmp_path, path)
    result = prepare_complex(job_dir=job, node_id=node, include_types=["protein", "ion"], cap_termini=False)
    assert result["success"], result.get("errors")
    lines = Path(result["merged_pdb"]).read_text().splitlines()
    assert [float(line[30:38]) for line in lines if line.startswith(("ATOM  ", "HETATM")) and line[76:78].upper() == "ZN"] == [-68.359]
    assert [line[17:20] for line in lines if line[12:16].strip() == "SG"] == ["CYS", "CYX", "CYX"]
    assert len(result["disulfide_bonds"]) == result["crystal_waters"]["kept_count"] == 1
    deposited = _read_deposit(path)[1]
    assert (-68.359, 34.497, 40.498) in deposited
    assert (-72.359, 34.497, 40.498) not in deposited


def _positions(tmp_path, name="CU", charge=2, labels="AB"):
    pair = "".join(
        _atom(i, 101, x, res=name, alt=alt, occ=occ)[:78] + f"{charge}+\n"
        for i, (x, occ, alt) in enumerate(zip((0, 6), (0.3, 0.7), labels, strict=True), 1)
    )
    return _source(tmp_path, pair + "TER\n", ".pdb")


@pytest.mark.parametrize("route", [water, membrane])
def test_no_salt_preflight_estimates_one_selected_ion(tmp_path, monkeypatch, route):
    source = _positions(tmp_path)
    original = source.read_bytes()
    seen = []

    def estimate(path, *_):
        seen.extend(line[16:17] + line[30:38] for line in path.read_text().splitlines() if line.startswith("HETATM"))
        return {"success": True, "charge": 2}

    monkeypatch.setattr(route, "estimate_solute_charge", estimate)
    monkeypatch.setattr(route.packmol_memgen_wrapper, "is_available", lambda: False)
    kwargs = dict(pdb_file=str(source), output_dir=str(tmp_path), water_model="tip3p", salt=False)
    if route is membrane:
        membrane.embed_in_membrane(**kwargs, preoriented=True, membrane_backend="packmol-memgen")
    else:
        water.solvate_structure(**kwargs, dist=13)
    assert source.read_bytes() == original
    assert seen == ["    6.000"]


@pytest.mark.parametrize("name,charge", [("CU", 2), ("FE", 3)])
@pytest.mark.parametrize("backend", ["fallback", pytest.param("packmol", marks=pytest.mark.slow)])
def test_solvation_packs_one_ion_with_its_counterions(tmp_path, monkeypatch, backend, name, charge):
    if backend == "fallback":
        monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    elif not water.packmol_memgen_wrapper.is_available():
        pytest.skip("requires packmol-memgen")
    source = _positions(tmp_path, name, charge)
    original = source.read_bytes()
    result = water.solvate_structure(pdb_file=str(source), output_dir=str(tmp_path), water_model="tip3p",
                                      salt=True, saltcon=0, salt_override=True, dist=13)
    assert source.read_bytes() == original
    assert result["success"], result.get("errors")
    out = Path(result["output_file"])
    ions = [line for line in out.read_text().splitlines() if line.startswith(("ATOM  ", "HETATM")) and line[17:20].strip() == name]
    assert len(ions) == 1
    assert ions[0][16:17] == " " and ions[0][21:26] == "M 101"
    if backend == "fallback":
        assert float(ions[0][30:38]) == 6
    else:
        assert result["solute_net_charge_e"] == charge
    assert result["ion_counts"]["anion_count"] == charge
    topology = _openmm(out, "amber14/tip3p.xml")
    assert topology["success"], topology.get("errors")
    assert topology["system_net_charge_e"] == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize("case", ["AA", " B", "conflict"])
def test_selection_never_hides_duplicate_or_conflicting_ions(tmp_path, case):
    source = _positions(tmp_path, labels="AB" if case == "conflict" else case)
    if case == "conflict":
        source.write_text(source.read_text().replace("2+\n", "1+\n", 1))
    result = water.solvate_structure(pdb_file=str(source), output_dir=str(tmp_path), water_model="tip3p")
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("output_file")


@pytest.mark.parametrize("field", ["occ", "b_iso"])
def test_missing_pdb_quality_does_not_override_measured_position(tmp_path, field):
    first = _atom(1, 101, 0, res="MG", alt="A", occ=0.5, b=5)
    start = 54 if field == "occ" else 60
    first = first[:start] + "      " + first[start + 6:]
    second = _atom(2, 101, 6, res="MG", alt="B", occ=0.5, b=24)
    source = _source(tmp_path, first + second + _atom(3, 102, 8.4), ".pdb")
    result = prepare_complex(structure_file=str(source), output_dir=str(tmp_path / "prep"))
    assert result["success"], result.get("errors")
    assert _read_deposit(source)[1] == [(6, 0, 0)]
    assert result["crystal_waters"]["kept_count"] == 1


@pytest.mark.parametrize("fmt", [".pdb", ".cif"])
@pytest.mark.parametrize("element,charge", [("CU", "1+"), ("ZN", "2+")])
def test_a_retained_ion_has_one_identity_across_positions(tmp_path, fmt, element, charge):
    first = _atom(1, 101, 0, res="CU", alt="A", occ=0.3)[:76] + element + charge + "\n"
    second = _atom(2, 101, 6, res="CU", alt="B", occ=0.7)[:78] + "2+\n"
    source = _source(tmp_path, first + second + _atom(3, 102, 8.4), fmt)
    result = prepare_complex(structure_file=str(source), output_dir=str(tmp_path / "prep"))
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("merged_pdb")


@pytest.mark.parametrize("element_a,element_b,charge_a,charge_b", [
    ("", "CU", "2+", "2+"),
    ("CU", "", "2+", "2+"),
    ("CU", "CU", "2+", ""),
    ("CU", "CU", "", "2+"),
])
def test_missing_fields_on_alternates_do_not_duplicate_a_valid_ion(
        tmp_path, monkeypatch, element_a, element_b, charge_a, charge_b):
    first = _atom(1, 101, 0, res="CU", alt="A", occ=0.3)[:76] + f"{element_a:>2}{charge_a:>2}\n"
    second = _atom(2, 101, 6, res="CU", alt="B", occ=0.7)[:76] + f"{element_b:>2}{charge_b:>2}\n"
    source = _source(tmp_path, first + second, ".pdb")
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(pdb_file=str(source), output_dir=str(tmp_path), water_model="tip3p",
                                      salt=True, saltcon=0, dist=13)
    assert result["success"], result["errors"]
    ions = [line for line in Path(result["output_file"]).read_text().splitlines()
            if line.startswith(("ATOM  ", "HETATM")) and line[17:20].strip() == "CU"]
    ion, = ions
    assert ion[21:26] == "M 101" and float(ion[30:38]) == 6
    assert ion[76:78].upper() == "CU"
    assert result["ion_counts"]["anion_count"] == 2


@pytest.mark.parametrize("atom,element_a,element_b", [("ZN", "", "CU"), ("CU", "ZN", "")])
def test_missing_field_cannot_hide_a_conflicting_position(tmp_path, monkeypatch, atom, element_a, element_b):
    first = _atom(1, 101, 0, res="CU", alt="A", occ=0.3)[:76] + f"{element_a:>2}2+\n"
    second = _atom(2, 101, 6, res="CU", alt="B", occ=0.7)[:76] + f"{element_b:>2}2+\n"
    source = _source(tmp_path, (first + second).replace(" CU  ", f" {atom}  "), ".pdb")
    monkeypatch.setattr(water.packmol_memgen_wrapper, "is_available", lambda: False)
    result = water.solvate_structure(pdb_file=str(source), output_dir=str(tmp_path), water_model="tip3p",
                                      salt=True, saltcon=0, dist=13)
    assert result.get("code") == "unsupported_ion_for_water_model"
    assert result["next_action"] and not result.get("output_file")
