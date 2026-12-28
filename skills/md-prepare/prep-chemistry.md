# Prep Chemistry

Chemistry decisions taken during `prepare_complex`. Read the sections that
apply. Every protein preparation needs a protonation baseline; the rest are
conditional.

## Site-specific protonation

If the user names specific residue protonation states, pass them explicitly
through `protonation_states`; do not leave them as a free-text note, e.g.
`{"A:57": "HIP", "A:25": "ASH"}` or a list of `{chain, resnum, state}` records.
Supported Amber variants: ASP/ASH, GLU/GLH, HID/HIE/HIP, LYS/LYN, CYS/CYX/CYM.
The selected standard or pH-aware baseline is otherwise handled by
`clean_protein`; explicit site states are overlaid after it.

This is for a handful of named sites. If what the user wants is every side
chain in its standard state, do not enumerate them here - see "Standard states
versus predicted ones" below.

## Disulfide bonds

`prepare_complex` detects disulfides from the geometry and forms them, which is
what a deposit that declares them wants. Two things are worth knowing because
neither is visible in the output until it is too late to change cheaply.

The detection is on by default. A pair of cysteines within bonding distance
becomes a bond and the residues are renamed CYX, whether or not anyone asked.
The set that was formed is reported after the fact, in the prep node's
`disulfide_pairs`; there is no preflight that tells you first, so when the
cysteine chemistry matters, decide before running rather than after.

Every pair, detected or declared, carries a `geometry`: `bonded` (SG-SG within
1.8-2.3 A), `overlap` (shorter -- the deposit put the two sulfurs on top of
each other, as 9OQ1 does at 1.30 and 1.47 A) or `not_formed` (longer). Only
`not_formed` after a MODELLER repair is an error (`modeller_disulfide_not_formed`):
the bond was never made. A declared pair whose two sulfurs the deposit itself
places beyond bonding distance is refused before the node begins
(`declared_disulfide_unbonded_in_source`, node still pending): preparation keeps
observed atoms where the deposit put them, so drop the pair and let detection
decide. `overlap` is a warning with code `disulfide_sg_overlap`
on both routes: the bond is formed, and the harmonic S-S term relaxes it at
minimization. A declared list is also measured on the input before anything is
rebuilt (`declared_disulfide_input_geometry`), so a short pair after the repair
can be read against what the deposit itself says.

Suppression exists and is explicit: name each pair to keep reduced with
`"form_bond": false`.

| what you want | how |
|---|---|
| the detected set | pass nothing |
| one bond reduced | list the pairs, the reduced one with `"form_bond": false` |
| none, on a structure without bonded disulfides | `--disulfide-pairs '[]'` |

Leaving a bonded pair out of the list is not a way to reduce it: a declared
list (including `'[]'`) that omits a disulfide the deposit shows is refused
with `detected_disulfides_suppressed`, node still pending, and `next_action`
spells the three ways on (omit the option, add the pairs, or name them with
`form_bond` false). The prep and the topology also refuse a deposit disulfide
left unformed (`detected_disulfide_not_formed`, `unbonded_disulfide_geometry`);
metal-ligating cysteines are not disulfides.

Each declared pair is `{"cys1": {"chain": "A", "resnum": 6}, "cys2": {"chain":
"A", "resnum": 127}}`, with `icode` and `form_bond` optional. `chain` is the
**author** chain id (`author_chain` in inspection, the id the detected pairs
use), even for mmCIF input where `--select-chains` takes the label id; an
unstated `icode` means the residue without one. The list is checked for that
shape before the node is touched: a malformed entry returns
`invalid_disulfide_pairs` naming the entry (`disulfide_pairs[2].cys1.resnum`).
After the split, a site the selection cannot hold (a label chain id, a residue
that is not a cysteine, a chain that was not selected) returns
`disulfide_site_not_selected` naming the author id to use. In both cases the
node stays pending, so correct the list and run the same node again.

Reach for suppression when the request asks for reduced cysteines, or names a
reference state that has no disulfide. Do not reach for it to make a downstream
step succeed - a disulfide that the deposit's geometry supports is part of the
system, and removing it changes what is being simulated. "Neutral cysteine" on
its own is not an instruction to break a bond: a disulfide-bonded CYX is
neutral, and so is a free CYS.

### A disulfide inside a rebuilt gap

Detection reads the structure as deposited, so a disulfide whose cysteines are
*unresolved* is not found: there is no SSBOND record for it and no distance to
measure. If those residues are later rebuilt, the bond does not appear on its
own, and the two systems you are comparing can end up differing by a disulfide
that has nothing to do with the variable under study.

Measured on TAS1R2-TAS1R3: 9UTC resolves CYS363-CYS366 on chain A at 2.04 A,
while 9UT9 leaves 341-367 unresolved. Detection found 17 bonds in one and 16 in
the other, and the apo cysteines came out of the rebuild 11.65 A apart.

When one structure in a comparison resolves a disulfide the other does not,
pass the full set explicitly to **both** with `--disulfide-pairs`, taking the
better-resolved deposit as the reference. MODELLER is told about the bonds and
builds the loop with them restrained, so the geometry is right at the point the
bond is formed. Declaring the bond without that only hands minimisation a bond
stretched several angstroms past equilibrium.

## Fixed states versus predicted ones

`prepare_complex` has two protonation methods and `--ph` belongs to only one:

- `--protonation-method propka` (the default) runs pdb2pqr with propka, which
  predicts each titratable side chain's charge state from its local
  environment at `--ph`. At pH 7 it still returns ASH, GLH, LYN or HIP for
  some residues: measured over 39 campaign attempts that passed `--ph` alone,
  it moved a residue off the fixed state in about one attempt in ten.
