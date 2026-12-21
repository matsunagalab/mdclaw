# MM/PB(GB)SA Replicate Aggregation

Use `aggregate_mmpbsa_replicates` after at least two independent runs have
completed their own `analyze_mmpbsa` analyses. This is study-level aggregation,
not a cross-job DAG node.

## Select comparable runs

Use the same backend/version, GB/PB model, radii, salt, dielectrics, partner,
frame-selection policy, and compatible topology/charge signatures.
Independence requires independently generated initial conditions and adequate
equilibration, not different frame ranges from one trajectory.

Select full-calculation nodes, not pilots. Do not mix different ligands or
dielectric branches as replicas. The tool rejects overlapping source paths
and protocol/topology mismatches; distinct paths alone do not prove independence.

## Aggregate

Use registered job IDs, not directory paths, and one reference per run.

```bash
mdclaw --list-json aggregate_mmpbsa_replicates
mdclaw aggregate_mmpbsa_replicates --study-dir <study_dir> \
  --replicate-refs <job_id_1>:<full_node_1> <job_id_2>:<full_node_2>
```

Omit `--replicate-refs` only when auto-discovery finds exactly one completed
MMPBSA node per registered job. Pilot plus full nodes require explicit refs.
On mismatch, correct the selected set or recompute the incompatible analysis;
do not bypass the check.

## Report uncertainty

Treat each run mean as one observation. Report every run mean, run count,
ensemble mean, between-run sample SD, SEM, and Student-t 95% confidence interval.
Never pool frames or replace between-run uncertainty with a frame-based SEM.
Report any weakness in independence and use [reporting](mmpbsa-reporting.md)
for component interpretation and limitations.
