"""Unit tests for shared guardrail behavior across MDClaw tools."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mdclaw._common import (
    create_file_not_found_error,
    create_tool_not_available_error,
)
from mdclaw import forcefield_catalog as fc
from mdclaw.amber.build_system import (
    _resolve_build_amber_node_inputs,
    build_amber_system,
)
from mdclaw.amber.content_detection import (
    _canonical_pablo_ion_resname,
    _normalize_pdb_chain_id,
    _scan_pdb_ion_residue_names,
    _rewrite_pablo_ion_pdb_line,
)
from mdclaw.amber.water_utils import (
    _canonical_water_model_name as amber_canonical_water_model_name,
    _evaluate_forcefield_water_guardrails,
)
from mdclaw._node import complete_node, create_node, read_node, update_job_params
from mdclaw.simulation.equilibrate import run_equilibration
from mdclaw.simulation.minimize import run_minimization
from mdclaw.simulation.xml_contract import (
    _effective_pressure_bar,
    _signature_mismatches,
)
from mdclaw.slurm.config import _validate_against_policy
from mdclaw.solvation import (
    embed_in_membrane,
    solvate_structure,
)
from mdclaw.solvation.box import _write_box_dimensions_json
from mdclaw.solvation.constants import (
    OPENMM_FALLBACK_WATER_MAP,
    OPENMM_FALLBACK_WATER_MODELS,
    _normalize_water_model_name as solvation_canonical_water_model_name,
)


def _write_minimal_pdb(path: Path) -> None:
    path.write_text(
        "ATOM      1  N   ALA A   1      11.104  13.207  12.011  1.00 20.00           N\n"
        "END\n"
    )


def _write_minimal_box_pdb(path: Path) -> None:
    path.write_text(
        "CRYST1   30.000   30.000   30.000  90.00  90.00  90.00 P 1           1\n"
        "ATOM      1  N   ALA A   1      11.104  13.207  12.011  1.00 20.00           N\n"
        "END\n"
    )


def _create_completed_prep(job_dir: Path, pdb_file: Path) -> str:
    prep = create_node(str(job_dir), "prep")
    assert prep["success"] is True
    merged = job_dir / "nodes" / prep["node_id"] / "artifacts" / "merge" / "merged.pdb"
    merged.parent.mkdir(parents=True, exist_ok=True)
    merged.write_text(pdb_file.read_text())
    complete_node(
        str(job_dir),
        prep["node_id"],
        artifacts={"merged_pdb": "artifacts/merge/merged.pdb"},
    )
    return str(merged)


def test_common_file_and_tool_errors_have_stable_codes():
    missing = create_file_not_found_error("missing.pdb", "structure file")
    assert missing["success"] is False
    assert missing["code"] == "file_not_found"
    assert missing["context"]["code"] == "file_not_found"

    unavailable = create_tool_not_available_error("pdb4amber")
    assert unavailable["success"] is False
    assert unavailable["code"] == "tool_not_available"
    assert unavailable["context"]["code"] == "tool_not_available"


def test_build_amber_system_blocks_ff19sb_tip3p():
    result = build_amber_system(
        pdb_file="missing.pdb",
        box_dimensions={"box_a": 10.0, "box_b": 10.0, "box_c": 10.0},
        forcefield="ff19SB",
        water_model="tip3p",
    )

    assert result["success"] is False
    assert result["error_type"] == "ValidationError"
    assert result["code"] == "forcefield_water_blocked"
    assert result["context"]["guardrail_results"][0]["code"] == "forcefield_water_blocked"
    assert "ff19SB + tip3p" in result["message"]
    assert any(
        "keep water_model='tip3p'" in hint and "forcefield='ff14SB'" in hint
        for hint in result["hints"]
    )


def test_build_amber_system_rejects_unknown_water_model_even_without_box_dimensions():
    result = build_amber_system(
        pdb_file="missing.pdb",
        forcefield="ff19SB",
        water_model="opccc",
    )

    assert result["success"] is False
    assert result["error_type"] == "ValidationError"
    # The stable code is what an agent branches on; the message is prose and
    # may be reworded without breaking anyone.
    assert result["code"] == "unknown_water_model"


def test_workflow_missing_inputs_are_structured():
    solvate = solvate_structure(pdb_file=None, water_model="opc")
    assert solvate["success"] is False
    assert solvate["error_type"] == "ValidationError"
    assert solvate["code"] == "missing_pdb_file"

    eq = run_equilibration(system_xml_file=None, topology_pdb_file=None)
    assert eq["success"] is False
    assert eq["error_type"] == "ValidationError"
    assert eq["code"] == "missing_xml_topology_inputs"


def test_minimization_invalid_phosphate_selection_is_actionable(tmp_path):
    system_xml = tmp_path / "system.xml"
    topology_pdb = tmp_path / "topology.pdb"
    system_xml.write_text("<System/>")
    topology_pdb.write_text("END\n")

    result = run_minimization(
        system_xml_file=str(system_xml),
        topology_pdb_file=str(topology_pdb),
        restraint_atoms="P",
    )

    assert result["code"] == "minimization_restraint_atoms_invalid"
    assert result["allowed_values"] == [
        "solute_heavy", "CA", "backbone", "heavy",
    ]
    assert result["recommended_value"] == "solute_heavy"


def test_equilibration_invalid_restraint_selection_is_actionable(tmp_path):
    system_xml = tmp_path / "system.xml"
    topology_pdb = tmp_path / "topology.pdb"
    system_xml.write_text("<System/>")
    topology_pdb.write_text("END\n")

    result = run_equilibration(
        system_xml_file=str(system_xml),
        topology_pdb_file=str(topology_pdb),
        restraint_atoms="P",
    )

    assert result["code"] == "equilibration_restraint_atoms_invalid"
    assert result["allowed_values"] == [
        "solute_heavy", "CA", "backbone", "heavy",
    ]
    assert result["recommended_value"] == "solute_heavy"


def test_minimization_rejects_zero_match_restraints(tmp_path):
    from openmm.app import Topology, element

    system_xml = tmp_path / "system.xml"
    topology_pdb = tmp_path / "topology.pdb"
    system_xml.write_text("<System/>")
    topology_pdb.write_text("END\n")
    topology = Topology()
    chain = topology.addChain()
    residue = topology.addResidue("A", chain)
    topology.addAtom("P", element.phosphorus, residue)
    xml_inputs = SimpleNamespace(topology=topology)

    with patch(
        "mdclaw.simulation.minimize._load_xml_topology_inputs",
        return_value=xml_inputs,
    ):
        result = run_minimization(
            system_xml_file=str(system_xml),
            topology_pdb_file=str(topology_pdb),
            restraint_atoms="backbone",
            output_dir=str(tmp_path),
        )

    assert result["success"] is False
    assert result["code"] == "restraint_selection_empty"
    assert result["restraint_count"] == 0
    assert result["recommended_value"] == "solute_heavy"


def test_build_amber_system_blocks_missing_box_for_explicit_job(tmp_path):
    job_dir = tmp_path / "job_explicit"
    update_job_params(str(job_dir), {"solvation_type": "explicit"})

    result = build_amber_system(
        pdb_file="missing.pdb",
        box_dimensions={},
        forcefield="ff19SB",
        water_model="opc",
        job_dir=str(job_dir),
    )

    assert result["success"] is False
    assert result["code"] == "explicit_solvent_box_dimensions_missing"


def test_build_amber_system_phospho_forcefield_unsupported_has_code(tmp_path):
    pdb_file = tmp_path / "phospho.pdb"
    pdb_file.write_text(
        "ATOM      1  N   SEP A   1      11.104  13.207  12.011  1.00 20.00           N\n"
        "ATOM      2  CA  SEP A   1      12.104  13.207  12.011  1.00 20.00           C\n"
        "ATOM      3  C   SEP A   1      13.104  13.207  12.011  1.00 20.00           C\n"
        "ATOM      4  O   SEP A   1      14.104  13.207  12.011  1.00 20.00           O\n"
        "ATOM      5  OG  SEP A   1      12.104  14.207  12.011  1.00 20.00           O\n"
        "END\n"
    )

    with patch.dict("mdclaw.amber.forcefield_constants.PHOSAA_LIBRARY_FOR_FF", {}, clear=True):
        result = build_amber_system(
            pdb_file=str(pdb_file),
            forcefield="ff14SB",
            water_model="tip3p",
        )

    assert result["success"] is False
    assert result["error_type"] == "ValidationError"
    assert result["code"] == "phospho_forcefield_unsupported"


def test_build_amber_system_ignores_unreadable_ligand_params_json(tmp_path):
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)
    (tmp_path / "ligand_params.json").write_text("{not json")

    result = build_amber_system(
        pdb_file=str(pdb_file),
        forcefield="ff19SB",
        water_model="opc",
    )

    assert result.get("code") != "ligand_params_load_failed"
    assert result.get("code") != "invalid_ligand_parameters"


def test_build_amber_system_requires_gemmi_for_phospho_detection(tmp_path):
    pdb_file = tmp_path / "phospho.pdb"
    pdb_file.write_text(
        "ATOM      1  N   SEP A   1      11.104  13.207  12.011  1.00 20.00           N\n"
        "END\n"
    )

    with patch("mdclaw.amber.build_system._gemmi_available", return_value=False):
        result = build_amber_system(
            pdb_file=str(pdb_file),
            forcefield="ff19SB",
            water_model="opc",
        )

    assert result["success"] is False
    assert result["error_type"] == "ValidationError"
    assert result["code"] == "phospho_detection_requires_gemmi"


def test_build_amber_system_helper_failure_gets_default_code(tmp_path):
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)

    with patch(
        "mdclaw.amber.build_system._run_openmmforcefields_build",
        return_value={"success": False, "errors": ["boom"], "warnings": []},
    ):
        result = build_amber_system(
            pdb_file=str(pdb_file),
            forcefield="ff19SB",
            water_model="opc",
        )

    assert result["success"] is False
    assert result["code"] == "openmmforcefields_build_failed"


def test_build_amber_system_timeout_exception_gets_structured_code(tmp_path):
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)

    with patch(
        "mdclaw.amber.build_system._run_openmmforcefields_build",
        side_effect=TimeoutError("stage timed out"),
    ):
        result = build_amber_system(
            pdb_file=str(pdb_file),
            forcefield="ff19SB",
            water_model="opc",
        )

    assert result["success"] is False
    assert result["code"] == "openmmforcefields_build_timeout"
    assert any("timed out" in err for err in result["errors"])


def test_pablo_ion_rewrite_covers_multivalent_ions():
    line = (
        "HETATM    1  MG2 MG2 A   1      10.000  10.000  10.000  1.00 20.00          Mg\n"
    )

    rewritten, changed = _rewrite_pablo_ion_pdb_line(line)

    assert changed is True
    assert rewritten[12:16].strip() == "MG"
    assert rewritten[17:20].strip() == "MG"
    assert rewritten[76:78].strip() == "Mg"


def test_pablo_ion_normalization_preserves_exact_oxidation_state_names():
    expected_elements = {
        "FE": "Fe",
        "FE2": "Fe",
        "CU": "Cu",
        "CU1": "Cu",
    }

    for serial, (resname, element) in enumerate(expected_elements.items(), start=1):
        line = (
            f"HETATM{serial:5d} {resname:<4} {resname:>3} A{serial:4d}"
            f"      10.000  10.000  10.000  1.00 20.00          {element:>2}\n"
        )
        rewritten, changed = _rewrite_pablo_ion_pdb_line(line)

        assert changed is True
        assert _canonical_pablo_ion_resname(resname) == resname
        assert rewritten[12:16].strip() == resname
        assert rewritten[17:20].strip() == resname
        assert rewritten[76:78].strip() == element

    assert _canonical_pablo_ion_resname("FE3") == "FE"
    assert _canonical_pablo_ion_resname("CU2") == "CU"


def test_pablo_ion_normalization_does_not_rewrite_rna_inosine():
    line = (
        "ATOM      1  C1'   I A   1      10.000  10.000  10.000"
        "  1.00 20.00           C\n"
    )

    rewritten, changed = _rewrite_pablo_ion_pdb_line(line)

    assert changed is False
    assert rewritten == line
    assert _canonical_pablo_ion_resname("I") is None


def test_build_amber_system_pins_exact_multistate_ion_templates(tmp_path):
    from openmm import NonbondedForce, XmlSerializer, unit

    cases = [
        ("AG", "Ag", 1),
        ("Ag", "Ag", 2),
        ("CE", "Ce", 3),
        ("Ce", "Ce", 4),
        ("CR", "Cr", 3),
        ("Cr", "Cr", 2),
        ("CU1", "Cu", 1),
        ("CU", "Cu", 2),
        ("EU", "Eu", 2),
        ("EU3", "Eu", 3),
        ("FE2", "Fe", 2),
        ("FE", "Fe", 3),
        ("Sm", "Sm", 2),
        ("SM", "Sm", 3),
        ("TL", "Tl", 1),
        ("Tl", "Tl", 3),
    ]
    pdb = tmp_path / "multistate_ions.pdb"
    pdb.write_text(
        "\n".join(
            f"HETATM{serial:5d} {resname:<4} {resname:>3} A{serial:4d}    "
            f"{10.0 + ((serial - 1) % 4) * 15.0:8.3f}"
            f"{10.0 + ((serial - 1) // 4) * 15.0:8.3f}{10.0:8.3f}"
            f"  1.00  0.00          {element:>2}"
            for serial, (resname, element, _charge) in enumerate(cases, start=1)
        )
        + "\n"
        + "HETATM   17  O   HOH W  17      70.000  70.000  70.000  1.00  0.00           O\n"
        + "HETATM   18  H1  HOH W  17      70.957  70.000  70.000  1.00  0.00           H\n"
        + "HETATM   19  H2  HOH W  17      69.760  70.927  70.000  1.00  0.00           H\n"
        + "END\n"
    )

    result = build_amber_system(
        pdb_file=str(pdb),
        forcefield="ff19SB",
        water_model="opc",
        box_dimensions={"box_a": 80.0, "box_b": 80.0, "box_c": 80.0},
        hmr=False,
        pablo_auto_download=False,
        output_dir=str(tmp_path / "out"),
        minimize_max_iterations=1,
    )

    assert result["success"] is True, result.get("errors")
    system = XmlSerializer.deserialize(Path(result["system_xml"]).read_text())
    nonbonded = next(
        force for force in system.getForces() if isinstance(force, NonbondedForce)
    )
    charges = [
        float(
            nonbonded.getParticleParameters(index)[0].value_in_unit(
                unit.elementary_charge
            )
        )
        for index in range(nonbonded.getNumParticles())
    ]
    assert charges[:len(cases)] == [
        float(charge) for _name, _element, charge in cases
    ]


def test_pablo_ion_rewrite_preserves_short_records_and_newline():
    # Some writers emit ion atoms as short records that stop after the
    # temperature-factor column (no element column). The rewrite must keep the
    # line terminator at the very end so consecutive records do not merge.
    short_line = "ATOM      2 CL    CL I   2     -55.412 -22.344  24.816  1.00  0.00\n"

    rewritten, changed = _rewrite_pablo_ion_pdb_line(short_line)

    assert changed is True
    assert rewritten.startswith("ATOM  ")
    assert rewritten.endswith("\n")
    assert rewritten.count("\n") == 1
    assert rewritten[17:20].strip() == "CL"
    assert rewritten[76:78].strip() == "Cl"
    # A block of stacked short records must round-trip to one record per line.
    block = short_line * 3
    joined = "".join(
        _rewrite_pablo_ion_pdb_line(part + "\n")[0]
        for part in block.splitlines()
    )
    assert all(row.startswith("ATOM  ") for row in joined.splitlines())
    assert len(joined.splitlines()) == 3


def test_pablo_ion_rewrite_preserves_crlf_terminator():
    line = "ATOM      1 CL    CL I   1     -24.576 -13.085  23.008  1.00  0.00\r\n"

    rewritten, _ = _rewrite_pablo_ion_pdb_line(line)

    assert rewritten.endswith("\r\n")
    assert rewritten[76:78].strip() == "Cl"


def test_bare_ion_scan_requires_single_atom_heterogen(tmp_path):
    pdb = tmp_path / "ions_and_inosine.pdb"

    def atom_line(record: str, serial: int, atom: str, resname: str, element: str) -> str:
        return (
            f"{record:<6}{serial:5d} {atom:^4s} {resname:>3s} A{serial:4d}"
            f"    {float(serial):8.3f}{0.0:8.3f}{0.0:8.3f}"
            f"{1.00:6.2f}{20.00:6.2f}          {element:>2s}\n"
        )

    pdb.write_text(
        atom_line("ATOM", 1, "C1'", "I", "C")
        + atom_line("ATOM", 2, "N9", "I", "N")
        + atom_line("HETATM", 3, "C1", "I", "C")
        + atom_line("HETATM", 3, "N1", "I", "N")
        + atom_line("HETATM", 4, "I", "I", "I")
        + "END\n"
    )

    assert _scan_pdb_ion_residue_names(pdb) == ["I"]


def test_blank_his_chain_ids_normalize_to_same_key():
    assert _normalize_pdb_chain_id(" ") == ""
    assert _normalize_pdb_chain_id("") == ""
    assert _normalize_pdb_chain_id(None) == ""


def test_forcefield_guardrail_warning_for_ff19sb_opc3():
    results = _evaluate_forcefield_water_guardrails("ff19SB", "opc3")

    assert len(results) == 1
    assert results[0]["severity"] == "warning"
    assert results[0]["code"] == "forcefield_water_not_preferred"


def test_forcefield_guardrail_allows_recommended_and_legacy_pairs():
    assert _evaluate_forcefield_water_guardrails("ff19SB", "opc") == []
    assert _evaluate_forcefield_water_guardrails("ff14SB", "tip3p") == []


def test_case_insensitive_water_model_normalization():
    assert amber_canonical_water_model_name("OPC") == "opc"
    assert solvation_canonical_water_model_name("SPC/E") == "spce"
    assert fc.normalize_water("TIP3P") == "tip3p"


def test_implicit_solvent_pressure_signature_uses_zero_bar():
    assert _effective_pressure_bar(1.0, "GBn2") == 0.0
    assert _effective_pressure_bar(None, "OBC2") == 0.0
    assert _effective_pressure_bar(1.0, None) == 1.0

    restart_sig = {
        "solvent_type": "implicit",
        "ensemble": "NVT",
        "pressure_bar": _effective_pressure_bar(1.0, "OBC2"),
        "implicit_solvent": "OBC2",
    }
    prod_sig = {
        "solvent_type": "implicit",
        "ensemble": "NVT",
        "pressure_bar": _effective_pressure_bar(None, "OBC2"),
        "implicit_solvent": "OBC2",
    }

    assert _signature_mismatches(
        restart_sig,
        prod_sig,
        ("solvent_type", "ensemble", "pressure_bar", "implicit_solvent"),
    ) == []


def test_build_amber_system_marks_water_model_unused_for_vacuum_topology(tmp_path):
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)
    job_dir = tmp_path / "job_implicit"
    update_job_params(str(job_dir), {"water_model": "opc"})
    merged_pdb = _create_completed_prep(job_dir, pdb_file)
    node = create_node(str(job_dir), "topo", parent_node_ids=["prep_001"])
    assert node["success"] is True

    # Mock the openmmforcefields build helper rather than tleap; PR3 retires
    # the tleap process entirely. The test exercises the water-model
    # parameter-marking behavior, not the actual System build.
    def _fake_om_build(**kwargs):
        kwargs["system_xml_file"].write_text("<System/>")
        kwargs["topology_pdb_file"].write_text("REMARK fake\nEND\n")
        kwargs["state_xml_file"].write_text("<State/>")
        return {
            "success": True,
            "errors": [],
            "warnings": [],
            "system_xml": str(kwargs["system_xml_file"]),
            "topology_pdb": str(kwargs["topology_pdb_file"]),
            "state_xml": str(kwargs["state_xml_file"]),
            "num_atoms": 1,
            "num_residues": 1,
            "forcefield_provenance": {
                "kind": "amber_via_openmmforcefields",
                "openmm_xml": ["amber/protein.ff14SB.xml"],
            },
        }

    with patch(
        "mdclaw.amber.build_system._run_openmmforcefields_build",
        side_effect=_fake_om_build,
    ):
        result = build_amber_system(
            pdb_file=merged_pdb,
            job_dir=str(job_dir),
            node_id=node["node_id"],
            forcefield="ff14SB",
            water_model="opc",
        )

    assert result["success"] is True
    assert result["solvent_type"] == "vacuum"
    assert result["parameters"]["water_model"] is None
    assert result["parameters"]["water_model_status"] == "not_used_for_vacuum_solvent"

    node_data = read_node(str(job_dir), node["node_id"])
    assert node_data["metadata"]["water_model"] is None
    progress = json.loads((job_dir / "progress.json").read_text())
    assert progress["params"]["water_model"] is None
    assert progress["params"]["solvation_type"] == "vacuum"


def test_build_amber_system_explicit_false_overrides_membrane_dag_metadata():
    with patch(
        "mdclaw._node.validate_node_execution_context",
        return_value={"success": True},
    ), patch(
        "mdclaw._node.resolve_node_inputs",
        return_value={"is_membrane": True, "pdb_file": "/tmp/solvated.pdb"},
    ):
        result = _resolve_build_amber_node_inputs(
            job_dir="/tmp/job",
            node_id="topo_001",
            actual_conditions={},
            pdb_file=None,
            ligand_chemistry=None,
            modxna_params=None,
            disulfide_bonds=None,
            glycan_metadata=None,
            glycan_linkages=None,
            box_dimensions=None,
            is_membrane=False,
        )

    assert result["success"] is True
    assert result["is_membrane"] is False


def test_build_amber_system_rejects_explicit_pdb_outside_dag(tmp_path):
    job_dir = tmp_path / "job"
    source_pdb = tmp_path / "input.pdb"
    _write_minimal_pdb(source_pdb)
    _create_completed_prep(job_dir, source_pdb)
    node = create_node(str(job_dir), "topo", parent_node_ids=["prep_001"])
    partial = job_dir / "nodes" / "topo_failed" / "artifacts" / "partial.pdb"
    partial.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_pdb(partial)

    result = _resolve_build_amber_node_inputs(
        job_dir=str(job_dir),
        node_id=node["node_id"],
        actual_conditions={},
        pdb_file=str(partial),
        ligand_chemistry=None,
        modxna_params=None,
        disulfide_bonds=None,
        glycan_metadata=None,
        glycan_linkages=None,
        box_dimensions=None,
        is_membrane=None,
    )

    assert result["success"] is False
    assert result["code"] == "input_resolution_blocked"
    assert "conflicts with DAG-resolved artifact" in result["errors"][0]
    assert read_node(str(job_dir), node["node_id"])["status"] == "pending"  # refused before begin_node: rerunnable


def test_build_amber_system_unspecified_membrane_uses_dag_metadata():
    with patch(
        "mdclaw._node.validate_node_execution_context",
        return_value={"success": True},
    ), patch(
        "mdclaw._node.resolve_node_inputs",
        return_value={"is_membrane": True, "pdb_file": "/tmp/solvated.pdb"},
    ):
        result = _resolve_build_amber_node_inputs(
            job_dir="/tmp/job",
            node_id="topo_001",
            actual_conditions={},
            pdb_file=None,
            ligand_chemistry=None,
            modxna_params=None,
            disulfide_bonds=None,
            glycan_metadata=None,
            glycan_linkages=None,
            box_dimensions=None,
            is_membrane=None,
        )

    assert result["success"] is True
    assert result["is_membrane"] is True


def test_solvate_structure_blocks_opc_on_openmm_fallback(tmp_path):
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available", return_value=False):
        result = solvate_structure(
            pdb_file=str(pdb_file),
            output_dir=str(tmp_path / "solvate"),
            water_model="opc",
        )

    assert result["success"] is False
    assert result["error_type"] == "ValidationError"
    assert result["code"] == "openmm_fallback_unsupported_water_model"
    assert any("AmberTools" in hint for hint in result["hints"])


def test_openmm_fallback_water_model_invariants():
    assert OPENMM_FALLBACK_WATER_MODELS == set(OPENMM_FALLBACK_WATER_MAP)


def test_write_box_dimensions_json_roundtrip(tmp_path):
    box = {"box_a": 50.0, "box_b": 50.0, "box_c": 50.0,
           "alpha": 90.0, "beta": 90.0, "gamma": 90.0, "is_cubic": True}

    path = _write_box_dimensions_json(tmp_path, box)

    assert path is not None
    assert path == tmp_path / "box_dimensions.json"
    assert json.loads(path.read_text()) == box


def test_solvate_structure_node_mode_openmm_fallback_writes_artifacts_directly(tmp_path):
    """OpenMM fallback in node mode must place artifacts directly under
    ``nodes/<id>/artifacts/`` (no ``solvate_<id>/`` subdirectory) so the
    paths registered on ``node.json`` resolve to real files. Regression
    guard for the path-mismatch bug where ``_solvate_with_openmm`` ran
    ``create_unique_subdir`` while the caller registered a flat path.
    """
    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)
    job_dir = tmp_path / "job"
    merged_pdb = _create_completed_prep(job_dir, pdb_file)
    create_node(str(job_dir), "solv", parent_node_ids=["prep_001"])
    node_id = "solv_001"

    def _fake_openmm(*, pdb_path, result, output_dir, output_name, dist,
                     cubic, salt, saltcon, salt_c, salt_a, water_model,
                     subdirectory=True, kept_waters=None):
        assert not kept_waters
        # Stand-in for the real OpenMM solvation: honour the same
        # subdirectory contract and persist box_dimensions.json so the
        # caller's complete_node receives matching artifact paths.
        from mdclaw.solvation.box import (
            _write_box_dimensions_json as _wbd,
        )
        from mdclaw._common import create_unique_subdir
        base = Path(output_dir)
        out_dir = create_unique_subdir(base, "solvate") if subdirectory else base
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{output_name}.pdb").write_text("ATOM\nEND\n")
        box = {"box_a": 40.0, "box_b": 40.0, "box_c": 40.0,
               "alpha": 90.0, "beta": 90.0, "gamma": 90.0, "is_cubic": True}
        _wbd(out_dir, box)
        result["success"] = True
        result["output_dir"] = str(out_dir)
        result["output_file"] = str(out_dir / f"{output_name}.pdb")
        result["box_dimensions"] = box
        result["statistics"] = {"total_atoms": 1, "method": "fake"}
        return result

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available",
               return_value=False), \
         patch("mdclaw.solvation.water._solvate_with_openmm",
               side_effect=_fake_openmm):
        result = solvate_structure(
            pdb_file=merged_pdb,
            water_model="tip3p",
            job_dir=str(job_dir),
            node_id=node_id,
        )

    assert result["success"] is True, result.get("errors")
    artifacts_dir = job_dir / "nodes" / node_id / "artifacts"
    assert (artifacts_dir / "solvated.pdb").exists()
    assert (artifacts_dir / "box_dimensions.json").exists()

    node_data = read_node(str(job_dir), node_id)
    assert node_data["status"] == "completed"
    assert node_data["artifacts"]["solvated_pdb"] == "artifacts/solvated.pdb"
    assert node_data["artifacts"]["box_dimensions"] == "artifacts/box_dimensions.json"


def test_solvate_structure_node_mode_records_the_packmol_memgen_backend(tmp_path):
    """The solv node names the program that built its box, so a report can cite
    packmol-memgen and PACKMOL from the record; the OpenMM fallback above names
    itself ``openmm_fallback``."""
    from mdclaw._common import installed_version

    pdb_file = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb_file)
    job_dir = tmp_path / "job"
    merged_pdb = _create_completed_prep(job_dir, pdb_file)
    create_node(str(job_dir), "solv", parent_node_ids=["prep_001"])

    def _fake_packmol_memgen(args, cwd=None, timeout=None):
        _write_minimal_box_pdb(Path(args[args.index("-o") + 1]))
        return SimpleNamespace(stdout="", stderr="")

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available", return_value=True), \
         patch("mdclaw.solvation._base.packmol_memgen_wrapper.run", side_effect=_fake_packmol_memgen):
        result = solvate_structure(pdb_file=merged_pdb, water_model="opc",
                                   job_dir=str(job_dir), node_id="solv_001")

    assert result["success"] is True, result.get("errors")
    metadata = read_node(str(job_dir), "solv_001")["metadata"]
    assert metadata["backend"] == "packmol-memgen"
    assert metadata["backend_version"] == installed_version("packmol_memgen")


def test_embed_in_membrane_node_mode_autoresolves_prep_merged_pdb(tmp_path):
    job_dir = tmp_path / "job_membrane"
    create_node(str(job_dir), "prep")
    merged_pdb = job_dir / "nodes" / "prep_001" / "artifacts" / "merge" / "merged.pdb"
    merged_pdb.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_pdb(merged_pdb)
    complete_node(
        str(job_dir),
        "prep_001",
        artifacts={"merged_pdb": "artifacts/merge/merged.pdb"},
    )
    create_node(str(job_dir), "solv", parent_node_ids=["prep_001"])

    def _fake_packmol_memgen(args, cwd=None, timeout=None):
        output_path = Path(args[args.index("-o") + 1])
        output_path.write_text(
            "CRYST1   40.000   41.000   42.000  90.00  90.00  90.00 P 1           1\n"
            "ATOM      1  N   ALA A   1      11.104  13.207  12.011  1.00 20.00           N\n"
            "END\n"
        )
        return SimpleNamespace(stdout="", stderr="")

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available",
               return_value=True), \
         patch("mdclaw.solvation._base.packmol_memgen_wrapper.run",
               side_effect=_fake_packmol_memgen):
        result = embed_in_membrane(
            job_dir=str(job_dir),
            node_id="solv_001",
            lipids="POPC",
            ratio="1",
            water_model="opc",
            preoriented=True,
            membrane_backend="packmol-memgen",
        )

    assert result["success"] is True, result.get("errors")
    assert result["input_file"] == str(merged_pdb)

    artifacts_dir = job_dir / "nodes" / "solv_001" / "artifacts"
    assert (artifacts_dir / "membrane.pdb").exists()
    assert (artifacts_dir / "box_dimensions.json").exists()

    node_data = read_node(str(job_dir), "solv_001")
    assert node_data["status"] == "completed"
    assert node_data["artifacts"]["solvated_pdb"] == "artifacts/membrane.pdb"
    assert node_data["artifacts"]["box_dimensions"] == "artifacts/box_dimensions.json"
    assert node_data["metadata"]["is_membrane"] is True
    assert node_data["metadata"]["water_model"] == "opc"
    assert node_data["metadata"]["lipid_type"] == "POPC"


def test_solvate_structure_applies_salt_override_fallback_with_warning(tmp_path):
    input_pdb = tmp_path / "merged.pdb"
    _write_minimal_pdb(input_pdb)
    calls = []

    def _fake_packmol_memgen(args, cwd=None, timeout=None):
        calls.append(list(args))
        if len(calls) == 1:
            Path(cwd, "packmol-memgen.log").write_text(
                "WARNING:\n"
                "The concentration of ions required to neutralize the system is higher "
                "than the concentration specified.\n"
            )
            return SimpleNamespace(stdout="", stderr="")
        output_path = Path(args[args.index("-o") + 1])
        _write_minimal_box_pdb(output_path)
        return SimpleNamespace(stdout="", stderr="")

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available",
               return_value=True), \
         patch("mdclaw.solvation._base.packmol_memgen_wrapper.run",
               side_effect=_fake_packmol_memgen):
        result = solvate_structure(
            pdb_file=str(input_pdb),
            output_dir=str(tmp_path),
            salt=True,
            saltcon=0.15,
            water_model="opc",
        )

    assert result["success"] is True
    assert result["salt_override_required"] is True
    assert result["salt_override_applied"] is True
    assert result["packmol_memgen_option"] == "--salt_override"
    assert result["parameters"]["salt_override_applied"] is True
    assert any("--salt_override" in msg for msg in result["warnings"])
    assert Path(result["initial_packmol_memgen_log"]).exists()
    assert len(calls) == 2
    assert "--salt_override" not in calls[0]
    assert "--salt_override" in calls[1]


def test_embed_in_membrane_applies_salt_override_fallback_with_warning(tmp_path):
    input_pdb = tmp_path / "merged.pdb"
    _write_minimal_pdb(input_pdb)
    calls = []

    def _fake_packmol_memgen(args, cwd=None, timeout=None):
        calls.append(list(args))
        if len(calls) == 1:
            Path(cwd, "packmol-memgen.log").write_text(
                "WARNING:\n"
                "The concentration of ions required to neutralize the system is higher "
                "than the concentration specified.\n"
            )
            return SimpleNamespace(stdout="", stderr="")
        output_path = Path(args[args.index("-o") + 1])
        _write_minimal_box_pdb(output_path)
        return SimpleNamespace(stdout="", stderr="")

    with patch("mdclaw.solvation._base.packmol_memgen_wrapper.is_available",
               return_value=True), \
         patch("mdclaw.solvation._base.packmol_memgen_wrapper.run",
               side_effect=_fake_packmol_memgen):
        result = embed_in_membrane(
            pdb_file=str(input_pdb),
            output_dir=str(tmp_path),
            lipids="POPC:POPE:CHL1",
            ratio="2:1:1",
            salt=True,
            saltcon=0.15,
            salt_override=False,
            water_model="opc",
            packmol_race_lanes=1,
            preoriented=True,
            membrane_backend="packmol-memgen",
        )

    assert result["success"] is True
    assert result["salt_override_required"] is True
    assert result["salt_override_applied"] is True
    assert result["packmol_memgen_option"] == "--salt_override"
    assert result["parameters"]["salt_override_applied"] is True
    assert any("--salt_override" in msg for msg in result["warnings"])
    assert Path(result["initial_packmol_memgen_log"]).exists()
    assert len(calls) == 2
    assert "--salt_override" not in calls[0]
    assert "--salt_override" in calls[1]


def test_standard_water_xml_ion_coverage_includes_common_metals():
    from mdclaw.chemistry_constants import COMMON_IONS, is_standard_bare_ion_resname

    common = {"NA", "CL", "K", "MG", "CA", "MN", "ZN", "FE", "FE2", "CU", "CO", "NI", "CD", "HG"}

    assert common <= fc.standard_ion_resnames_for_water("opc")
    assert {"MG", "CA", "MN", "ZN"} <= fc.standard_ion_resnames_for_water("tip3p")
    assert "I" in fc.standard_ion_resnames_for_water("opc")
    assert "I" not in fc.standard_ion_resnames_for_water("tip3p")
    assert "IOD" in fc.standard_ion_resnames_for_water("tip3p")
    assert fc.standard_ion_resnames_for_water("tip3p-fb") == fc.standard_ion_resnames_for_water("tip3p")
    assert "I" not in COMMON_IONS
    assert is_standard_bare_ion_resname("I") is True
    assert fc.water_model_supports_standard_ion("OPC", "ZN") is True
    assert fc.water_model_supports_standard_ion("tip3p", "IOD") is True
    assert fc.water_model_supports_standard_ion("opc", "MCO") is False


def test_policy_unparseable_time_and_memory_are_warnings():
    results = _validate_against_policy(
        partition=None,
        gpus=0,
        cpus_per_task=1,
        nodes=1,
        time_limit="not-a-time",
        memory="not-a-memory",
        policy={"max_time_limit": "12:00:00", "max_memory": "64G"},
    )

    assert {result["code"] for result in results} == {
        "policy_time_unparseable",
        "policy_memory_unparseable",
    }
    assert all(result["severity"] == "warning" for result in results)


# ----------------------------------------------------------------------------
# Review fix 3: hmr / implicit_solvent flow into actual_conditions
# ----------------------------------------------------------------------------


def test_build_amber_system_passes_hmr_and_implicit_into_node_conditions(tmp_path):
    """Topo nodes can declare ``hmr`` / ``implicit_solvent`` as conditions
    on creation. ``build_amber_system`` must surface those from its
    keyword arguments into ``actual_conditions`` so
    ``validate_node_execution_context`` can match them against
    ``node.conditions``. (Review fix 3 of openmmforcefields-unification.)"""
    from unittest.mock import patch
    from mdclaw.amber.build_system import build_amber_system

    pdb = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb)
    job_dir = tmp_path / "job_hmr_condition_match"
    update_job_params(str(job_dir), {"water_model": "opc"})
    merged_pdb = _create_completed_prep(job_dir, pdb)
    node = create_node(
        str(job_dir),
        "topo",
        parent_node_ids=["prep_001"],
        conditions={"hmr": True},
    )
    assert node["success"] is True

    def _fake_om_build(**kwargs):
        kwargs["system_xml_file"].write_text("<System/>")
        kwargs["topology_pdb_file"].write_text("REMARK fake\nEND\n")
        kwargs["state_xml_file"].write_text("<State/>")
        return {
            "success": True,
            "errors": [],
            "warnings": [],
            "system_xml": str(kwargs["system_xml_file"]),
            "topology_pdb": str(kwargs["topology_pdb_file"]),
            "state_xml": str(kwargs["state_xml_file"]),
            "num_atoms": 1,
            "num_residues": 1,
            "forcefield_provenance": {
                "kind": "amber_via_openmmforcefields",
                "openmm_xml": [],
                "method": {"hmr": kwargs.get("hmr", False)},
            },
        }

    with patch(
        "mdclaw.amber.build_system._run_openmmforcefields_build",
        side_effect=_fake_om_build,
    ):
        # Matching hmr=True against the declared condition succeeds.
        ok = build_amber_system(
            pdb_file=merged_pdb,
            job_dir=str(job_dir),
            node_id=node["node_id"],
            forcefield="ff14SB",
            water_model="opc",
            hmr=True,
        )
        assert ok["success"] is True, ok.get("errors")


def test_build_amber_system_blocks_hmr_condition_mismatch(tmp_path):
    """If the topo node declared ``hmr=True`` but the run came in with
    ``hmr=False``, validation must fail before the build helper runs."""
    from unittest.mock import patch
    from mdclaw.amber.build_system import build_amber_system

    pdb = tmp_path / "input.pdb"
    _write_minimal_pdb(pdb)
    job_dir = tmp_path / "job_hmr_condition_mismatch"
    update_job_params(str(job_dir), {"water_model": "opc"})
    merged_pdb = _create_completed_prep(job_dir, pdb)
    node = create_node(
        str(job_dir),
        "topo",
        parent_node_ids=["prep_001"],
        conditions={"hmr": True},
    )
    assert node["success"] is True

    # The build helper must NOT be reached when conditions mismatch.
    helper_called = {"yes": False}

    def _fake_om_build(**kwargs):
        helper_called["yes"] = True
        return {"success": True, "errors": [], "warnings": []}

    with patch(
        "mdclaw.amber.build_system._run_openmmforcefields_build",
        side_effect=_fake_om_build,
    ):
        result = build_amber_system(
            pdb_file=merged_pdb,
            job_dir=str(job_dir),
            node_id=node["node_id"],
            forcefield="ff14SB",
            water_model="opc",
            hmr=False,
        )

    assert result.get("success", False) is False
    assert any("condition" in e for e in result.get("errors", []))
    assert helper_called["yes"] is False, (
        "Condition mismatch must short-circuit before the build helper runs."
    )
    assert read_node(str(job_dir), node["node_id"])["status"] == "pending"  # refused before begin_node: rerunnable


def test_build_amber_system_node_missing_pdb_marks_failed(tmp_path):
    from mdclaw.amber.build_system import build_amber_system

    job_dir = tmp_path / "job_topo_missing_input"
    update_job_params(str(job_dir), {"water_model": "opc"})
    node = create_node(str(job_dir), "topo")
    assert node["success"] is True

    result = build_amber_system(job_dir=str(job_dir), node_id=node["node_id"])

    assert result["success"] is False
    assert result["code"] == "node_execution_context_invalid"
    assert "parent_required" in result["blocking_codes"]
    assert read_node(str(job_dir), node["node_id"])["status"] == "pending"  # refused before begin_node: rerunnable


def test_prepare_complex_node_input_resolution_marks_failed(tmp_path):
    from mdclaw.structure.prepare_complex import prepare_complex

    job_dir = tmp_path / "job_prep_missing_source"
    node = create_node(str(job_dir), "prep")
    assert node["success"] is True

    result = prepare_complex(job_dir=str(job_dir), node_id=node["node_id"])

    assert result["success"] is False
    assert result["code"] == "node_execution_context_invalid"
    assert "parent_required" in result["blocking_codes"]
    assert read_node(str(job_dir), node["node_id"])["status"] == "pending"  # refused before begin_node: rerunnable


def test_solvate_structure_node_condition_mismatch_marks_failed(tmp_path):
    job_dir = tmp_path / "job_solv_condition_mismatch"
    node = create_node(str(job_dir), "solv", conditions={"water_model": "opc"})
    assert node["success"] is True

    result = solvate_structure(
        pdb_file="missing.pdb",
        water_model="tip3p",
        job_dir=str(job_dir),
        node_id=node["node_id"],
    )

    assert result["success"] is False
    assert any("condition" in error for error in result.get("errors", []))
    assert read_node(str(job_dir), node["node_id"])["status"] == "pending"  # refused before begin_node: rerunnable


def _valid_distance_restraints():
    return [{
        "name": "tm3_tm6",
        "selection_group1": "index 0",
        "selection_group2": "index 1",
        "force_constant_kj_mol_nm2": 1000.0,
        "target_distance_nm": 1.2,
    }]


def test_run_production_rejects_empty_distance_restraints():
    from mdclaw.simulation.production import run_production

    result = run_production(distance_restraints=[])

    assert result["success"] is False
    assert result["code"] == "distance_restraints_invalid"


def test_run_production_rejects_two_bias_routes():
    from mdclaw.simulation.production import run_production

    result = run_production(
        custom_force_script="bias.py",
        distance_restraints=_valid_distance_restraints(),
    )

    assert result["success"] is False
    assert result["code"] == "production_bias_conflict"


def test_run_production_rejects_checkpoint_for_bias(tmp_path):
    from mdclaw.simulation.production import run_production

    system_xml = tmp_path / "system.xml"
    topology_pdb = tmp_path / "topology.pdb"
    checkpoint = tmp_path / "checkpoint.chk"
    system_xml.write_text("")
    topology_pdb.write_text("")
    checkpoint.write_bytes(b"")

    result = run_production(
        system_xml_file=str(system_xml),
        topology_pdb_file=str(topology_pdb),
        restart_from=str(checkpoint),
        distance_restraints=_valid_distance_restraints(),
    )

    assert result["success"] is False
    assert result["code"] == "production_bias_checkpoint_unsupported"


# ---------------------------------------------------------------------------
# The water model is decided at solvation; the topology inherits it
# ---------------------------------------------------------------------------


def test_topology_inherits_the_solv_water_model_and_pairs_the_forcefield():
    from mdclaw.amber.water_utils import default_forcefield_for_water, resolve_water_and_forcefield

    assert default_forcefield_for_water("opc") == "ff19SB"
    assert default_forcefield_for_water("tip3p") == "ff14SB"
    assert default_forcefield_for_water("TIP3P") == "ff14SB"
    assert default_forcefield_for_water("tip4pew") == "ff19SB"

    inherited = resolve_water_and_forcefield(
        water_model=None, forcefield=None, solvation_water_model="tip3p",
        solvation_node_id="solv_001", job_dir="/j", node_id="topo_001")
    assert inherited["water_model"] == "tip3p" and inherited["forcefield"] == "ff14SB"
    assert inherited["water_model_source"] == "inherited from solv node solv_001"
    assert inherited["mismatch"] is None
    assert any("defaulted to ff14SB" in w for w in inherited["warnings"])

    explicit = resolve_water_and_forcefield(
        water_model="TIP3P", forcefield="ff99SBildn", solvation_water_model="tip3p",
        solvation_node_id="solv_001")
    assert explicit["mismatch"] is None and explicit["forcefield"] == "ff99SBildn"
    assert explicit["forcefield_source"] == "argument" and explicit["warnings"] == []

    standalone = resolve_water_and_forcefield(water_model=None, forcefield=None)
    assert (standalone["water_model"], standalone["forcefield"]) == ("opc", "ff19SB")
    assert standalone["water_model_source"] == "default"


def test_topology_water_mismatch_names_both_ways_out(tmp_path):
    """036_ligand_1ceb: solvated with the default, built with --water-model tip3p."""
    from mdclaw.amber.water_utils import resolve_water_and_forcefield

    verdict = resolve_water_and_forcefield(
        water_model="tip3p", forcefield=None, solvation_water_model="opc",
        solvation_node_id="solv_001", job_dir="/j", node_id="topo_001")
    mismatch = verdict["mismatch"]
    assert "solv_001" in mismatch["message"] and "'opc'" in mismatch["message"]
    assert mismatch["next_action"].startswith("mdclaw --job-dir /j --node-id topo_001 build_amber_system")
    assert any("--node-type solv" in h and "--water-model tip3p" in h for h in mismatch["hints"])

    # Through the tool, in node mode: the topo node is spent with the fix on record.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    update_job_params(str(job_dir), {"solvent_regime": "explicit"})
    source = create_node(str(job_dir), "source")["node_id"]
    (job_dir / "nodes" / source / "artifacts").mkdir(parents=True, exist_ok=True)
    (job_dir / "nodes" / source / "artifacts" / "sb.json").write_text("{}")
    complete_node(str(job_dir), source, artifacts={"source_bundle": "artifacts/sb.json"})
    prep = create_node(str(job_dir), "prep", parent_node_ids=[source])["node_id"]
    merged = job_dir / "nodes" / prep / "artifacts" / "merge" / "merged.pdb"
    merged.parent.mkdir(parents=True)
    _write_minimal_pdb(merged)
    complete_node(str(job_dir), prep, artifacts={"merged_pdb": "artifacts/merge/merged.pdb"})
    solv = create_node(str(job_dir), "solv", parent_node_ids=[prep])["node_id"]
    solvated = job_dir / "nodes" / solv / "artifacts" / "solvated.pdb"
    solvated.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_box_pdb(solvated)
    _write_box_dimensions_json(job_dir / "nodes" / solv / "artifacts",
                               {"box_a": 30.0, "box_b": 30.0, "box_c": 30.0})
    complete_node(str(job_dir), solv,
                  artifacts={"solvated_pdb": "artifacts/solvated.pdb",
                             "box_dimensions": "artifacts/box_dimensions.json"},
                  metadata={"water_model": "opc"})
    topo = create_node(str(job_dir), "topo", parent_node_ids=[solv])["node_id"]

    result = build_amber_system(job_dir=str(job_dir), node_id=topo, water_model="tip3p")
    assert result["success"] is False
    assert result["code"] == "solvation_topology_water_model_mismatch"
    assert solv in result["message"]
    assert any("--node-type solv" in h for h in result["hints"])
    assert read_node(str(job_dir), topo)["status"] == "pending"  # refused before begin_node: rerunnable


def test_prepare_complex_refuses_malformed_disulfide_pairs_before_touching_the_node(tmp_path):
    from mdclaw.structure.prepare_complex import prepare_complex

    standalone = prepare_complex(structure_file="missing.pdb", disulfide_pairs=["A:1-A:2"])
    assert standalone["success"] is False
    assert standalone["code"] == "invalid_disulfide_pairs"
    assert "disulfide_pairs[0]" in standalone["message"]

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    update_job_params(str(job_dir), {"solvent_regime": "explicit"})
    source = create_node(str(job_dir), "source")["node_id"]
    prep = create_node(str(job_dir), "prep", parent_node_ids=[source])["node_id"]
    blocked = prepare_complex(job_dir=str(job_dir), node_id=prep,
                              disulfide_pairs=[{"cys1": {"chain": "A"}, "cys2": {"chain": "A", "resnum": 4}}])
    assert blocked["code"] == "invalid_disulfide_pairs"
    assert "cys1.resnum" in blocked["message"]
    assert read_node(str(job_dir), prep)["status"] == "pending"
