"""Study-level aggregation of independent MM/PB(GB)SA replicate analyses."""

from __future__ import annotations

import csv
import json
import math
import os
import statistics
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import ensure_directory, setup_logger
from mdclaw._tool_meta import tool_parameter_examples
from mdclaw.analyze.mmpbsa import _endpoint_interpretation
from mdclaw.study.workflow import list_study_jobs

logger = setup_logger(__name__)


_PROTOCOL_KEYS = (
    "backend",
    "energy_backend",
    "solvation_method",
    "gb_model",
    "igb",
    "radii_set",
    "salt_concentration_molar",
    "internal_dielectric",
    "external_dielectric",
    "ligand_selection",
    "start_frame",
    "end_frame",
    "frame_interval",
    "analyzed_snapshot_interval_ps",
    "trajectory_protocol",
    "entropy_included",
    "decomposition_included",
    "pb_scale_angstrom",
)

# Two-sided Student-t 95% critical values for 1..30 degrees of freedom.
_T_975 = (
    12.706,
    4.303,
    3.182,
    2.776,
    2.571,
    2.447,
    2.365,
    2.306,
    2.262,
    2.228,
    2.201,
    2.179,
    2.160,
    2.145,
    2.131,
    2.120,
    2.110,
    2.101,
    2.093,
    2.086,
    2.080,
    2.074,
    2.069,
    2.064,
    2.060,
    2.056,
    2.052,
    2.048,
    2.045,
    2.042,
)


def _failure(code: str, message: str, *, context: Optional[dict] = None) -> dict:
    return {
        "success": False,
        "code": code,
        "message": message,
        "errors": [message],
        "warnings": [],
        "context": context or {},
        "recoverable": True,
    }


def _student_t_critical_95(degrees_of_freedom: int) -> float:
    if degrees_of_freedom < 1:
        raise ValueError("degrees_of_freedom must be positive")
    if degrees_of_freedom <= len(_T_975):
        return _T_975[degrees_of_freedom - 1]
    # Cornish-Fisher expansion about the standard-normal 97.5% quantile.
    # Above 30 degrees of freedom this is accurate enough for the reported
    # precision and avoids adding SciPy as a runtime dependency.
    z = 1.959963984540054
    df = float(degrees_of_freedom)
    return (
        z
        + (z**3 + z) / (4 * df)
        + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
        + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3)
    )


def _sample_statistics(values: list[float]) -> dict[str, float | int]:
    if len(values) < 2:
        raise ValueError("at least two independent replicate values are required")
    mean = statistics.fmean(values)
    sample_sd = statistics.stdev(values)
    sem = sample_sd / math.sqrt(len(values))
    critical = _student_t_critical_95(len(values) - 1)
    half_width = critical * sem
    return {
        "n": len(values),
        "mean_kcal_mol": mean,
        "between_replicate_sample_sd_kcal_mol": sample_sd,
        "replicate_sem_kcal_mol": sem,
        "confidence_level": 0.95,
        "confidence_method": "student_t_between_replicate_means",
        "confidence_degrees_of_freedom": len(values) - 1,
        "confidence_critical_value": critical,
        "confidence_interval_low_kcal_mol": mean - half_width,
        "confidence_interval_high_kcal_mol": mean + half_width,
    }


def _protocol_signature(summary: dict[str, Any]) -> dict[str, Any]:
    method = summary.get("method")
    if not isinstance(method, dict):
        raise ValueError("summary.method must be an object")
    signature = {key: method.get(key) for key in _PROTOCOL_KEYS}
    runtime = method.get("runtime") or {}
    signature["runtime"] = {
        key: runtime.get(key)
        for key in ("mmpbsa_version", "ambertools_version", "ambertools_build")
    }
    return signature


def _topology_signature(summary: dict[str, Any]) -> dict[str, Any]:
    topology = summary.get("topology")
    if not isinstance(topology, dict):
        raise ValueError("summary.topology must be an object")
    topology_stats = topology.get("topology_stats") or {}
    signature: dict[str, Any] = {
        "complex_atom_count": topology.get("complex_atom_count"),
        "ligand_atom_count": topology.get("ligand_atom_count"),
        "topology_derivation": topology.get("topology_derivation"),
        "atom_parameter_sha256": (
            topology.get("topology_partition_validation") or {}
        ).get("atom_parameter_sha256"),
    }
    for subject in ("complex", "receptor", "ligand"):
        stats = topology_stats.get(subject) or {}
        charge = stats.get("net_charge_e")
        signature[subject] = {
            "atoms": stats.get("atoms"),
            "residues": stats.get("residues"),
            "net_charge_e": round(float(charge), 6) if charge is not None else None,
        }
    return signature


