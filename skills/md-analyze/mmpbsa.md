# MM/PBSA and MM/GBSA

Use `analyze_mmpbsa` for a single-trajectory, entropy-free endpoint score.
Select complete residues of one noncovalent ligand or macromolecular partner.
Entropy, per-residue decomposition, and multi-trajectory calculations are not
supported; do not substitute this tool when those outputs are required.

## Confirm the calculation

After `inspect_job`, select a completed `prod` parent and scope: `segment`
or `production_chain`. Parent the analysis directly on it; do not use concat.

Check `mdclaw --list-json analyze_mmpbsa` and resolve:

- partner selection on the production `topology.pdb`;
- GB/PB, model/radii, salt, and dielectrics: honor the study/user settings;
  otherwise record the tool defaults, not an assumed inheritance from MD;
- frame range and stride from the requested physical interval and production
  cadence; if cadence is unknown, report it rather than guessing.

Frames are 1-based; `--frame-interval` is a stride (20 ps requested / 10 ps saved = 2).

When changing model/radii, using chain selection, or planning PB/dielectric branches,
read [calculation options](mmpbsa-options.md).

## Check one frame

Create a dedicated pilot. Substitute the agreed choices below; the example
uses GB, so use `--solvation-method pb` when PB is requested.

```bash
mdclaw create_node --job-dir <job_dir> --node-type analyze \
  --parent-node-ids <prod_node_id> --label "MMPBSA one-frame check" \
  --conditions '{"analysis_data_scope":"<scope>"}'

mdclaw explain_node --job-dir <job_dir> --node-id <pilot_node_id>

mdclaw --job-dir <job_dir> --node-id <pilot_node_id> analyze_mmpbsa \
  --ligand-selection "<selection>" --solvation-method gb --gb-model <model> \
  --salt-concentration-molar <salt_M> \
  --internal-dielectric <eps_in> --external-dielectric <eps_out> \
  --start-frame <pilot_frame> --end-frame <pilot_frame> \
  --output-name mmpbsa_pilot
```

Before a full run, confirm:

- `complex.pdb`, `receptor.pdb`, and `ligand.pdb` contain the intended atoms;
- endpoint complex has no explicit water/ions and charges match the intended state;
- topology/parameter checks pass and the generated input matches the protocol.

On failure, follow the returned `code`/`next_action`; never bypass a blocking
check or overwrite a completed/failed node. See the shared [run loop](../common/run-loop.md).

## Run and report

Create a new sibling analysis from the same `prod`, then explain and run it
with the validated settings and full selected frame range/stride. Do not reuse
the pilot. This wrapper runs serial `MMPBSA.py`, not MPI.

For independent runs, analyze each separately and follow
[replicate aggregation](mmpbsa-replicates.md).
For every result, follow [interpretation and reporting](mmpbsa-reporting.md):
report components, sampling, uncertainty, conditions, warnings, and limitations.
