# MM/PB(GB)SA Calculation Options

Read when choosing a model/radii pair, selecting a protein partner, or planning
PB or dielectric sensitivity. Use the installed AmberTools manual for that
version; Miller et al. (JCTC 2012, 8, 3314--3321) is methodological background,
not the current parameter manual.

## Models and radii

Honor the study's model; otherwise retain and report the tool default.
Start with GB for a protocol check unless PB was requested.
The tool enforces these pairs; do not bypass a mismatch:

| GB model | Amber `igb` | Radii |
|---|---:|---|
| HCT | 1 | mbondi |
| OBC1 | 2 | mbondi2 |
| OBC2 | 5 | mbondi2 |
| GBn | 7 | bondi |
| GBn2 | 8 | mbondi3 |

For PB, use `--solvation-method pb`. If comparing GB and PB, use separate
nodes with the same selection and sampling policy; record PB scale and other
settings. PB is not automatically more accurate.

## Protein partner selection

MDTraj `chainid` is a zero-based chain index, not a PDB chain letter.
Resolve it on the canonical `topology.pdb` used by production, before solvent
stripping. The tool preserves selected atoms through stripping; verify the
endpoint PDBs in the pilot. Do not silently replace a requested selection.

## Charged partners

Recommend otherwise identical internal-dielectric calculations at 1, 2, and 4;
run them only within the authorized study scope. Compare all branches, not only
the most favorable one, and report whether the conclusion changes.