def _resolve_summary_path(job_dir: Path, node_id: str, node: dict[str, Any]) -> Path:
    artifacts = node.get("artifacts") or {}
    rel_path = artifacts.get("mmpbsa_summary")
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError("completed analyze node has no mmpbsa_summary artifact")
    node_dir = (job_dir / "nodes" / node_id).resolve()
    summary_path = (node_dir / rel_path).resolve()
    try:
        summary_path.relative_to(node_dir)
    except ValueError as exc:
        raise ValueError("mmpbsa_summary artifact escapes its node directory") from exc
    if not summary_path.is_file():
        raise FileNotFoundError(f"mmpbsa_summary not found at {summary_path}")
    return summary_path


def _load_replicate(job_id: str, job_dir: Path, node_id: str) -> dict[str, Any]:
    node_file = job_dir / "nodes" / node_id / "node.json"
    if not node_file.is_file():
        raise FileNotFoundError(f"node {job_id}:{node_id} does not exist")
    node = json.loads(node_file.read_text())
    if node.get("node_type") != "analyze" or node.get("status") != "completed":
        raise ValueError(f"{job_id}:{node_id} is not a completed analyze node")
    metadata = node.get("metadata") or {}
    if metadata.get("tool") != "analyze_mmpbsa":
        raise ValueError(f"{job_id}:{node_id} was not produced by analyze_mmpbsa")
    summary_path = _resolve_summary_path(job_dir, node_id, node)
    summary = json.loads(summary_path.read_text())
    if summary.get("analysis_type") != "mmpbsa":
        raise ValueError(f"{summary_path} is not an mmpbsa summary")
    metrics = summary.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError(f"{summary_path} has no metrics object")
    mean = metrics.get("delta_total_mean_kcal_mol")
    if isinstance(mean, bool) or not isinstance(mean, (int, float)):
        raise ValueError(f"{summary_path} has no numeric delta_total mean")
    schema_version = int(summary.get("schema_version", 1))
    naive_frame_sem = metrics.get("delta_total_naive_frame_sem_kcal_mol")
    if naive_frame_sem is None and schema_version == 1:
        naive_frame_sem = metrics.get("delta_total_sem_kcal_mol")
    source_trajectories = summary.get("source_trajectories")
    if (not isinstance(source_trajectories, list) or not source_trajectories
            or any(not isinstance(path, str) or not path.strip()
                   for path in source_trajectories)):
        raise ValueError(f"{summary_path} has no valid source trajectory provenance")
    return {
        "job_id": job_id,
        "job_dir": str(job_dir),
        "node_id": node_id,
        "summary_file": str(summary_path),
        "summary_schema_version": schema_version,
        "n_frames": int(summary.get("n_frames", 0)),
        "mean_kcal_mol": float(mean),
        "naive_frame_sem_kcal_mol": (
            float(naive_frame_sem) if naive_frame_sem is not None else None
        ),
        "source_trajectories": source_trajectories,
        "protocol": _protocol_signature(summary),
        "topology": _topology_signature(summary),
        "components": metrics.get("components") or {},
    }


def _discover_refs(jobs: list[dict[str, Any]]) -> tuple[list[str], Optional[dict]]:
    refs: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    for job in jobs:
        job_id = str(job.get("job_id") or "")
        job_dir = Path(str(job.get("abs_job_dir") or ""))
        progress_file = job_dir / "progress.json"
        if not progress_file.is_file():
            continue
        progress = json.loads(progress_file.read_text())
        matches: list[str] = []
        for node_id, entry in (progress.get("nodes") or {}).items():
            if entry.get("type") != "analyze" or entry.get("status") != "completed":
                continue
            node_file = job_dir / "nodes" / node_id / "node.json"
            if not node_file.is_file():
                continue
            node = json.loads(node_file.read_text())
            if (node.get("metadata") or {}).get("tool") == "analyze_mmpbsa":
                matches.append(node_id)
        if len(matches) == 1:
            refs.append(f"{job_id}:{matches[0]}")
        elif len(matches) > 1:
            ambiguous[job_id] = sorted(matches)
    if ambiguous:
        return [], _failure(
            code="mmpbsa_replicate_reference_invalid",
            message=(
                "Auto-discovery found multiple completed MM/PBSA nodes in one or "
                "more jobs; pass explicit replicate_refs."
            ),
            context={"ambiguous_nodes": ambiguous},
        )
    return refs, None