- `--protonation-method no-prediction` skips the prediction and keeps the
  force field's fixed states: Asp-, Glu-, Lys+, Arg+, His and Cys neutral (the
  His tautomer, HID or HIE, is still chosen from hydrogen bonding). `--ph` is
  ignored in this mode.

When the request asks for standard or fixed states - "charged aspartate,
glutamate, lysine and arginine, neutral histidine and cysteine" is the usual
phrasing - pass `--protonation-method no-prediction`. `--ph 7.0` is not a
substitute: it only changes the pH propka predicts at. Do not try to reach
the fixed states by listing every residue propka moved in
`--protonation-states` either: that is one override per residue, each
addressed by a chain ID whose space is easy to get wrong, and each a chance
to fail the whole prep. (`standard` is the old name of `no-prediction` and is
still accepted with a deprecation warning.)

The prep receipt says which method ran and names the residues left off the
fixed state, e.g. `protonation propka pH 7.4 (2 non-fixed: HIP56, GLH303)`;
read it before moving on when the request constrains protonation.

Input protonation names are a separate choice. By default they do not override
the selected baseline, so `no-prediction` really means all-fixed. Add
`--preserve-input-protonation` only when deposited ASH/GLH/LYN or histidine
variants are part of the requested chemical state. This switch never controls
CYX disulfides or the states of metal-bound Cys and His: those come from the
disulfide and metal coordination contracts and remain structural chemistry in
either mode.

### Residues that bind a metal

Pass nothing. For Zn, Fe, Cu, Ni, Co, Mn, Cd and the other transition metals it
detects, `prepare_complex` makes a bound Cys a thiolate (CYM), puts a bound
His's proton on the nitrogen that does not bind (NE2 bound: HID; ND1 bound:
HIE), and keeps bound side chains where the input has them. The result lists
them in `metal_protonation_applied`. Keep the metal's chain in the selection.

- A warning `Metal-bound histidine left to the protonation method` means the
  input does not show which nitrogen binds. Look at the structure and name the
  state with `--protonation-states`.
- A warning `Metal-bound crystal water removed` names a water on the metal. If
  the question concerns an active site, prepare with `--keep-metal-waters`; all
  other crystal water is still removed. Add `--metal-water-state hydroxide` only
  when the user or the literature says the site holds a hydroxide: that choice
  also needs the ZAFF zinc model at the topology step.
- `metal_ligand_protonation_conflict`: your requested state puts a proton on the
  bound nitrogen. Drop that residue and run the same node again.

`--protonation-states` still wins where it is given, so the two combine: ask
for fixed states, then name the handful of sites that genuinely differ.

## Terminal caps

If the user requests terminal caps, use `--n-terminal-cap ACE` and/or
`--c-terminal-cap NME`; `--cap-termini` is only the shorthand for both. Each
side is independent - a C-terminal cap alone is fine. Do not cap when nothing
asks for it: a database reference with charged termini counts ACE/NME as two
extra residues and fails the residue-count and composition checks
(095_soluble_1ard, campaign v2). A cap on the polymer's own end (nothing of the
entity sequence beyond it) is refused with `terminal_cap_on_native_terminus`,
node still pending; a terminus a residue range cuts inside the sequence may be
capped, but only when caps are asked for -- cutting a range is no request for
caps (test-v6-cli lost 8 attempts to an ACE nobody asked for).

A deposit can arrive already capped. ACE and NME count as protein, so a cap
that came in with the structure is kept and counted as a residue, which changes
the residue count the system is compared against. `prepare_complex` reports the
caps it found on the input, and warns when it keeps them. Pass
`--strip-input-caps` to simulate the chain uncapped. Keep them when the deposit
means them, which is the usual case; strip them when the target system is the
free terminus.
Cap-residue hydrogen completion is tool-owned in `prepare_complex`. When the
user specifies a non-default protein force field for the eventual topology, pass
the same value as `--terminal-cap-forcefield`; otherwise the ff19SB default
applies.

## DNA / RNA hydrogen rebuild

For standard DNA/RNA, `prepare_complex` treats them as nucleic polymers (not
ligands) and rebuilds nucleic hydrogens with OpenMM Modeller using the current
DNA.OL15 / RNA.OL3 libraries before topology. No extra flags are needed.

## Isotopes (deuterium) and isotope-preserving MD

Experimental isotope atoms such as deuterium are excluded by `prepare_complex`
across split components from the default classical MD path, then standard
hydrogens are rebuilt. Copy the tool-written `component_disposition.json` rather
than hand-writing it. If the user explicitly asks for isotope-preserving MD,
treat it as unsupported for now and stop with a structured explanation instead
of silently converting D to H.

## Glycoproteins

Prep preserves glycan provenance and linkages. Amber/GLYCAM conversion,
bond-plan application, and glycan-only hydrogen completion are topology
normalization artifacts written by `build_amber_system`, not by prep.

## Large assemblies and chain identity

For biological assemblies or systems with many chains, do not treat the
one-character PDB chain ID in `merged_pdb` as canonical identity. Read
`chain_identity_map.json` and use `component_id`, source label/auth IDs,
topology chain index, and atom/residue ranges to identify components. To request
a biological assembly, use `fetch_structure --assembly-ids <id...>` or
`--assembly-mode preferred|all`, then select the intended source candidate
during `prepare_complex` (see `skills/md-prepare/acquisition.md`).
