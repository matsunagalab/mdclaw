# MM/PB(GB)SA Interpretation and Reporting

Call the output an **entropy-free endpoint score**, not an absolute binding
free energy or a dissociation constant. More negative scores are conventionally
more favorable within a matched protocol; do not assume different protocols
share a scale or that a ranking is reliable without validation.

Single-trajectory calculations evaluate partners in their bound conformations,
not unbound-state reorganization. State this limitation, especially when large
binding-induced changes matter.

## Explain the components

Do not conclude from `DELTA TOTAL` alone. Explain favorable interactions and
opposing solvation terms, including cancellation between large uncertain terms.
If a term is missing, say so rather than infer it from the total.

| Term | Meaning |
|---|---|
| `VDWAALS` | van der Waals interaction |
| `EEL` | Gas-phase electrostatics |
| `EGB` / `EPB` | Polar implicit solvation |
| `ESURF` / PB nonpolar term | Nonpolar solvation |
| `DELTA G gas` | Combined molecular-mechanics term |
| `DELTA G solv` | Combined implicit-solvation term |
| `DELTA TOTAL` | Endpoint total without the omitted entropy term |

Residue decomposition from another validated workflow is qualitative:
polar solvation is not uniquely pairwise decomposable.

## Check sampling and uncertainty

Inspect cumulative means and autocorrelation; a plateau alone is not proof of
convergence. For one trajectory, frame SD and `naive_frame_sem` are diagnostics,
not independent-run uncertainty. For multiple runs, use
[replicate aggregation](mmpbsa-replicates.md). Report effective sampling
diagnostics without treating time-correlated frames as independent replicas.

## Include in the report

- System/partner definitions, selected nodes and lineage, and STP.
- GB/PB, model/`igb`, radii, salt, dielectrics, PB scale where applicable.
- AmberTools/MMPBSA.py versions, runtime, and generated-input provenance.
- Topology/charge/solvent-stripping checks and any warnings or guardrail findings.
- Frame range/count/stride and physical spacing; flag unresolved cadence.
- Component means, cumulative-mean/autocorrelation findings, and uncertainty.
- Per-run means and between-run statistics when independent runs exist.
- Entropy omission, chemical comparability, and sampling/model limitations.
- For charged partners, whether dielectric sensitivity was tested and its effect.

Label weakly sampled or single-run conclusions as exploratory. Do not turn a
single chemical example or a small difference between large uncertain terms
into a general ranking or affinity claim.