def _write_replicate_outputs(
    *,
    out_dir: Path,
    output_name: str,
    replicates: list[dict[str, Any]],
    protocol: dict[str, Any],
    topology: dict[str, Any],
) -> dict[str, Any]:
    values = [replicate["mean_kcal_mol"] for replicate in replicates]
    total_stats = _sample_statistics(values)
    common_components = set(replicates[0]["components"])
    for replicate in replicates[1:]:
        common_components.intersection_update(replicate["components"])
    component_stats: dict[str, dict[str, float | int]] = {}
    for component in sorted(common_components):
        component_values = [
            float(replicate["components"][component]["mean_kcal_mol"])
            for replicate in replicates
        ]
        component_stats[component] = _sample_statistics(component_values)

    method = str(protocol.get("solvation_method") or "gb")
    report = {
        "schema_version": 1,
        "analysis_type": "mmpbsa_replicate_ensemble",
        "interpretation": _endpoint_interpretation(method),
        "protocol": protocol,
        "topology_signature": topology,
        "n_replicates": len(replicates),
        "n_frames_total": sum(rep["n_frames"] for rep in replicates),
        "statistics": {
            "endpoint_score": total_stats,
            "components": component_stats,
        },
        "replicates": replicates,
        "limitations": [
            "Entropy is not included; the result is an entropy-free endpoint score, not an absolute binding free energy.",
            "The inferential SEM and confidence interval use independent-run means as the sampling unit.",
            "Independence still depends on how initial conditions and equilibration were generated.",
        ],
    }
    summary_file = out_dir / f"{output_name}.json"
    tmp_summary = summary_file.with_suffix(".json.tmp")
    tmp_summary.write_text(json.dumps(report, indent=2) + "\n")
    os.replace(tmp_summary, summary_file)

    csv_file = out_dir / f"{output_name}.csv"
    tmp_csv = csv_file.with_suffix(".csv.tmp")
    with tmp_csv.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "replicate",
                "job_id",
                "node_id",
                "n_frames",
                "endpoint_score_mean_kcal_mol",
                "naive_frame_sem_kcal_mol",
                "summary_file",
            ],
        )
        writer.writeheader()
        for index, replicate in enumerate(replicates, start=1):
            writer.writerow(
                {
                    "replicate": index,
                    "job_id": replicate["job_id"],
                    "node_id": replicate["node_id"],
                    "n_frames": replicate["n_frames"],
                    "endpoint_score_mean_kcal_mol": replicate["mean_kcal_mol"],
                    "naive_frame_sem_kcal_mol": replicate[
                        "naive_frame_sem_kcal_mol"
                    ],
                    "summary_file": replicate["summary_file"],
                }
            )
    os.replace(tmp_csv, csv_file)

    plot_file = out_dir / f"{output_name}.png"
    mpl_config = ensure_directory(out_dir / ".mplconfig")
    os.environ.setdefault("MPLCONFIGDIR", str(mpl_config))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    x_values = list(range(1, len(values) + 1))
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    ax.scatter(x_values, values, color="#4c78a8", s=48, label="replicate mean")
    ax.axhline(total_stats["mean_kcal_mol"], color="#d62728", label="ensemble mean")
    ax.axhspan(
        total_stats["confidence_interval_low_kcal_mol"],
        total_stats["confidence_interval_high_kcal_mol"],
        color="#d62728",
        alpha=0.14,
        label="95% t confidence interval",
    )
    ax.set_xticks(x_values)
    ax.set_xticklabels(
        [f"{rep['job_id']}:{rep['node_id']}" for rep in replicates],
        rotation=25,
        ha="right",
    )
    ax.set_xlabel("Independent replicate")
    ax.set_ylabel("Entropy-free endpoint score (kcal/mol)")
    ax.set_title("MM/PB(GB)SA replicate ensemble")
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(plot_file, dpi=180)
    plt.close(fig)
    return {
        "report": report,
        "summary_file": summary_file,
        "replicate_csv": csv_file,
        "replicate_plot": plot_file,
    }


@tool_parameter_examples(
    replicate_refs=[["rep_01:analyze_001", "rep_02:analyze_001"]],
)
def aggregate_mmpbsa_replicates(
    study_dir: str,
    replicate_refs: Optional[list[str]] = None,
    output_name: str = "mmpbsa_replicate_ensemble",
) -> dict[str, Any]:
    """Aggregate independent per-run MM/PB(GB)SA summaries at study level.

    Each reference is ``job_id:analyze_node_id``. When references are omitted,
    the tool auto-discovers exactly one completed ``analyze_mmpbsa`` node per
    registered study job. The inferential SEM uses replicate means, never
    individual MD frames.
    """
    if not output_name or Path(output_name).name != output_name:
        return _failure(
            code="mmpbsa_replicate_reference_invalid",
            message="output_name must be a non-empty filename stem.",
        )
    listed = list_study_jobs(study_dir, include_progress=False)
    if not listed.get("success"):
        return _failure(
            code="mmpbsa_replicate_reference_invalid",
            message="Could not read the study job registry.",
            context={"errors": listed.get("errors", [])},
        )
    jobs = list(listed.get("jobs") or [])
    jobs_by_id = {str(job.get("job_id")): job for job in jobs if job.get("job_id")}
    refs = list(replicate_refs or [])
    if not refs:
        try:
            refs, discovery_error = _discover_refs(jobs)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _failure(
                code="mmpbsa_replicate_summary_invalid",
                message=f"Could not inspect study replicate nodes: {exc}",
            )
        if discovery_error:
            return discovery_error
    if len(refs) < 2:
        return _failure(
            code="mmpbsa_replicates_insufficient",
            message="At least two independent completed MM/PBSA replicate nodes are required.",
            context={"replicate_refs": refs},
        )
    if len(set(refs)) != len(refs):
        return _failure(
            code="mmpbsa_replicate_duplicate",
            message="replicate_refs contains a duplicate job_id:node_id reference.",
        )

    replicates: list[dict[str, Any]] = []
    try:
        for ref in refs:
            if not isinstance(ref, str) or ref.count(":") != 1:
                raise ValueError(f"invalid replicate reference {ref!r}")
            job_id, node_id = ref.split(":", 1)
            job = jobs_by_id.get(job_id)
            if job is None:
                raise ValueError(f"job_id {job_id!r} is not registered in the study")
            job_dir = Path(str(job.get("abs_job_dir"))).resolve()
            replicates.append(_load_replicate(job_id, job_dir, node_id))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return _failure(
            code="mmpbsa_replicate_summary_invalid",
            message=str(exc),
        )

    seen_trajectories: dict[Path, str] = {}
    for rep in replicates:
        ref = f"{rep['job_id']}:{rep['node_id']}"
        paths = set()
        for source in rep["source_trajectories"]:
            path = Path(source).expanduser()
            if not path.is_absolute():
                path = Path(rep["job_dir"]) / path
            paths.add(path.resolve())
        overlap = paths & seen_trajectories.keys()
        if overlap:
            return _failure(
                code="mmpbsa_replicate_duplicate",
                message="Replicate summaries share source trajectories; overlapping runs are not independent replicas.",
                context={
                    "replicate_ref": ref,
                    "overlapping_replicate_refs": sorted({seen_trajectories[p] for p in overlap}),
                    "shared_trajectories": sorted(str(p) for p in overlap),
                },
            )
        seen_trajectories.update({path: ref for path in paths})
    protocol = replicates[0]["protocol"]
    topology = replicates[0]["topology"]
    protocol_mismatches = [
        f"{rep['job_id']}:{rep['node_id']}"
        for rep in replicates[1:]
        if rep["protocol"] != protocol
    ]
    topology_mismatches = [
        f"{rep['job_id']}:{rep['node_id']}"
        for rep in replicates[1:]
        if rep["topology"] != topology
    ]
    if protocol_mismatches or topology_mismatches:
        return _failure(
            code="mmpbsa_replicate_method_mismatch",
            message="Replicate protocol or topology signatures do not match.",
            context={
                "protocol_mismatches": protocol_mismatches,
                "topology_mismatches": topology_mismatches,
            },
        )

    study_path = Path(str(listed["study_dir"])).resolve()
    out_dir = ensure_directory(study_path / "evidence" / "mmpbsa")
    try:
        written = _write_replicate_outputs(
            out_dir=out_dir,
            output_name=output_name,
            replicates=replicates,
            protocol=protocol,
            topology=topology,
        )
    except (OSError, ValueError, KeyError) as exc:
        logger.error("aggregate_mmpbsa_replicates failed: %s", exc)
        return _failure(
            code="mmpbsa_replicate_summary_invalid",
            message=f"Could not aggregate replicate summaries: {exc}",
        )
    warnings = []
    if any(rep["summary_schema_version"] == 1 for rep in replicates):
        warnings.append(
            "One or more legacy schema-v1 summaries were accepted; their old SEM field was treated only as naive frame SEM."
        )
    endpoint_stats = written["report"]["statistics"]["endpoint_score"]
    return {
        "success": True,
        "code": "ok",
        "analysis_type": "mmpbsa_replicate_ensemble",
        "n_replicates": len(replicates),
        "endpoint_score_mean_kcal_mol": endpoint_stats["mean_kcal_mol"],
        "between_replicate_sample_sd_kcal_mol": endpoint_stats[
            "between_replicate_sample_sd_kcal_mol"
        ],
        "replicate_sem_kcal_mol": endpoint_stats["replicate_sem_kcal_mol"],
        "confidence_interval_95_kcal_mol": [
            endpoint_stats["confidence_interval_low_kcal_mol"],
            endpoint_stats["confidence_interval_high_kcal_mol"],
        ],
        "interpretation": written["report"]["interpretation"],
        "summary_file": str(written["summary_file"]),
        "replicate_csv": str(written["replicate_csv"]),
        "replicate_plot": str(written["replicate_plot"]),
        "replicate_refs": refs,
        "warnings": warnings,
        "errors": [],
    }
