# Tool Reference

This file is the developer-maintained index of MDClaw tool packages. Each tool
is a `mdclaw/<name>/` package whose `__init__.py` assembles the public `TOOLS`
dict from responsibility-scoped submodules. When adding or changing a tool
signature, update the relevant section here and the matching skill examples.

## `research/`

- `fetch_structure(...)`: preferred structure acquisition entry point for PDB,
  AlphaFold, and local files. In node mode it records `source_bundle.json`.
  Both `.cif` and `.mmcif` identify local mmCIF files. Model selection keeps
  water sites separated by PDB TER records or mmCIF `label_asym_id` even
  when their author identifiers match.
  For PDB/local PDB or mmCIF sources, explicit `assembly_ids` or
  `assembly_mode` requests generate Gemmi biological assembly candidates.
  Completion also records `chain_ranges` (the `inspect_molecules` summary of
  the primary candidate: per polymer chain first/last residue, count, gaps,
  insertion codes) on the result and in the node metadata, and the `next`
  block of a completed source carries it with an `inspect_command` ahead of
  the prep (015_antibody_1ahw r1 of campaign v4 parsed the file itself).
- `get_structure_info(...)`: PDB entry metadata.
- `register_local_structure(...)`: copy or symlink a local source structure.
- `list_source_candidates(...)`: list normalized source-bundle candidates,
  including IDs, ranks, files, origin metadata, and candidate metrics.
  `node_id` is optional: `--job-dir` alone lists the job's source node
  (`node_id_required` with the candidates when the job has none or several).
- `inspect_molecules(...)`: chain, nucleic acid, glycan, ligand, ion, and PTM
  inspection. `--job-dir` without `--node-id` inspects the job's source node
  (same `node_id_required` refusal). In node mode, defaults to the primary source candidate and accepts
  the same source candidate selectors as prep. Writes `inspection.json` and
  emits an event without changing node status. `chain_ranges` (one line per
  polymer chain: `first`, `last`, `count`, `span`, `gaps` in the author
  numbering, `missing_count`, `insertion_codes`; `compact_numbering` in
  `mdclaw/structure/residue_range.py`) is protected from `--output brief`,
  where the full `chains` list of a multi-chain entry is cut.
- `detect_ptm_sites(...)`: internal helper (not a registered CLI tool)
  that scans a PDB/CIF for SEP/TPO/PTR sites. Used by `prepare_complex`; not
  in any server `TOOLS` dict, so it is not callable as `mdclaw detect_ptm_sites`.
- `search_structures(...)`, `search_proteins(...)`, `get_protein_info(...)`:
  external database helpers.

## `structure/`

- `prepare_complex(...)`: full structure preparation pipeline. In node mode it
  resolves the source bundle from the `source` ancestor, selects one normalized
  candidate via `source_structure_id` / `source_candidate_id` /
  `source_model_index` when needed, and records `source_selection.json`.
  Inspection and prep accept the same PDB (`.pdb`, `.ent`) and mmCIF
  (`.cif`, `.mmcif`) inputs. Metal-site protonation and disulfide checks
  use the same reader. `--keep-waters metal-site` (default) keeps a deposited
  water when its O is within 3.2 Å of a retained bare ion of charge +2 or
  higher, regardless of chain. `all` also keeps waters associated with the
  selected components.
  `none` disables retention. Use this option instead of adding `water` to
  `--include-types`. For each water, prep excludes zero occupancy and checks
  oxygen positions against the requested mode and for clashes. Among
  eligible positions it prefers higher occupancy, then lower isotropic B
  factor, then the first altloc label in lexical order. Prep uses deposited
  mmCIF values before rounding. A missing occupancy ranks below any positive
  one and a missing B factor loses to a measured one at equal occupancy.
  Unknown values remain null in the water record. Model selection, coordinate
  overrides and assembly expansion preserve missing and full-precision values.
  For PDB output, keep the `REMARK 999 MDCLAW Q` lines with the atom records.
  These preserve measurements that exceed the field precision. Removing them
  leaves the rounded values. Blank or unreadable PDB measurements are unknown.
  When waters overlap,
  a metal contact takes priority. Only accepted positions exclude other
  waters. If the preferences form a cycle, prep breaks the tie within
  that group and rechecks the remaining candidates. Two water oxygens
  exactly 2.200 Å apart pass the overlap check.
  Both partners use the same PDB coordinate conversion (0.001 Å), including
  ties at the 3.200 Å cutoff. Waters without an mmCIF author number retain
  a null `resnum` and a zero-based `source_water_index`. When sites share
  an author identifier, prep preserves PDB TER boundaries and mmCIF
  `label_asym_id` and also records the index to distinguish the sites.
  Inspection and splitting resolve these partitions before grouping by
  author chain. This preserves peptide bonds and keeps protonation assignments
  on the coordinating copy even when two assembly copies share a chain name.
  Use a full chain label for overrides. Prep resolves names against all
  source components before checking the selected copies and build windows.
  An excluded or ambiguous target returns `invalid_protonation_state` while
  the node is pending. Each disulfide endpoint is checked on its own copy.
  Metal-assigned CYM records retain their automatic origin and merged
  chain. Phosphorylation from detected sites follows each selected copy
  and insertion code independently. Child `ptm_residues` records retain
  nonempty insertion codes for restored and newly phosphorylated sites.
  When separate ions or ligands share an author ID, each
  copy gets a distinct file and an `@<chain_id>` suffix on its inspection
  ID. Use the full ID to select or exclude that copy. Ligand member IDs
  retain this distinction when covalently bonded residues are grouped.
  Splitting, metal-site protonation and water clash checks choose the
  same metal position by occupancy, B factor and altloc label. The
  comparison uses the deposited precision and the same missing-value
  ordering as water selection, including precision records on two-character
  PDB chains. Ion aliases at one alternate site compete as a single group
  before splitting, counting counterions or loading a topology. Select one
  species if the retained alternatives disagree on element or charge.
  Independent TER or mmCIF label partitions can reuse author numbering.
  Within a PDB model and TER interval, a site uses the full chain ID,
  residue number and insertion code even if its records are interleaved.
  A blank oxygen altloc or a repeated label starts a new water site.
  Preparation and box loading partition the oxygens in input order,
  including interleaved water aliases. Each assembly copy and explicit
  PDB override preserves the deposit order for this decision. For repeated
  or alternate sites the loader checks the labels and geometry of H/D
  atoms against their oxygens. Keep a molecule in one periodic image and
  give independent waters distinct IDs if the assignment is ambiguous.
  The loader recognizes equivalent hydrogen names such as `1H` and `H1`.
  Intervening records from another chain do not change water membership.
  For input with extended PDB chain IDs, topology builders reserve the
  existing one-character IDs and record the translation of longer IDs in
  `parameters.pdb_chain_map` and topology metadata. If the mapping cannot
  be reversed, the tool refuses the build. Keep this mapping with the PDB.
  The disulfide check considers only retained metal positions when checking
  for a bridge between sulfurs. Detected bonds and thiolate assignments
  follow the protein label, residue number and insertion code through the
  merge. When an author-only SSBOND record matches multiple copies, prep
  uses their measured sulfur positions. A missing sulfur and an ambiguous
  author ID alone cannot identify the bonded copy. For a declared pair,
  keep the author `chain` and set `source_label_asym_id` on each ambiguous
  endpoint, for example `{"chain":"A","resnum":5,"source_label_asym_id":"Axp_2"}`.
  This also applies to pairs explicitly kept reduced.
  A recognized four-column PDB water name such as TIP3 keeps its fourth
  character in the residue name and the following column as the chain ID.
  Prep preserves the formal charge of each retained ion through splitting
  and merging. An explicit zero remains distinct from a missing charge,
  including when selecting a model or making symmetry copies in a biological
  assembly. Each copy also retains its water residue name and chain assignment.
  When converting an assembly, distinct TER partitions receive distinct
  mmCIF labels. PDB output inserts a TER where two label chains reuse the
  same author residue identity. This keeps separate water sites from
  competing as alternate locations.
  Use mmCIF output for four-column water names on two-character chains.
  Before water selection, the ion name, element and any declared charge must
  agree. Inspection and splitting resolve aliases such as MG2 and ZN2
  with the same ion catalog as the builders after checking that the
  residue represents a single atom. The same declaration checks apply
  to `--structure-file` coordinate overrides, water boxes and direct
  membrane inputs. Direct solvation and topology calls also recognize a single digit
  in the PDB charge field, including an explicit zero. A malformed field
  on a selected ion survives model and assembly conversion as an invalid
  declaration. Prep checks the original mmCIF integer before conversion
  to Gemmi's signed byte and the single-digit PDB charge field. This
  prevents an out-of-range value such as 258 from becoming +2.
  Repeated records for the same ion name at one site need distinct
  nonblank altloc labels, even when an alias such as MG2 lacks element
  and charge fields. Different unlabelled residue names remain independent.
  Single-atom aliases such as LI1 and SOD use the same 1.5 Å water clash
  distance as their canonical ions. Charged aliases with an unresolved
  element also fail validation. A conflict leaves
  the node pending with
  `unsupported_ion_for_water_model`. Check the source oxidation state
  before choosing a matching template name.
  Prep excludes waters with no occupied position (`zero_occupancy`), adds
  two H atoms per retained O and appends WAT residues to the prepared PDB.
  `crystal_waters.json` records author and merged IDs, oxygen positions,
  altloc, occupancy, B factor, exclusions and reasons. For a metal contact,
  `metal.source_unique_id` identifies the ion in `chain_identity_map.json`
  even when multiple sites share an author number. Results and metadata
  show up to 50 per list. Keep the PDB and its record together. Direct
  `prepare_complex` calls write the record beside each `merge[_N]/merged.pdb`.
  Direct mutations and phosphorylation use a fresh PDB name (`_2`,
  `_3`, ...) on reuse so earlier `<stem>.crystal_waters.json` files remain
  paired with their own outputs. Derived prep records include the output
  basename and SHA-256 so a copied artifact pair works without `node.json`.
  Use the returned `output_path`. In node
  mode a conflicting `--pdb-file` returns `input_resolution_blocked`.
  Omit it to use the parent prep. An incomplete or mismatched record returns
  `crystal_water_record_invalid` and leaves the node pending.
  Mutations, phosphorylation and modXNA carry the record forward and drop
  overlapping waters. Fragment and ligand extraction report removal of all
  parent waters. Implicit, vacuum, membrane and FEP/ABFE plans default to
  `none`. If a job has no cached solvent regime, prep reads it from the
  linked plan. This also covers jobs created with `add_study_job`.
  An explicit request for retention on these routes leaves prep
  pending with `crystal_waters_route_unsupported`. Recovery checks the study
  route and both fixed prep conditions together. Omitted `--solvent-type`
  inherits an implicit or vacuum study regime and otherwise defaults to
  explicit. Requesting explicit prep for an implicit or vacuum plan leaves
  the node pending with `crystal_waters_route_unsupported`, even with
  `--keep-waters none`. For example, the correction in an implicit study is
  `--solvent-type implicit --keep-waters none`, which also excludes explicit
  ions. The runtime, fixed conditions and receipt all treat `metal_site`
  as equivalent to `metal-site`. Creation rejects an invalid fixed
  `keep_waters` value. For a legacy node with such a value, use the
  suggested sibling prep. Route inference retries transient reads of
  `progress.json`, `study.json` and the linked plan. A missing or invalid
  linked plan returns `study_plan_invalid`. An existing node cannot initialize
  a replacement job index during a status update. Restore an unreadable index before
  choosing the solvent route. A mistaken implicit request
  can be retried with explicit solvent if the node requires retention and the
  study permits it. If the plan or a fixed solvent prevents retention on such
  a node, create a new prep with compatible conditions.
  After a study moves, its local plan under the study root takes precedence
  over a cached absolute path. An unreadable or invalid linked plan blocks
  prep with `study_plan_invalid` even when the job already records a solvent
  regime. Restore the plan. Retry a pending prep in place. If a submitted
  worker has already failed, use the returned `create_node` command to make
  a new prep from the same parent. Both free-energy builders
  refuse retained waters before starting. Branch a fresh prep with
  `--keep-waters none` from the original source, repeat any preparation
  steps that derived the intended system, and solvate that branch.
  Protein `residue_ranges` select deposited polymer positions, not every integer
  between author endpoints. The result's `kept_residue_ranges` (protected from
  `--output brief`; also `preparation_summary.kept_residue_ranges` and each
  `chain_file_info[].delivered_range`) says what every polymer component
  really kept — requested ranges, first/last residue, count, gaps, insertion
  codes (`split_molecules.delivered_chain_ranges`) — and a warning names a
  range that reaches beyond the deposited residues or spans missing ones
  (036_ligand_1ceb, 028_complex_1dfj, 024_antibody_5cba of campaign v4 each
  delivered a chain one residue off the task and nothing said so).
  Prep audits ordered residue identity against the
  source sequence scheme (or SEQRES alignment), recording source/prepared
  correspondence in `chain_identity_map.json`. Without sequence evidence,
  completeness is unknown. Explicit coordinate-file overrides retain the source
  sequence metadata and must preserve its polymer identity; use a new source
  node for deliberate construct changes, and range/chain options for cropping.
  Missing internal loops rebuilt with MODELLER are built with the selected
  ligands and ions in the template as rigid BLK residues
  (`repair_nonpolymer_context`, default True) and measured against them
  afterwards (`complex_missing_residue_repair.nonpolymer_clearance`; a segment
  inside 2.2 A fails with `modeller_loop_nonpolymer_clash`). Declared and
  detected disulfides carry a `geometry` (`bonded` / `overlap` / `not_formed`);
  only `not_formed` after a repair is an error, `overlap` is the warning
  `disulfide_sg_overlap`. Hetero residues joined by a Covale record or by a
  heavy-atom contact within 1.9 A on the same author chain are one ligand unit
  in inspection and splitting (sucralose from a PDB, RRY+RRJ).
  Standard DNA/RNA chains are hydrogen-rebuilt with OpenMM Modeller using the
  current DNA.OL15/RNA.OL3 XML libraries before topology. DNA.OL24 is deferred
  until openmmforcefields ships a released `DNA.OL24.xml`. Terminal caps can be
  requested independently with `n_terminal_cap="ACE"` and/or
  `c_terminal_cap="NME"`; the legacy `cap_termini=True` shortcut means both.
  ACE/NME cap hydrogens are completed in prep with OpenMM Modeller using the
  requested `terminal_cap_forcefield` or the ff19SB default. `solvent_type`
  declares prep-stage solvent intent and defaults to `"explicit"`; pass
  `"implicit"` to exclude explicit ion components from `merged_pdb` and record
  them in `component_disposition.json`. The same component disposition layer
  excludes experimental deuterium across all split components before
  component-specific preparation. Chain-associated ligands discovered by
  `inspect_molecules.associated_ligand_candidates` require explicit
  `include_ligand_ids`, residue-name scoped `include_ligand_resnames`, or
  deliberate `include_associated_ligands=True`; otherwise prep fails with
  `code="associated_ligands_require_selection"` instead of silently dropping
  ligand components. That refusal, like every refusal raised before the split
  has delivered the selection, leaves the prep node pending and rerunnable;
  its `next_action` spells the include and the exclude command with the ids.
  The chain request is resolved once (`split.resolve_chain_selection`, the
  split's own rule) for the split, the disulfide and metal-site filters and
  the glycan closure; a name whose label holds only water is read as the
  author chain (`chain_id_read_as_author_over_water_label`), and ranges
  without `select_chains` select only the chains they name
  (`select_chains_defaulted_to_range_chains`). Disulfide invariants: a declared
  `disulfide_pairs` list (including `[]`) that omits a pair the deposit shows
  bonded is refused after component selection (`detected_disulfides_suppressed`; keep a
  pair reduced only by naming it with `form_bond: false`), and after the merge
  a deposit disulfide on the delivered chains, or two sulfurs within 2.3 A
  that no metal bridges, left unformed fails the prep
  (`detected_disulfide_not_formed`). A cap on a polymer's own end (nothing of
  the entity sequence beyond it) is refused (`terminal_cap_on_native_terminus`).
  `ligand_net_charges={"9V2": 0}` (residue name or instance id) states a
  ligand's net charge; Dimorphite-DL states of different charge with none
  stated are refused before the run (`ligand_protonation_ambiguous`), as is a
  `ligand_smiles` entry that bonds the CCD ligand's heavy atoms differently
  (`ligand_smiles_ccd_mismatch`) and a `ligand_net_charges` key that names no
  selected ligand (`invalid_ligand_net_charges`).
- `clean_protein(...)`: PDBFixer plus pdb2pqr protonation
  (`protonation_method="propka"` predicts states at `ph`; `"no-prediction"`
  keeps the force field's fixed states and ignores `ph`; `"standard"` is a
  deprecated alias), with fallback
  paths and optional site-specific residue protonation overrides rebuilt via
  OpenMM `Modeller.addHydrogens(variants=...)`. `context_pdb_files` (the other
  pieces of a multi-piece prep, passed by `prepare_complex`) are present, cut
  to a 12 A neighbourhood, while PDBFixer places missing atoms (best of up to
  four seeded placements by distance from the context, reported in the
  `completion_context` operation) and while pdb2pqr debumps and titrates
  (`protonation_context`); they never reach the output. If ACE/NME caps are present,
  cap-specific H completion runs here; topology builders do not repair them.
  Heavy internal missing-residue gaps stop with
  `code="pdbfixer_missing_residues_out_of_scope"` and recommend regenerating
  the source through MODELLER or Boltz-2.
- `clean_ligand(...)`: ligand chemistry cleaning; emits charged-graph SDF/PDB
  artifacts for topology-time ligand force-field resolution.
  Multiple input residues are unified and colliding names made unique.
  For an explicitly requested peptide-as-ligand, use `prepare_complex`'s
  `ligand_components=[{"selection":"B:1-7","residue_name":"LIG","smiles":"..."}]`.
  It validates complete source-subchain selection, external covalent links,
  exact isomeric chemistry and unchanged heavy-atom placement, then persists
  source/prepared/merged correspondence. It cannot implicitly cut/cap a fragment.
- `split_molecules(...)`: extract protein, nucleic, glycan, ligand, ion, and
  water components. Same-author ligand candidates are surfaced in inspection
  output. Targeted ligands can be included by exact `include_ligand_ids` or by
  `include_ligand_resnames`, which selects matching associated ligand chains
  even when the ligand label chain differs from the selected polymer chain.
  `include_associated_ligands=True` remains available only for deliberately
  including all same-author ligand candidates; otherwise selection blocks with
  `code="associated_ligands_require_selection"` when `ligand` is in
  `include_types`. `exclude_ligand_ids` names ligand or ion instances
  (`unique_id`) or a residue of a glycan chain (`<author>:<resname>:<resnum>`,
  dropping that glycan); an entry that names nothing is refused
  (`exclude_ligand_id_unmatched`, with the matching ids in `next_action`).
  `extra_label_ids` adds already-resolved label chains to a `select_chains`
  request (prepare_complex's covalently linked glycans).
- `merge_structures(...)`: merge prepared PDB fragments and emit
  `chain_identity_map` / `*.chain_identity_map.json`; PDB chain IDs are short
  compatibility labels and may repeat in large assemblies.
- `create_mutated_structure(...)`: HPacker side-chain mutation and nearby
  repacking on a branched prep node. Residue identity includes the insertion
  code. Untargeted SEP, TPO and PTR sites retain their original coordinates
  and peptide links. Mutate a phosphorylation target before modifying it.
  Unsupported or incomplete modified backbones fail with `mutation_validation_failed`.
- `prepare_modified_nucleic(...)`: legacy/experimental modXNA file generation.
  The standard MD-ready topology path does not support modified DNA/RNA
  residues; `inspect_molecules` reports them as unsupported and
  `build_amber_system` stops with a structured code.
- `phosphorylate_residues(...)`: restore or apply SEP/TPO/PTR sites for Amber
  phosaa topology generation. The output assigns unique PDB serials, remaps
  existing CONECT records and supplies bonds across modified residues.

## `genesis/`

- `boltz2_protein_from_seq(...)`: Boltz-2 structure prediction. In node mode,
  all predicted structures are registered in the source bundle. Protein-only
  predictions omit `smiles_list`; ligands are optional and required only when
  `affinity=True`. Per-candidate metadata records Boltz rank/model index,
  original output file, confidence JSON path, and `confidence_score` when
  Boltz writes confidence output. Failure returns carry stable `code` values
  such as `boltz_sequence_required`, `boltz_affinity_requires_ligand`,
  `boltz_msa_file_missing`, `boltz_custom_msa_multimer_unsupported`,
  `boltz_backend_not_installed`, `boltz_execution_failed`, and
  `boltz_no_structure_output`. Boltz-2 runs from an isolated backend venv
  resolved through `mdclaw.surrogate.MODEL_BACKENDS["boltz"]`, installed
  with `setup_model_backend --model boltz`, not from the conda `mdclaw` env.
  (Boltz resolves its venv through `mdclaw.surrogate.MODEL_BACKENDS["boltz"]`.)
- `modeller_from_alignment(...)`: MODELLER comparative modeling from a template
  PDB plus one of: a single `target_sequence`, per-chain `target_sequences`
  (multi-chain complexes such as heterodimers), or a full PIR/ALI
  `alignment_file`. With `target_sequences` (≥2) the tool builds the complex
  alignment automatically via MODELLER `align2d` against the template structure
  (chains joined with `/`); `template_chains` selects/orders the template chains
  that map to the target chains. Set `loop_refinement=True` to fill and refine
  missing residues with MODELLER loop modeling (`LoopModel`): the base model
  builds the full target sequence (including residues absent from the template),
  then every gap loop is rebuilt by the loop protocol. `loop_models` sets the
  number of refined loop models per base model; `loop_min_length` /
  `loop_max_length` bound which gap loops are refined. To model the missing
  residues of a structure, pass that structure as the template and its full
  sequence (e.g. from SEQRES) as the target, and set `template_frame=True` so
  the model is written superposed on the template and renumbered to its author
  numbering — MODELLER otherwise emits its own frame numbered from 1, which
  misplaces any ligand or partner chain carried over from the original. The
  in-place CA deviation is reported under `selected_model.template_frame` either
  way. In node mode, the selected model is
  registered as the source bundle candidate with MODELLER metadata and ranking
  details. Guardrail `code`s: `modeller_target_sequence_conflict`,
  `modeller_target_sequence_required`, `modeller_chain_count_mismatch`,
  `modeller_loop_models_invalid`, `modeller_license_env_missing`,
  `modeller_not_installed`, `modeller_execution_failed`.
- `rdkit_validate_smiles(...)`: SMILES validation and canonicalization.
- `pubchem_get_smiles_from_name(...)`: PubChem name lookup.

## `surrogate/`

- `setup_model_backend(...)`: create or update an isolated venv for a heavy
  model backend. Supported models: `bioemu` (MD surrogate ensembles) and
  `boltz` (structure prediction, pinned to `BOLTZ_VERSION`). Backends live under
  `$MDCLAW_SURROGATE_DIR/<model>/venv` and never touch the conda `mdclaw`
  environment. `MODEL_BACKENDS` is the registry; `boltz2_protein_from_seq`
  resolves the boltz venv through it.
- `check_model_backend(...)`: import/version check for a model backend venv
  without running the model.
- Backends declare capabilities (`supports_sampling`, `supports_prediction`);
  callers dispatch via `models_with_capability(...)` /
  `resolve_prediction_backend(...)`, so models are swappable without touching
  callers. See `docs/developer/model-backends.md` to add or swap a backend.
- `generate_surrogate_candidates(...)`: generate monomer source candidates with
  a sampling backend (currently BioEmu only). In node mode it writes
  `source_bundle.json` with `source_type="surrogate"` and
  `origin.kind="bioemu"` for BioEmu candidates.

## `solvation/`

- Both solvation tools share the preflight in `mdclaw/solvation/preflight.py`,
  run before `begin_node` so a refusal leaves the node pending:
  `water_model` has no default and an omitted one is taken from the node's
  declared `--conditions` (`water_model`), else refused `water_model_required`
  (`parameters.water_model_source` / `metadata.water_model_source`:
  `argument` or `node_conditions`); `--no-salt` on a solute whose
  packmol-memgen-style charge (residue table plus the nucleic/lipid/metal/ligand
  `charge_pdb_delta` corrections, `estimate_solute_charge`, recorded as
  `solute_charge_estimate`) is not zero is refused
  `solvation_charged_without_ions` in node mode and warned about outside it.
- With direct PDB input, solvation validates ion records before selecting
  one position per site. Charge estimation, packing, fallback solvation
  and identity restoration use that same selection. Two-character chains
  retain their author identity even when the Packmol copy needs short IDs.
- `solvate_structure(...)`: explicit water box generation. In node mode the PDB
  resolves from the nearest prep ancestor. The solv receipt distinguishes
  crystal waters by zero-based residue position from bulk solvent. Solvation
  checks that their oxygens move with the solute and protects them from
  periodic overlap removal. When Packmol truncates an element such as
  Dy to D, the identity check uses the matching source atom name and
  element before comparing heavy atoms. `solute_heavy` excludes the waters. The solv node
  records `crystal_waters.count` even when zero. For older solv nodes
  without a count, the free-energy builders check the record against the
  original prep PDB so that bulk solvent cannot affect the check. For
  direct calls, keep `solvation_metadata.json` beside the PDB when moving
  a box. New records identify the output by SHA-256. Older records use
  its basename and the available counts and residue positions. A zero count
  must agree with the prep and portable records. The membrane path below
  explicitly accounts for removal. The Amber, OpenMM and free-energy
  builders check these records before construction. They reject a matching
  solvation or membrane record marked as failed, even if its PDB can still
  be read. Repeat the failed step and use the new artifacts together.
  Reordering waters in a hashed box invalidates the record even if their
  coordinates and labels are unchanged. Solvation also checks water
  aliases recognized by the topology reader (including SOL with an extra
  point) to prevent unrecorded waters from entering the box as solute.
  Both writers identify water by residue name and composition and normalize
  retained waters to WAT. A non-water residue establishes the translation
  used to verify the retained sites. Both Packmol and the OpenMM fallback
  publish the PDB only after verifying the solute and writing the box and
  water records. Use a base name for `--output-name` so all three files
  share a directory. A failed publication returns no `output_file`.
  The OpenMM fallback uses Amber water files for TIP3P, TIP4P-Ew and
  SPC/E. It matches each standard monatomic ion by template name before
  adding extra particles and again before solvation to preserve charge
  states such as FE (3+) and FE2 (2+). Unambiguous case variants such as
  TM and Tm resolve to the same ion throughout prep, solvation and coordination
  reporting. Solvation and topology validation reconcile monatomic
  residue names with the PDB element and any declared formal charge,
  checking alternate positions before the reader picks a conformer.
  For example, AG1 and TL1 require monovalent templates. Ambiguous
  spellings require the exact ion identity. Conflicting identities and
  missing templates return `unsupported_ion_for_water_model`. When no fallback
  model covers all ions, the remedy identifies a compatible water model
  for packmol-memgen if one is available.
  The packmol-memgen path first tries
  the requested salt concentration and warns if it must rerun with
  `--salt_override` to satisfy neutralization. Results expose the prepared
  `solute_net_charge_e` and output-PDB `ion_counts` at top level. Before
  packing, `box_advisory` predicts packmol-memgen's cubic and rectangular
  boxes and atom counts from the solute (principal extents and ratio included);
  an elongated solute (extent ratio >= 1.5) in a cubic box whose rectangular
  box would hold >= 30 % fewer atoms adds a warning naming `--no-cubic`, and a
  finished system of 500k atoms or more adds one to run topo and min through
  `submit_job`. Node-mode warnings are now recorded on the solv node.
- `embed_in_membrane(...)`: membrane embedding and solvation. A prep that
  retained water is refused with `crystal_waters_tool_unsupported`. Retry the
  pending node with `--drop-crystal-waters` to strip only its working copy
  before orientation. If the node conditions fix `drop_crystal_waters`
  to false, create a sibling solv node that permits removal instead.
  The receipt and node report `crystal_waters.dropped`.
  Keep `membrane_metadata.json` beside the exported PDB for direct builds.
  Both topology builders check the parent and the matching exported
  record for membrane origin. Amber also checks `--is-membrane`.
  A membrane box with retained waters requires a new solv branch from
  prep using `embed_in_membrane --drop-crystal-waters`.
  The patch cache
  is probed before orientation: a patch-tile miss with
  `membrane_cache_mode="read-only"` is refused `membrane_patch_cache_miss`, and
  an `auto`-mode miss is refused the same way in node mode outside a Slurm job
  (`SLURM_JOB_ID` unset) unless `allow_patch_build=True`
  (`--allow-patch-build`). The refusal's `next_action` names the arguments of
  the closest cached patch (`cached_patch_alternatives` in
  `patch_membrane.py`), and `membrane_patch_cache.cached_alternatives` lists up
  to three.
  Optional `disulfide_bonds` and `ligand_chemistry` describe standalone inputs;
  node mode resolves chemistry from the same nearest prep as `merged_pdb`.
  Patch-tile charge evaluation builds a force-field System with that bond plan,
  rejects incompatible sulfur chemistry and invalid charge sums, and records
  `neutralization.charge_evaluation` and `net_charge_after_swap`.
  Defaults to `membrane_backend="patch-tile"`: build a small composition-keyed
  lipid patch once, equilibrate it under PBC (`build_amber_system` +
  `run_minimization` + `run_equilibration`, called in non-node mode), cache it
  under a protein-size-independent fingerprint (composition + build defaults;
  the packmol-memgen version is excluded so patches are reusable across conda
  and container environments), then orient the protein with MEMEMBED, restore
  non-water HETATM solutes that MEMEMBED drops (e.g. pore ions/cofactors), align
  the cached patch to MEMEMBED's dummy-membrane midplane, tile the patch to
  cover it, carve overlaps with periodic-boundary awareness, and neutralize by
  swapping bulk waters for ions. Beta-barrel proteins can request MEMEMBED
  `-b` via `memembed_beta_barrel`, which applies only when MEMEMBED is the
  orientation backend. `memembed_force_span` passes MEMEMBED `-l` on
  the patch-tile path. `n_terminal_side` (`in`/`out`) passes MEMEMBED `-n`, which
  fixes which leaflet the first residue faces; without it MEMEMBED infers the
  topology from its knowledge-based potential, and a large soluble domain can
  invert the whole protein. `memembed_search_type` maps to MEMEMBED `-s` and
  defaults to 3 (genetic algorithm repeated five times), matching what
  packmol-memgen itself uses; MEMEMBED's own default is a single GA run.
  `orientation_method` selects the orientation backend: `auto` (the default),
  `opm-homolog`, `ppm`, or `memembed`. Orientation runs once before any packing
  backend is chosen, and both packing paths then receive an already-oriented
  structure, so switching packing backend cannot move the protein.
  `auto` first tries to transfer a frame from an OPM homolog
  (`mdclaw/solvation/opm_orient.py`): it asks RCSB for entities that both match
  a query sequence and carry an OPM annotation, aligns with gemmi, superposes
  corresponding CA atoms with a Kabsch fit, and applies the transform to the
  whole input including ligands. **Every protein chain is searched**, longest
  first, stopping at the first donor that clears the gates — a complex is often
  a large soluble partner plus a small membrane subunit, and only the subunit
  has a homolog. Chains with identical sequences are searched once. One chain
  failing to reach the service does not end the attempt; only an outage on every
  chain yields `opm_homolog_search_unavailable`. The superposition uses only
  residues the donor places inside its own bilayer (its DUM markers, widened by
  a small fixed 2 A margin), so a shared extramembrane domain cannot decide the
  frame.
  Candidates must clear identity **over the membrane subset as well as the whole
  chain**, query coverage, membrane-CA-count, fit-conditioning and fit-RMSD
  gates (`opm_min_*`/`opm_max_*`), all computed from the alignment made here —
  RCSB's own match context is recorded as provenance only (normalised to the
  same 0-1 scale; it reports identity out of 100, never reports coverage, and
  omits the context entirely on some hits). Membrane-subset identity is gated
  separately because the frame is fitted to that subset: two proteins sharing a
  large soluble domain can clear a whole-chain gate while their membrane
  domains are unrelated. `opm_min_fit_condition` rejects a fitted CA cloud
  whose *second* principal spread is a negligible fraction of its largest —
  collinear points superpose at RMSD 0 with a proper rotation matrix while the
  spin about their axis is arbitrary, and that spin would be applied to every
  soluble domain and partner in the input. It is the second and not the third
  because rank 2 already determines a rotation: the proper-rotation constraint
  fixes the plane normal, so a coplanar cloud is a valid fit. A search matching
  nothing answers 204 with an empty body, read as no homolog for that chain; an
  empty body with any other status is a truncated response and is reported as
  unavailable. Among a donor's chains only those that clear **every** gate
  compete, and the lowest-RMSD survivor wins; ranking on RMSD first would let a
  chain matching a short unrelated stretch displace the real counterpart.
  **Every** searchable chain and **every** candidate it returns are judged, and
  one ranking over all acceptable (chain, donor) pairs picks the winner —
  because RCSB orders by search relevance, not orientation quality, and chain
  order is not evidence either. The key is the Wilson lower bound of
  membrane-subset identity given its residue count, to 2 dp, then fit RMSD: 40
  matches out of 40 is a weaker claim than 198 out of 200, and rounding lets a
  one-residue difference fall through to the fit instead of deciding it. The
  full ranking is recorded. Each query
  chain's search result, error and candidates — including every donor chain's
  numbers and rejection reason — are written separately to
  `opm_homolog_search.json`, and one OPM entry is downloaded and parsed once per
  build, renamed into place so a kill mid-write cannot leave a partial file for
  later runs to trust, with its SHA-256 recorded. Candidates that could not be
  downloaded are counted apart from those that failed a gate, so an outage at
  OPM's asset host reports `opm_homolog_fetch_unavailable` instead of claiming
  the donors were examined and found wanting. Only the input's first model is used, with one altLoc conformer chosen per
  *residue* by summed occupancy — choosing atom by atom can assemble a side
  chain that exists in no structure — for both the fit and the transformed
  output. `TER` records are carried through, because dropping them fuses two
  polymer segments into one chain. `opm_total_budget_seconds` bounds the whole backend
  rather than each request, so a many-chain complex on an unreachable network
  drops to PPM3 promptly instead of multiplying per-request timeouts. An
  out-of-range, non-finite, or fractional-count gate is a caller error
  (`opm_homolog_gates_invalid`) and fails rather than falling back: silently
  loosening a gate is worse than refusing the request. When no donor is
  accepted but candidates or chains went unjudged, the code is
  `opm_homolog_evaluation_incomplete` rather than `rejected` or `no_match` —
  those two are verdicts, and an agent branching on them will not retry an
  outage. If the budget truncates the field *after* an acceptable donor was
  found, that donor is still used (a gated frame beats switching method) but
  `evaluation_complete` is false and a warning says what went unjudged.
  Being offline, finding no hit, or rejecting every candidate is not a
  failure — it is recorded as an explicit fallback and orientation continues
  with `ppm` (PPM3 `immers`, rebuilt from patched source by the container).
  `result["orientation"]` records the backend that actually ran, every attempt,
  and why each earlier one was not used.
  `n_terminal_side` is applied only when the caller states it; PPM3 needs a
  value regardless, so an unstated side is run under PPM's own convention and
  flagged as assumed rather than presented as a decision. `dist_wat` is water beyond the
  membrane **or the solute**, whichever reaches further — the meaning
  packmol-memgen gives it. The cell the patch-tile backend builds is therefore
  `[min(solute_z_min, -leaflet) - dist_wat, max(solute_z_max, +leaflet) + dist_wat]`,
  asymmetric because proteins are: mirroring a large extracellular domain's
  water below the bilayer would carry tens of thousands of molecules that do
  nothing (143 A rather than 191 A on 5L7D).
  The **bilayer patch is not resized**. Its height is part of the cache
  fingerprint and most membrane proteins reach past the leaflet, so sizing the
  patch from the solute would miss the cache and pay for a fresh pack and
  equilibration nearly every time. The patch is always requested at the caller's
  `dist_wat`; the extra volume is filled afterwards by stacking copies of the
  patch's own water slabs — already equilibrated, already at the right density,
  already carrying its ions — the way a solvation program replicates a water
  box. Copies meet at bulk-water faces that were not periodic partners, so a
  whole molecule landing on one already placed is dropped and minimisation
  closes the gap. `result["solute_box_interval"]` and
  `result["water_extension"]` record the interval, how far each side grew, and
  how many molecules were added and dropped.
  Containment is tested as the solute's z **span** against the cell length, not
  as atom positions against faces: under PBC the origin is a choice, and a
  molecule reaching past a face simply re-enters at the other one. What cannot
  be translated away is a molecule longer than the period. Judging by faces
  placed at the membrane centre would assume a cell centred on the bilayer —
  false of both this interval and packmol-memgen's — and would reject a 143 A
  box holding a 108 A solute. The assembly refuses a solute longer than its cell
  (`membrane_patch_solute_exceeds_box_z`). A PBC-aware post-build geometry check
  writes `membrane_embedding_geometry.json` and fails with
  `membrane_embedding_geometry_failed` if the protein does not intersect the
  bilayer headgroup span (`protein_does_not_intersect_bilayer_headgroup_span`)
  **or is longer than the periodic cell in z**
  (`protein_exceeds_periodic_box_z`) — a receptor can sit correctly in the
  bilayer and still overlap its own image, so the two are checked separately. The cold build runs once per composition and is
  surfaced via `warnings`, `patch_cold_build_notice`, and `patch_build`.
  Patch cold-build topology generation disables Pablo CCD auto-download
  (`pablo_auto_download=False`) because the patch contains known local
  Lipid21/water/ion chemistry and should not block on network fetches. The
  cached patch PDB is exported from the equilibrated `state.xml`; the state
  periodic box is authoritative, and the final cache validation rejects
  CRYST1/manifest/box mismatches plus PBC close-contact overlaps.
  `membrane_backend="packmol-memgen"` runs the legacy full-box packing path
  (bounded adaptive Packmol as a 4-lane parallel race; set
  `packmol_race_lanes=1` for sequential retries). On that path
  `memembed_beta_barrel` maps to packmol-memgen `--barrel`; `memembed_force_span`
  is recorded as a warning because packmol-memgen does not expose MEMEMBED `-l`
  directly. `membrane_backend="auto"` tries patch-tile then falls back to
  packmol-memgen. Patch caching honors `membrane_cache_mode` (`off` /
  `read-only` / `auto` / `refresh`),
  `membrane_cache_dir`, and the read-only bundled cache root
  `MDCLAW_MEMBRANE_BUNDLED_CACHE_DIR`. See `scripts/warmup_membrane_cache.py`.
- `list_available_lipids(...)`: lipid inventory.

## `amber/`

- `build_amber_system(...)`: openmmforcefields-based topology builder.
  Both topology builders omit default crystal waters from an unsolvated
  prep for vacuum and implicit solvent, reporting the count. The same
  residue classifier identifies waters during validation and removal,
  including H2O, TIP3, SPC, OPC and T5P. The loaders check composition
  before translating water aliases and preserve separate oxygen sites,
  even at a repeated residue number. Selection keeps each oxygen with
  its assigned hydrogens and extra sites. Separate an ambiguous ligand
  and water sharing an alias and alternate positions with TER or distinct
  residue IDs. Both builders compare ordered oxygen addresses and positions
  against the selected first model before accepting the topology. Mixed
  site counts do not identify a water model. The selected force field supplies
  the water model. For a four-letter residue such as CALA, the whole
  residue determines the chain boundary even if one element field is
  blank. A monatomic CAL on a two-letter chain remains calcium.
  Explicit retention requires
  periodic explicit solvent. A recognized solvated box
  cannot be used for a nonperiodic build. Start directly from prep and skip solv.
  An explicit-solvent sibling branch does not change this route.
  In node mode both builders, minimization and equilibration compare the
  exported structure with the nearest prepared structure. `metal_coordination`
  lists protein O counts, water counts and donor residues within 3.2 Å of
  each metal. `crystal_waters_in_shell` counts every retained water currently
  in that shell, including a bridge to another metal. The gained and lost
  residue indices are zero-based. A donor change or a gained or lost
  crystal water warns (`metal_site_coordination_changed`) without failing
  the node. A bulk replacement does not cancel a loss.
  `donor_atom_changes` lists the prepared and current coordinating atoms of
  residues that remain in contact. Exchanging equivalent carboxylate oxygen
  labels gives no warning. ASH and GLH have distinct carbonyl and hydroxyl
  oxygens. An acid label or a side-chain proton in either file is enough to
  distinguish them, even if one writer normalizes the residue to ASP or GLU.
  A change between one and two coordinating oxygens,
  or replacement of a side-chain donor by a backbone donor, does warn.
  Protein nitrogen donors include neutral lysine NZ and unprotonated
  histidine ring nitrogens. The check uses both histidine tautomer names
  and explicit ring hydrogens, including for residues exported as HIS.
  Amber and the free-energy builders inherit an omitted `water_model` from
  the solv node or the matching portable solvation bundle. A direct call
  also inherits the recorded box dimensions when they are omitted.
  Builders compare the unpadded cell lengths in the bundle, solv artifacts,
  node metadata and any explicit arguments, allowing for CRYST1 rounding
  in the solvated PDB. Repeated CRYST1 declarations must agree, and the
  three angles must define a positive-volume cell. Invalid or inconsistent
  dimensions return
  `explicit_solvent_box_dimensions_missing` before the builder adds its
  packing margin. Use the PDB and dimensions from the same solvation.
  The bundle, node and requested model must agree. Each water must fit the
  recorded site count after any required virtual sites are added. A conflict returns
  `solvation_topology_water_model_mismatch`. If the topo conditions require
  another water model, create a sibling topo inheriting the box model or
  solvate a new box. Otherwise retry the same builder without `--water-model`.
  The paired force field defaults to ff19SB for OPC and ff14SB for TIP3P.
  With no recorded or requested model, Amber defaults to OPC and ff19SB.
  A hybrid build with OpenMM end states checks fixed water conditions
  against the packaged XML model and verifies both end-state assignments.
  A retained-water parent requires a fresh prep for either free-energy
  builder, even when the requested model also conflicts with the box.
  The builder uses openmmforcefields
  (`SystemGenerator` and `GAFFTemplateGenerator`,
  with OpenFF Pablo for the PDB → topology stage). Handles ligand, metal,
  modXNA, glycan, nucleic acid,
  water-model, and PTM guardrails via
  `forcefield_catalog`. In node mode it resolves the PDB from `solv` or
  prep ancestors and stamps `system_xml` + `topology_pdb` + `state_xml`
  artifacts plus a `forcefield_provenance` dict on the `topo` node. The
  topology build performs a short initial relaxation (10 iterations by
  default) and marks it `scope="topology_initial_relaxation"` with
  `satisfies_min_node_contract=false`; the separate `min` node owns the
  post-topology minimization contract. Standard prep emits
  `ligand_chemistry`; ligand formal charge comes from the
  charged SMILES/SDF molecule graph, topology assigns small-molecule partial
  charges with OpenFF NAGL first, and falls back to
  `GAFFTemplateGenerator` AM1-BCC when NAGL is unavailable or fails.
  `--ligand-charge-method am1bcc` skips NAGL and fits AM1-BCC for every ligand
  (AmberTools sqm unless OpenEye is licensed; default `nagl`, anything else
  `invalid_parameter_value` with the node still pending). Each ligand's outcome
  (`nagl`, `am1bcc_fallback` or `am1bcc`, with `charge_engine`) is in
  `forcefield_provenance.ligand_charge_assignment`, the request in
  `forcefield_provenance.ligand_charge_method`.
  `--ion-lj-model 12-6-4` (default `12-6`) converts every bare ion (any
  charged one-atom residue, salt included) to the Li-Merz 12-6-4 set of the water model
  (`mdclaw/amber/ion_1264.py`): the ion LJ is replaced and a
  `CustomNonbondedForce` named `IonC4Force` carries `-C4/r^4`, with C4 toward
  other atoms scaled by the polarizabilities in AmberTools'
  `lj_1264_pol.dat` as ParmEd's `add12_6_4` does. Explicit solvent with OPC,
  OPC3, TIP3P, SPC/E or TIP4P-Ew only. The selected coordinates must contain
  water residues even when the box dimensions are provided. A topo with a
  fixed ion model requires a sibling to switch models. Refusals: `ion_1264_*` codes, before the
  node begins when the solvent, water model or a recognized ion rules it out
  and on a sealed node when only the built System shows it; ff19SB
  phospho-residues have oxygen types without a published polarizability
  (`ion_1264_polarizability_unknown`). The values used are in
  `forcefield_provenance.ion_lj_model`. `run_sst2` refuses such a topology
  (`sst2_ion_1264_unsupported`), and the FEP / ABFE builders always build
  12-6 end states. For
  glycoproteins,
  `cpptraj prepareforleap` is scoped to Amber/GLYCAM residue conversion and
  bond-plan generation; `build_amber_system` records
  `system.glycam_bond_plan.json` and `system.glycam_normalization.json` while
  applying GLYCAM bonds and glycan-only hydrogen completion inside the topo
  node.
  `pablo_auto_download` defaults to `True` for general prepared structures so
  Pablo can fetch missing CCD definitions; set it to `False` only for known
  local/offline topology loads where PDBFile fallback plus template-bond
  patching is preferred to a network wait.
  Implicit solvent: `implicit_solvent="HCT" / "OBC1" / "OBC2" / "GBn" /
  "GBn2"` (case-insensitive; `gbneck2` / `igb1`–`igb8` aliases). The
  matching `implicit/*.xml` is added to the SystemGenerator bundle so
  the saved System carries a `CustomGBForce` / `GBSAOBCForce`, and the
  canonical model name is stamped on `metadata.implicit_solvent` for
  the run-side topology guard. Failure codes:
  `implicit_solvent_model_unsupported`, `implicit_solvent_explicit_box_conflict`,
  `implicit_solvent_force_missing`.
## `openmm_system/`

- `build_openmm_system(...)`: research-mode escape hatch — accepts
  arbitrary OpenMM ForceField XML files plus optional ligand SMILES and
  emits the same modern artifact triple. It also emits the same final
  `topology_validation` report used by `build_amber_system`; a failed core
  artifact check returns `topology_validation_failed`. Its short topology-time
  initial relaxation has the same `scope="topology_initial_relaxation"` and
  `satisfies_min_node_contract=false` markers as `build_amber_system`; it is
  not a replacement for a `min` node. Users supply XML they already trust.
  For a periodic build, a matching solvation bundle supplies missing cell
  lengths and the water model. For a legacy record with lengths alone,
  OpenMM uses the CRYST1 angles. Explicit angles must agree with the PDB.
  Initial relaxation and PDB export center and wrap orthorhombic frames
  only. For a skew cell the original frame and full cell vectors are
  preserved so that imaging cannot alter intermolecular distances.
  Both builders recompute virtual sites after setting positions, before
  evaluating the initial energy. This includes skew cells, non-PME methods
  and builds without initial minimization. Sites move with their parents
  during imaging. Direct PDB inputs use the same ion position ranking as
  solvation. Custom names with alternate positions require a consistent
  element and nonzero formal charge. Both builders compare the loaded
  heavy atoms and ordered water oxygen positions with the effective PDB
  before initial relaxation. They check ion counts and elements after
  loading, then check the assigned particle charges, including explicit
  charges on custom monatomic species. A
  mismatch returns `topology_validation_failed`. When exporting a PDB without
  a System, each water residue moves as one unit, including extra points.
  The builder checks each assigned template,
  including its charges and Lennard-Jones parameters, against installed
  OpenMM references. It checks site counts and charges after adding extra
  particles. These checks apply to direct and DAG inputs, including
  templates with other residue names. A TIP5P template cannot be used
  with a TIP3P box. If fixed topology conditions require incompatible
  settings, use the returned command to create a sibling topology.
  It can recognize standard water templates even in a renamed XML or an
  `Include`. An unverified model produces a warning and leaves
  `parameters.water_model` empty. Custom XML still requires independent
  validation of geometry, mixing rules and any additional forces.
  The builder uses HOH internally for rigid-water
  constraints and hydrogen mass repartitioning, then restores the exported
  residue names. Standard ions are bound to the loaded XML by name or by
  an unambiguous element and charge match. Charges may come from either
  the template atom or the NonbondedForce atom type, as in older Amber
  XML files. A GB force in the constructed
  system triggers the same solvent checks even if its XML has a custom
  filename. Implicit solvent has two
  research tiers: (a) **shipped GB XML** — pass
  `forcefield_xml=[..., "implicit/<model>.xml"]` *plus*
  `implicit_solvent="<MODEL>"` so the canonical name lands on
  `metadata.implicit_solvent` and the run-side topology guard matches;
  missing or duplicate `implicit/*.xml` returns
  `implicit_solvent_xml_missing` / `implicit_solvent_xml_ambiguous`.
  (b) **External GB XML** (e.g. the Greener group's `GB99dms.xml`) —
  loadable as arbitrary OpenMM XML, but `forcefield_catalog` cannot
  canonicalize a non-catalog GB XML to a named model. When the built System
  carries a GB force, the builder records `metadata.implicit_solvent="custom"`;
  downstream run tools inherit that value and verify that a GB force is present.
  The user still owns the external XML's scientific correctness.
  Out-of-version checks (e.g. `GB99dms.xml`
  needs OpenMM ≥ 8.0) still fire via existing guards. Like
  `build_amber_system`, this builder accepts `pablo_auto_download=False` for
  known local/offline topology loads. Successful results and node metadata use
  the curated-builder key shapes for `statistics`, `system_net_charge_e`,
  `forcefield_provenance`, `topology_notes`, and topology-build stage history.

## `simulation/` (registry name `md_simulation`)

- `inspect_openmm_platforms(...)`: lightweight OpenMM platform inventory and
  atom-count feasibility guidance before local explicit-water runs.
- Run guard (`mdclaw/simulation/run_guard.py`, not a tool): every MD stage
  tool in node mode (`run_minimization`, `run_equilibration`,
  `run_production`, `run_metadynamics`, `run_sst2`, `run_fep`,
  `add_boresch_restraint`) calls `md_preflight` after its argument and DAG
  checks and right before `begin_node`; a refusal leaves a pending node
  pending (`metadata.last_refusal`). `md_outside_allocation`: the host is a
  Slurm cluster (see `MDCLAW_ALLOW_LOCAL_MD` in `configuration.md` for the
  detection and the escape) and `SLURM_JOB_ID` is unset; `next_action` is the
  node's exact `submit_job --job-dir --node-id --job-name --gpus 1 --script
  '<the call, --platform CUDA, no --device-index>'` (plus the policy's
  `max_time_limit`), or `wait_node` when the node is already queued/running
  (that node is not touched). `platform_unavailable`: the named platform
  (with `--device-index`) cannot create a Context in this process; the
  result lists the usable platforms and the rerun command.
  `gpu_allocated_platform_unavailable`: inside a job Slurm gave GPUs
  (`SLURM_JOB_GPUS` / `SLURM_STEP_GPUS` / `SLURM_GPUS_ON_NODE` /
  `CUDA_VISIBLE_DEVICES`) no GPU platform works (a container without
  `--nv`), so `auto` would run on the CPU; an explicit `CPU` is left alone.
  Inside its own job the queued node would be failed by the job's end
  anyway, so there it is failed with that code and the branch command.
  MDDataBench v5 qwen3.6-35b: 97 attempts integrated on the login node, 21
  sealed a node on a missing CUDA. `run_rounds --executor local` refuses
  `md_outside_allocation` before any segment (`--executor mps` only submits).
  The non-node calls inside `embed_in_membrane` (lipid-patch min/eq) are
  not checked.
- Declared conditions at run time: when `validate_node_execution_context`
  fails only on `condition_mismatch` and every mismatched key is a flag of
  the tool that the call did not already set to the declared value,
  `context_refusal` keeps the node pending and `next_action` is the same
  command with the declared values (`--nvt-time-ns 0.5`, replacing
  `--nvt-steps`; the `submit_job` form on a login node; `rerun_command`
  holds the bare rerun). Other context failures keep their old result
  (36 eq/prod nodes of MDDataBench v5 qwen were sealed for a declared
  length the bare command did not pass).
- `export_state_pdb(...)`: export a PDB by combining atom/residue records from
  `topology.pdb` with positions from `state.xml`. Useful for report artifacts
  and MDPrepBench `minimized_structure.pdb` submissions.
- `run_minimization(...)`: standalone post-topology minimization. In node mode
  topology inputs resolve from the `topo` ancestor, and the `min` node records
  `state`, `minimized_structure`, and `minimization_report` artifacts (and
  `wall_seconds`) for
  downstream `eq` nodes. Its `solute_heavy` default uses prep provenance to
  include structural solute components while excluding added solvent, ions,
  and membrane lipids. Without a component map, positional restraints
  recognize water aliases such as OPC and T5P by name and composition,
  including virtual sites. The same rule protects distance restraints
  and distance-based progress coordinates from accidental solvent selection.
  A single-atom residue with an ion alias such as `Cl-` or `MG2` also
  triggers this check. Its element identifies custom ions such as CHARMM
  `CAL` even when the exported topology no longer carries a charge field.
  This check also covers single-atom metals outside the ion catalog and
  monatomic residues with a nonzero formal charge.
  Use `resid` for a unique topology index if reused PDB residue numbers
  would select ions. Multi-atom ligands remain eligible.
  Every minimization (this node and the ten-iteration relaxation inside both
  topology builders) goes through `mdclaw/simulation/relax.py`:
  `minimize_robustly` runs a capped steepest descent while the largest force
  exceeds 1e5 kJ/mol/nm, then `minimizeEnergy`, and retries once from the
  starting coordinates if L-BFGS diverged. The report lands under
  `minimization.relaxation` (`steepest_descent`, `retried`, `diverged`).
- `run_equilibration(...)`: restrained equilibration with an NVT heating stage
  and optional NPT density stage. In node mode topology inputs resolve from the
  `topo` ancestor; omitted HMR and implicit-solvent settings inherit that
  topology, with a 4 fs HMR or 2 fs non-HMR timestep default. New DAGs should
  parent `eq` from `min`; the minimized state
  is then auto-resolved and coordinate minimization is skipped while low-
  temperature warmup remains in eq. Eq-chain restarts resolve from eq/prod
  ancestors. The node metadata records `md_seconds` (every `step()` call of
  both stages, retries included; minimization and Simulation builds left
  out), `wall_seconds` and `ns_per_day`: the throughput `submit_job` sizes a
  later production from.
  `temperature_kelvin` omitted runs at 300 K and is never inherited from a
  parent eq: an eq that restarts from an eq node which ran at another
  temperature must state it, and omitting it is refused before anything runs
  (`eq_restart_temperature_unstated`; pass the parent's
  temperature to keep it, or the new target). Inheriting would be the wrong
  rule here: after a deliberate hot stage (md-we's 500 K unfolding eq before
  the 340 K basis) a forgotten flag would silently stay hot. This is the
  temperature production inherits (see `run_production`), so a requested
  temperature is given here, once.
  Agents should prefer `nvt_time_ns` / `npt_time_ns` (CLI:
  `--nvt-time-ns` / `--npt-time-ns`) for user-facing duration requests;
  explicit `nvt_steps` / `npt_steps` remain available for low-level
  reproducibility.
- `run_sst2(...)`: one Simulated Solute Tempering 2 (SST2) walker as a
  `prod` node (`mdclaw/simulation/tempering.py`). The solute (an mdtraj
  `solute_selection`, cut at residue boundaries, or `solute_indices_file`)
  is REST2-scaled over `temperatures_kelvin` rungs while the rest stays at
  the reference temperature; rung moves every `exchange_interval_ps` are
  Gibbs draws over all rungs. The tempering runs in a separate process
  (`python -m SST2.driver` from the GPL-2.0 matsunagalab/SST2 fork, branch
  `mdclaw`, bundled in the runtime image and pinned by `MDCLAW_SST2_REVISION`;
  a development checkout is found via `sst2_home` / `MDCLAW_SST2_HOME`);
  MDClaw never imports SST2. Artifacts: `trajectory.dcd`, `energy.dat`, `state.xml`,
  `final_structure.pdb`, `tempering.csv` (step, rung temperature, per-term
  energies, effective weights), `tempering.json` (rung, ladder, running
  averages, weights, provenance), `solute_indices.json`, `sst2_driver.log`.
  Metadata carries `sampling_method: sst2` and a `tempering` summary (rung
  occupancy, rung changes, round trips, weights). `--continue-from` a
  completed `run_sst2` node restarts the same walker: its `tempering_state`
  sidecar and `state` are picked up automatically. `weights_file` (JSON list
  of rung free energies in kJ/mol) switches to a fixed-weight production
  stage; `scale_nonbonded=false` is the gREST dihedral-only mode;
  `charge_unscaled_indices_file` (JSON list, a subset of the solute) keeps
  those atoms' charges unscaled while their LJ epsilon and torsions are
  scaled (fork >= ba48461, an older driver is refused before it starts;
  the nonbonded decomposition then comes from unscaled Coulomb-only /
  LJ-only copies of the System; artifact
  `charge_unscaled_indices.json`, `tempering.charge_unscaled_atoms`);
  `pressure_bar` unset runs NVT. Stable codes: `sst2_not_installed`,
  `sst2_solute_required`, `sst2_solute_selection_invalid`,
  `sst2_solute_selection_empty`, `sst2_ladder_invalid`,
  `sst2_restart_missing`, `sst2_requires_pme`, `sst2_driver_failed`,
  `sst2_charge_unscaled_invalid`, `sst2_charge_unscaled_unsupported`,
  `sst2_ion_1264_unsupported` (12-6-4 topology; refused before the node begins).
- `run_metadynamics(...)`: one walker of well-tempered metadynamics on a
  centre-of-mass distance as a `prod` node
  (`mdclaw/simulation/metadynamics.py`, OpenMM's built-in
  `openmm.app.metadynamics`). The coordinate (`distance_cv`: `name`,
  `selection_group1`, `selection_group2`, resolved by
  `restraints.resolve_centroid_groups` with the same raw-coordinate /
  minimum-image rule as `distance_restraints`) is biased on a grid
  `[cv_min_nm, cv_max_nm]` with Gaussians of `bias_width_nm` and
  `bias_height_kj_mol` every `deposition_interval_ps`, well-tempered by
  `bias_factor`; harmonic walls (`wall_force_constant_kj_mol_nm2`) hold the
  coordinate on the grid. Several walkers share their bias through
  `bias_dir` (a directory outside the nodes; the first walker writes
  `metadynamics_manifest.json`, others must match it), exchanging files
  every `save_interval_ps` without synchronisation. Artifacts:
  `trajectory.dcd`, `energy.dat`, `state.xml`, `final_structure.pdb`,
  `collective_variables.csv` (+ `.meta.json`; bias energy and the distance
  per frame), `metadynamics.csv` (distance, bias, Gaussian height per
  deposition), `metadynamics.json` (grid, walker id, loaded walkers,
  visited range), `metadynamics_total_bias.npy`,
  `metadynamics_self_bias.npy`, `free_energy.csv`
  (`F = -(T+dT)/dT V(s)`), `runtime_system.xml`, `integrator.xml`. Metadata
  carries `sampling_method: metadynamics` and a `metadynamics` summary.
  `--continue-from` a completed node rejoins a shared `bias_dir` or, without
  one, starts from the parent's total bias (`restart_bias_file`).
  `temperature_kelvin` omitted in node mode is inherited as in
  `run_production`: the temperature of the node the walker starts from (the
  eq node, or the parent walker on `--continue-from`), 300 K when that node
  records none, when an explicit state file is not that node's state, and
  outside node mode; `temperature_kelvin_source` /
  `temperature_kelvin_inherited_from` are in the result and the metadata.
  The temperature is part of the walker manifest, so a continuation or a
  walker joining a shared `bias_dir` keeps it (before this, a no-flag
  continuation of a 310 K walker failed with `metadynamics_restart_mismatch`).
  `bias_height_kj_mol` is not rescaled with the temperature. Stable
  codes: `metadynamics_cv_invalid`, `metadynamics_grid_invalid`,
  `metadynamics_parameters_invalid`, `metadynamics_shared_bias_mismatch`,
  `metadynamics_restart_missing`, `metadynamics_restart_mismatch`,
  `distance_restraint_exceeds_half_box`.
- `run_production(...)`: production MD with topology-inherited HMR/implicit
  solvent, state/checkpoint persistence,
  DAG restart resolution, and timeline metadata (including `md_seconds`,
  `wall_seconds` and `ns_per_day`: integration time, whole tool call, rate). Refuses a hybrid (alchemical)
  topology ancestor (`hybrid_topology_production_blocked`, node left pending;
  `run_sst2` too) — lambda windows are the `fep` stage.
  Inside a batch job it stops before the job's deadline
  (`mdclaw/simulation/deadline.py`: `MDCLAW_JOB_END_TIME`, else Slurm's
  `SLURM_JOB_END_TIME`, else `scontrol show job`; the MD runs in
  report-interval chunks and stops when the next chunk would end within
  `MARGIN_SECONDS` = 120 s, or one chunk, of the deadline;
  `MDCLAW_DEADLINE_MARGIN_SECONDS` overrides). The node then completes with
  what ran at a frame boundary: `metadata.simulation_time_ns` is the length
  that ran, `requested_simulation_time_ns` the request,
  `remaining_simulation_time_ns` the rest, `stopped_reason` `time_limit`,
  and the `next` block of the node is the continuation
  (`create_node --continue-from`, `run_production --simulation-time-ns
  <remaining>`) rather than the analysis. A job that ends before a single
  step ran fails the node (`production_time_limit`). A rounds segment keeps
  its length (its driver owns the time budget). 015_antibody_1ahw r2 of
  campaign v4 put 3 ns into a 20-minute job and lost 1.9 ns to TIMEOUT.
  `temperature_kelvin` omitted in node mode is the temperature of the node
  the state restarts from: the eq node on a fresh eq -> prod, the prod parent
  on `continue_from` (rounds segments get their scheme's pinned temperature,
  `segments_run_at_kelvin`, from the driver instead; see `setup_rounds`).
  `_resolve_restart_temperature` (`mdclaw/node/inputs.py`) reads it from that
  node's `integrator_signature` — what the restart check compares, so an
  inherited value never trips it — else `metadata.temperature_kelvin` (SST2
  nodes record only their reference temperature), and never from a further
  ancestor: after a 310 K eq and a production explicitly at 300 K, the
  continuation keeps 300 K. With nothing to inherit (a node that records no
  temperature, an explicit `restart_from` matching no DAG ancestor) the run
  uses 300 K and says why in `warnings`; standalone runs use 300 K. The value
  is resolved before the declared-condition check, so a declared
  `temperature_kelvin` is compared with what will run, and `explain_node`
  shows it in `resolved_inputs` (`restart_temperature_kelvin`,
  `restart_temperature_node_id`, `restart_temperature_node_type`; the eq
  resolver fills the same keys). The result and the node metadata record
  `temperature_kelvin_source` (`inherited`, `explicit` or `default`) and
  `temperature_kelvin_inherited_from`. An explicit value different from an eq
  source still runs, reported in `warnings` and `restart_integrator_changes`;
  an explicit temperature or timestep different from a prod source's
  `integrator_signature` is refused before the node starts
  (`production_restart_integrator_mismatch`; it runs after the node-context
  check, so a node run directly stays pending while one that was submitted
  and marked queued is recorded failed and must be replaced; it used to
  fail the node after it had begun, with no code, and `run_rounds` retried
  it into `rounds_replica_unstable`). Why inheritance rather than a warning:
  in MDDataBench glm-5.3-flash 3cond `010_membrane_6kux` r3 the eq ran at
  310 K as asked, the production sbatch chained behind it with `afterok`
  omitted the flag and ran at the old 300 K default, and the soft warning sat
  in a `result.json` no agent was left to read (`docs/memo.md`, 2026-09-26).
  An unbiased run refuses a `random_seed` a completed unbiased sibling already ran from the
  same restart ancestor (`production_sibling_seed_collision`, node left
  pending): the effective seed derives from the seed and the ancestor's step
  count, so the run would repeat that trajectory exactly;
  `allow_seed_reuse=True` accepts it for a deliberate bit-exact replay.
  Biased runs (custom force, restraints, PLUMED, steering) integrate a
  different System and are not checked. Accepts an optional custom
  force / CV bias via `custom_force_script` (an autograd-backed
  `energy(positions, ctx)` wrapped in `PythonTorchForce`; upstream deprecated
  the TorchScript `TorchForce`, so this is the only route), plus
  `custom_force_parameters` (JSON dict → `ctx.params`). The bias is added to
  the System in a dedicated force group before the Simulation is built, and
  bias energy + optional CV values are logged to
  `collective_variables.csv` (+ `.meta.json`). See
  `mdclaw/simulation/custom_forces.py`.
  It also accepts `distance_restraints` as one JSON `list[dict]` for native
  harmonic atom/center-of-mass distances. Every entry requires `name`,
  `selection_group1`, `selection_group2`,
  `force_constant_kj_mol_nm2`, and `target_distance_nm`. This route uses an
  OpenMM `CustomCentroidBondForce` with per-bond parameters, physical elemental
  mass weights (independent of HMR), raw-coordinate evaluation for a distance
  inside one molecule and minimum-image evaluation between molecules (targets
  above half the box are refused with `distance_restraint_exceeds_half_box`),
  and the same collective-variable artifacts. It is
  mutually exclusive with `custom_force_script`; biased restarts require an
  XML state rather than a binary checkpoint.
  `steering_time_ns` optionally ramps those centers from measured input
  distances, with `steering_update_interval_ps=1` controlling a right-endpoint
  staircase approximation to a linear ramp. Use independent `prod` nodes
  labeled `steered_X` from a common eq, followed by `umbrella_X` via
  `continue_from` without the steering flag. XML + matching `steering.json`
  preserve interrupted progress; repeat the original schedule to resume.
  Metadata records schedule completion separately from actual target errors;
  the CV log includes applied centers. Analysis lineage collection stops at
  the steered/fixed boundary. See `skills/md-production/distance-restraints.md`.
  The same steering flags also work with `custom_force_script`: the unchanged
  `energy(positions, ctx)` function receives read-only `ctx.steering` containing
  `progress`, `initial_positions` and `initial_box`. It defines its own CV and
  schedule shape; no CV registry or callback API is required. The initial input
  is saved as `steering_initial.npz` and hash-checked with the script/parameters
  on restart. Completed custom steering continues with progress fixed at 1,
  including further umbrella extensions (`sampling_role=fixed_bias`). The CV
  log includes reserved `steering_progress`; CV metadata carries the protocol
  separately from user parameters. Ordinary scripts see `ctx.steering=None`.
  See `skills/md-production/custom-force.md` for an angular steering example.
  `plumed_file` selects the mutually exclusive, history-free PLUMED route.
  The original input, resolved runtime input, protocol, COLVAR and native log
  are node artifacts; `continue_from` inherits them without modifying parents.
  PLUMED drives its own per-step schedule; `steering_time_ns` validates its end,
  not a second clock. See `skills/md-production/plumed.md` and
  `docs/developer/plumed.md` for the supported subset and conda/container builds.

## `analyze/`

- `concat_trajectory(...)`: walks the selected production continuation chain
  oldest first, applies atom selection and stride, and writes combined DCD,
  reference PDB, selection JSON, and (when available) combined energy CSV.
  For DAG-resolved production inputs it also writes `frame_times_ns` from the
  aligned energy `Step` values and each prod node's `timestep_fs`; trajectory,
  energy, and timestep are collected in one lineage walk so skipped artifacts
  cannot shift their correspondence.
- `fit_trajectory(...)`: aligns trajectories without changing frame count;
  downstream analyze nodes retain the ancestor `frame_times_ns` artifact.
- `analyze_metadynamics(...)`: convergence of well-tempered metadynamics
  as one number and one figure (`mdclaw/analyze/metadynamics.py`). Parents
  are `run_metadynamics` prod nodes (one walker each, `production_chain`
  pools a parent's `continue_from` chain, `segment` takes the leaf).
  `state_a` / `state_b` are two disjoint ranges of the coordinate in nm; the
  Gaussians of every walker are merged in time, the profile
  `F(s, t) = -(gamma/(gamma-1)) V(s, t)` is rebuilt at `n_time_points` times
  and `dF(t) = -kT ln(int_A e^{-F/kT} / int_B e^{-F/kT})` is written as
  `metadynamics_delta_f.csv` / `.png` and `metadynamics.json`. `verdict` is
  `converged` when both states were visited and the drift of dF over the
  second half is below `drift_tolerance_kj_mol` (default 2.5); the number to
  report is `delta_f_kj_mol` with `drift_second_half_kj_mol`. Warnings:
  `walkers_unequal_residence` (walkers sharing one bias spend very different
  fractions of their time in A: a slow orthogonal motion) and
  `gaussian_height_not_decayed`. Stable codes: `metadynamics_inputs_missing`,
  `metadynamics_report_missing`, `metadynamics_report_invalid`,
  `metadynamics_walkers_incompatible`, `metadynamics_scope_unsupported`,
  `metadynamics_states_invalid`.
- `analyze_tempering(...)`: MBAR over the rungs of one or more `run_sst2`
  walkers (`mdclaw/analyze/tempering.py`). Parents are the walkers' prod
  leaves (one walker per parent; `production_chain` pools each
  `continue_from` chain, `segment` takes the leaf block; `comparison` is
  refused with `tempering_scope_unsupported`). From `tempering.csv` it builds
  the reduced potential of every recorded configuration at every rung,
  `u_m = beta_ref (sum_f lambda_m^f E_f + sqrt(lambda_m) E_pw)` (the terms
  lambda does not scale cancel), runs pymbar MBAR, and writes `weights.json`
  (the rung free energies `f_k` in kJ/mol, ready for `run_sst2
  --weights-file`), `tempering_frames.csv` (one row per DCD frame: walker,
  node, frame index, chain frame index, step, time, rung, temperature,
  log-weight and normalised weight in the reference ensemble), a
  `tempering_mbar.json` summary (`N_k`, `f_k` with errors, per-walker rung
  occupancy, round trips, on-the-fly weights and single-walker MBAR, ESS) and
  `tempering.png`. `verdict` is `weights_converged` when every rung was
  visited, on-the-fly and per-walker weights sit within
  `weights_tolerance_kj_mol` (default 2.5) of the pooled `f_k` and every
  walker made `min_round_trips` (default 5); otherwise `weights_drifting`
  with `verdict_reasons`. `discard_ns` drops a burn-in per walker,
  `fixed_weights_only` keeps only fixed-weight blocks, `row_stride` thins the
  report rows (frame rows are always kept). Walkers on one node must share
  ladder, reference temperature, solute and fractional terms
  (`tempering_walkers_incompatible`). Direct mode takes
  `tempering_report_files` (+ `tempering_state_files`, `output_frequency_ps`).
  The DCD frame count is read from the file header (no mdtraj plugin, whose
  stdout chatter would corrupt the CLI JSON). Codes: `tempering_inputs_missing`,
  `tempering_report_missing`, `tempering_report_invalid`,
  `tempering_walkers_incompatible`, `tempering_scope_unsupported`,
  `pymbar_not_installed`.
  Sampling convergence comes with every run: the observable (RMSD of the
  solute backbone, or `rmsd_selection`, to the start structure or
  `reference_pdb`, after superposing on the protein CA outside the solute,
  or `align_selection`; water and ions in a selection are refused) is
  computed per frame and added to the frames table as `rmsd_nm`.
  `sampling_verdict` is `converged` when the temperature walk passes (the
  weights verdict) and the reference-temperature distribution of the
  observable agrees between the independent runs and between the first and
  second half of the time (largest per-bin gap below
  `profile_tolerance_kj_mol`, 2.5, on the bins within 3 kT holding >= 5
  expected effective frames, and no run missing such a bin); one passing
  run gives `converged_single_run`; `not_assessed` when no observable could
  be computed. `tempering.png` draws each run's rung walk coloured by the
  observable next to the 300 K distributions by run and by half. With
  `state_a` / `state_b` (disjoint RMSD ranges in nm) it also follows
  dF(A - B) at T_ref in time, pooled and per run (`delta_f_verdict`,
  artifacts `tempering_delta_f` and `tempering_delta_f_plot`). Direct mode
  takes `trajectory_files` and `topology_file`. Codes:
  `tempering_states_invalid`, `tempering_observable_invalid`.
- `analyze_rmsd(...)`, `analyze_distance(...)`, and `analyze_q_value(...)`:
  write a CSV `time_ns` column only when a DAG-resolved `frame_times_ns`
  artifact exists. Direct and legacy inputs without it produce frame-only CSVs
  instead of assuming a fixed output cadence.

## `fep/`

Hybrid-topology free energy perturbation for one point mutation, pure OpenMM
(no Perses/OpenFE dependency). Research notes and the design rationale are in
`docs/research/fep-references.md`; the agent procedure is `skills/md-fep/`.

Both the hybrid and decoupled builders require a periodic cell for inputs
from a solv node or a matching solvation bundle. Missing dimensions leave
the topo node pending with `explicit_solvent_box_dimensions_missing` after
the mutation or ligand checks. A vacuum calculation can start directly
from a suitable unsolvated structure.

- `build_hybrid_system(mutation, ...)` (`topo` node, `mdclaw/fep/build.py`):
  parses `[CHAIN:]<wt><resseq><mut>` against the prep PDB
  (`fep/mutant.py`), models the mutant side chain (HPacker, PDBFixer
  fallback) and splices only that residue into a copy of the WT PDB, builds
  both end states with `build_amber_system` (under
  `artifacts/endstates/`; `endstate_builder="openmm"` uses
  `build_openmm_system` with `forcefield_xml` instead, for force fields
  outside the Amber catalog — the solvation box is written as a CRYST1
  record with the same 2 Å padding `build_amber_system` applies; prepared
  ligands are not supported on that path). In a periodic XML build the
  assigned water models of both end states must agree with each other
  and with any recorded or requested model. An unlabelled box with no
  model request takes the verified XML model. For a charge-changing mutation in
  a periodic box, `charge_correction="coalchemical_ion"` (default,
  `fep/coion.py`) rewrites one bulk water of the mutant end state into a
  counter-ion (parameters copied from an ion already in the System) before
  the merge, so the builder interpolates it through `fep_core`, the end-point
  check covers it, and both end states carry the same box charge; the
  molecule is tethered in force group 4. The result's `charge_correction`
  block carries `lambda_range` (= `phase_bounds`, where `fep_core` moves) and
  the `window_indices` inside it. Refuses with
  `fep_coion_parameters_unavailable` / `fep_coion_box_too_small` /
  `fep_coion_unsupported` rather than fall back; `"none"` runs uncorrected
  with a warning. `estimate_ddg` requires both legs to agree on it. Maps atoms (`fep/mapping.py`: backbone + CB core,
  plus the CB hydrogens that sit on the same site of CB in both end states — paired by position, not by name, so a
  mutant modelled with another chi1 keeps its orientation; everything else in the residue is a dummy in one state), fuses the two
  Systems (`fep/hybrid.py`), relaxes the appearing atoms at state B with the
  rest frozen, and checks that the hybrid reproduces both end-state energies
  at λ=0/1 (`endpoint_tolerance_kj_mol`, default 1; `platform` /
  `device_index` pick the OpenMM platform for these energies, `auto` = the
  fastest available). Writes the ordinary XML
  triple (the hybrid `topology.pdb` keeps the end states' Amber
  protonation-state / water names: `PDBFile` normalises them on load, so
  `restore_topology_resnames_from_pdb` puts them back on the loaded
  Topologies before the hybrid is derived) plus `hybrid_manifest.json` — the single record of the build
  (mapping, force counts, end-state files, relaxation and validation
  energies; the tool result and node metadata carry only a summary) — and
  `fep_protocol.json` (`n_windows` / explicit `lambda_schedule`, a strictly
  increasing list of lambdas from 0 to 1; five global parameters `fep_elec_old`,
  `fep_sterics_old`, `fep_core`, `fep_sterics_new`, `fep_elec_new`; phase
  bounds default λ=0.25/0.75, `phase_bounds="p1,p2"` moves the end of the
  decharge phase and the end of the steric swap, e.g. a longer decharge for a
  charge-changing mutation). Downstream `min`/`eq` treat the hybrid as a normal
  topology (λ=0 is the wild type); a `prod` node under it is refused at input
  resolution (`hybrid_topology_production_blocked`, the node stays pending —
  sampling on a hybrid is the `fep` stage). Charge-changing mutations pass
  with a warning. Codes: `fep_mutation_spec_invalid`,
  `fep_mutation_residue_not_found`, `fep_mutation_residue_ambiguous`,
  `fep_mutant_model_failed`, `fep_endstate_build_failed`,
  `fep_environment_mismatch`, `fep_mapping_failed`, `fep_unsupported_force`,
  `fep_hybrid_build_failed`, `fep_dummy_misplaced`, `fep_endpoint_validation_failed`,
  `fep_protocol_invalid`.
- `run_fep(...)` (`fep` node; parents `eq` or `fep`, `mdclaw/fep/run.py`):
  for each selected window (`lambda_indices`: all, `"0-6"`, `"0,3,7"`)
  restarts from the eq state, minimises briefly at the window's lambda (the
  appearing atoms were ghosts during eq, so solvent may overlap them), then
  runs `equilibration_time_ns` and `sampling_time_ns`; every
  `sample_interval_ps` it evaluates the reduced potential at **all** protocol
  windows (`u_kn` in kT, NPT adds pV) into `window_XX/energies.npz`. A NaN
  is retried at a halved timestep (`nan_retry.py`). `fep_windows.json`
  indexes windows → segment chains and is written before the first window and
  after every window (`"complete": false` until the last), so a sampling
  failure always reports an existing partial index (`indexed_windows` = what
  it lists, `sampled_windows` = what this node finished). No artifact holds an
  absolute path: the index and each `window_XX/window.json` are relative to
  their own directory, so a job directory can be moved. Extension (`fep`
  parent, exactly one)
  continues the parent's per-window states, chains its segments, and only
  accepts the parent's windows, ensemble and temperature; `restart_windows_file`
  does the same from an explicit (possibly partial) index, which is how a
  killed node's finished windows are recovered under a new node. Parent
  windows that are not re-sampled are carried into the new index unchanged
  (`carried_over_windows`). New runs need each window's `energies.npz` and
  the `state.xml` of any window they continue. A chain's leaf always
  lists every window. New indices record hashes of the base System XML
  and protocol, plus the dummy signature for mutation legs. Both extension
  and pooling check each contributing index against the same leg.
  Each new segment records hashes of its sample archive and restart state.
  The archive binds the state to the sampling conditions, System, protocol
  and window. Pooling counts a verified archive only once across copies.
  Older archives without hashes receive a warning and checks against the
  physical evidence still present. An old implicit HMR default can be
  reconciled in memory only with corroborating build, mass and timing records.
  Preserve the original files. Effective intervals and durations follow the
  executed steps. The `requested_*` fields preserve requested times. An
  unverifiable legacy duration leaves the cumulative duration unknown.
  New samples preserve `timestep_fs`, `equilibration_steps` and
  `sample_interval_steps` in the archive and segment record. Keep the
  original `window.json` with each legacy archive. A single frame alone
  cannot establish the split between equilibration and sampling.
  Mutation windows must progress from physical state A to B and match any
  explicit endpoint declarations, including in builds without hashes.
  Free-energy comparisons require finite inputs and valid restraint geometry.
  An unavailable uncertainty on an older report remains null with a warning.
  In node mode the DAG supplies the System, topology, protocol and initial
  state. A solvent protocol cannot replace a restrained complex protocol.
  New builds bind the protocol to the System XML hash. The manifest records
  hashes for the System, protocol and lambda schedule. Adding a Boresch
  restraint checks the parent System against its recorded hash first.
  Periodic NVT sampling requires the same box vectors throughout a leg,
  including the restart states. Equal volume alone is insufficient. The
  box may fluctuate under NPT. For older periodic NVT samples lacking
  `fixed_box_nm`, preserve each segment's `state.xml` alongside the
  energies so the tool can check its box against the recorded volumes.
  A legacy vacuum NVT segment can contain a placeholder box. Preserve the
  original System XML so extension and analysis can verify periodicity.
  Ensemble follows the eq node. NPT inherits its pressure and NVT stays
  NVT. Set `pressure_bar` to 0 to force NVT. The default timestep follows
  HMR, checked against the build records and solute hydrogen masses.
  Additional positional restraints are available only for mutation FEP.
  ABFE uses the complex leg's Boresch protocol.
  `restraint_atoms` (`solute_heavy`, `CA`, `backbone`, `heavy`) with
  `restraint_force_constant` (kJ/mol/nm², default 100) adds one harmonic
  positional restraint to the equilibrated coordinates that is identical in
  every window of the leg (it cancels in the reduced-potential differences
  but changes the ensemble, e.g. to hold a fold the mutation would loosen);
  an extension inherits the parent's restraint. Both extension and pooling
  require matching selection, force constant and `targets_sha256` over the
  selected particle indices and their reference positions in nm. A legacy
  restrained index without this evidence can still be analyzed alone. Argument
  and input-resolution errors are reported before the node starts (it stays
  pending). A fresh window with `equilibration_time_ns` below 0.05 gets a
  warning (the start minimisation cools the box). Trajectories are off by default
  (`trajectory_interval_ps`). Declared `lambda_indices` conditions are
  matched against the flag's own spelling. Codes:
  `fep_hybrid_topology_required`, `fep_lambda_index_invalid`,
  `fep_protocol_invalid`, `fep_windows_missing`, `fep_windows_incompatible`,
  `fep_parent_ambiguous`, `invalid_parameter_value`, `restraint_selection_empty`,
  `fep_sampling_failed`.
- `analyze_fep(...)` (`analyze` node whose parents are all `fep`, created
  with `analysis_data_scope: alchemical`; `mdclaw/fep/analysis.py`): merges
  the parents' `fep_windows.json` (protocols compared by content; temperature,
  pressure/ensemble and the positional restraint must match because `u_kn`
  carries pV/kT and the restraint is part of the Hamiltonian; same index
  across parents = pooled replicas; a segment listed by both a fep node and
  its extension child is counted once, with a warning), drops
  `discard_fraction` (0.1) of every
  segment, subsamples each segment separately to independent frames with
  `pymbar.timeseries` (segments are separate trajectories), pools, and runs
  MBAR. Writes
  `fep_result.json` with `dG_kj_mol` / `dG_error_kj_mol` (and kcal/mol),
  cumulative dG per window, per-phase contributions, neighbour overlaps
  (warning below 0.03), the overlap matrix and per-window sample statistics.
  Each adjacent window difference contributes once. If an interval
  crosses a phase boundary its contribution goes into `mixed_kj_mol`.
  A warning identifies those edges. An interval with no fully sampled
  step has no separate estimate. Unusable or conflicting phase definitions
  across parents leave the overall MBAR result available with a warning
  about the decomposition.
  The result and `fep_result.json` also repeat the leg's Hamiltonian record:
  `restraint` and `charge_correction` (`method`, `charge_change_e`, and for a
  co-alchemical ion its `lambda_range` / `window_indices`, copied from
  `hybrid_manifest.json`; `null` when no manifest is readable), so a leg can
  be judged on its own and an overlap dip can be placed inside or outside the
  co-ion windows.
  Extension and analysis validate the window index, sample matrix and
  any archived lambda index together. A file can belong to only one
  window. Repeated references within a window contribute once to MBAR.
  Correct a bad analysis option on the pending node. For incompatible
  completed parents, create a new analysis with compatible inputs.
  Direct mode: `fep_windows_files`. Codes: `fep_windows_missing`,
  `fep_windows_incomplete` (lists the unsampled indices),
  `fep_windows_incompatible`, `fep_analysis_failed`, `pymbar_not_installed`.
- `extract_tripeptide(mutation, ...)` (`prep` node whose parent is the
  protein's `prep` node, `mdclaw/fep/tripeptide.py`): the unfolded-state
  model. Cuts residues `i-flank..i+flank` of the mutated chain from the parent
  prep's `merged_pdb` (chain id, numbering and protonation variants kept),
  caps it with ACE/NME through `clean_protein` (`preserve_input_protonation`,
  `protonation_method` default `no-prediction`) and completes the node with the
  artifacts the `solv` / `topo` resolvers read from a prep (`merged_pdb`,
  `chain_identity_map`, `disulfide_bonds`, plus `fragment_pdb`). Metadata
  `leg_role = "unfolded"` (and `unfolded_model`, `derived_from_prep_node_id`)
  is how `estimate_ddg` and the envelope tell the legs apart. Warns on chain
  ends, peptide-bond breaks and CYX/CYM without their partner. Codes:
  `fep_fragment_prep_required` (no prep parent), `fep_mutation_*`,
  `fep_tripeptide_extraction_failed`, `fep_tripeptide_cap_failed`.
- `estimate_ddg(...)` (`analyze` node with
  `analysis_data_scope: comparison` over the two legs' `analyze_fep` nodes,
  `mdclaw/fep/analysis.py`): `ddG = dG(reference leg) − dG(comparison leg)`,
  errors in quadrature. `cycle="folding"` (default) names the legs `folded` /
  `unfolded` (positive = destabilising); `cycle="binding"` names them
  `complex` / `apo` (positive = weaker binding). The comparison leg is the
  parent whose prep ancestry carries `leg_role` (`extract_tripeptide` writes
  `"unfolded"`); otherwise `analysis_subjects` with the cycle's two leg names
  in parent order decide (`fep_leg_role_ambiguous` when neither). Before
  subtracting it checks mutation, lambda protocol (`protocols_equivalent`),
  force field, solvent type, water model, periodicity, HMR, temperature,
  ensemble and pressure of both legs
  (`fep_legs_incompatible`; the node stays pending) — a positional restraint
  may differ between legs and is reported per leg.
  Analysis results require a positive temperature and agreement with
  any recorded thermal energy. Two legacy mutation summaries with
  neither quantity nor sampling evidence can still be compared with a
  warning. A schema version alone does not establish that samples exist.
  A build-time manifest alone cannot establish a sampling temperature.
  A manifest that contradicts the sampled mutation, charge correction
  or dummy signature blocks comparison. Check both the explicit manifest
  and any adjacent `hybrid_manifest.json` when moving results. Both legs
  missing legacy ensemble metadata produce a warning. A known ensemble on
  just one leg is insufficient for comparison.
  Writes `artifacts/ddg.json` and records `analysis = "fep_ddg"` with ddG on
  the node; appends a study-log decision when the job's params carry
  `study_dir`. Direct (Python) mode with `folded` / `unfolded` result files
  writes to `output_file`, else `<study_dir>/evidence/`, else `outputs/`.
  Codes: `fep_ddg_scope_invalid`, `fep_ddg_parents_invalid`,
  `fep_leg_role_ambiguous`, `fep_legs_incompatible`, `fep_result_invalid`,
  `invalid_parameter_value`.
- Reporting (`mdclaw/evidence/reporting.py`): `fep` nodes are sampling
  stages like `prod` (`sampling_node_ids`, `fep_node_ids`, and the
  `production_frontier` used for replica checks include them), each subject
  carries an `alchemical` block (hybrid topologies, fep nodes, MBAR legs,
  ddG — recorded metadata only), and `citations.py` selects
  `Gapsys2015pmx` / `Beutler1994SoftCore` (hybrid topo), `Shirts2008MBAR` /
  `Klimovich2015Guidelines` / `Chodera2007Timeseries` /
  `Chodera2016Equilibration` (MBAR leg) and `Seeliger2010Thermostability`
  (folding cycle) from node metadata.

Absolute binding free energy of a ligand (`fep/abfe.py`, `fep/decouple.py`,
`fep/boresch.py`; procedure `skills/md-abfe/`, design notes
`docs/research/abfe-references.md`) reuses `run_fep` / `analyze_fep` unchanged:

- `build_decoupled_system(ligand, ...)` (`topo` node): one
  `build_amber_system` build (`--ligand-charge-method nagl|am1bcc` passed on;
  the charge model the ligand actually got is recorded as
  `hybrid_manifest.ligand_charges.model`, `nagl:<model file>` or `am1bcc` for
  a requested fit and NAGL's fallback alike, and `estimate_binding_dg` refuses
  legs whose models differ with `abfe_legs_incompatible`), then
  `decouple_ligand` rewrites the ligand's
  nonbonded terms under two of the five hybrid parameters — charges and the
  charge product of its 1-4 exceptions scale with `fep_elec_old`
  (electrostatics annihilated), ligand x environment LJ moves to a Beutler soft
  core under `fep_sterics_old`, ligand x ligand LJ stays at full strength in a
  second `CustomNonbondedForce` (sterics decoupled). `validate_decoupling`
  checks that the coupled state reproduces the built System and that the
  decoupled energy does not change when the whole ligand is moved onto another
  atom. The leg follows from the content: ligand alone -> `solvent`, with
  `fep_protocol.json` (18 windows: `--elec-lambdas`, `--sterics-lambdas`);
  anything else present -> `complex`, **without** a protocol
  (`metadata.fep.restraint_required`), so a `fep` node under it resolves to
  `abfe_restraint_required`. Refuses charged ligands before building
  (`abfe_charged_ligand_unsupported`, from the prep record, again from the
  assigned charges), covalent ones (`abfe_ligand_covalent`) and ambiguous
  selections (`abfe_ligand_ambiguous` with `ligand_candidates`). The manifest
  is registered under the `hybrid_manifest` artifact key (`kind:
  abfe_decouple`).
- `add_boresch_restraint(...)` (`topo` node whose parent is the complex
  leg's `eq`; `_ALLOWED_PARENT_TYPES["topo"]` gained `eq` and `["fep"]` gained
  `topo`, neither auto-resolved; the leg's `fep` nodes are children of this
  node and start from that `eq` state, and a `fep` node with no equilibrated
  ancestor resolves to `fep_equilibration_required`): runs 200 ps of the coupled complex from the eq state,
  `select_boresch_restraint` scores (N, C, CA) receptor triples against bonded
  heavy-atom ligand triples by the six coordinates' fluctuation in thermal
  widths, excludes theta outside [40, 140] degrees, refuses a loose pose
  (`abfe_restraint_unstable`). The selection uses a 2 fs integration grid.
  It rounds the requested number of frames and the steps per frame,
  with at least one step per frame. In `selection_run`, `sampling_time_ps`
  and `frame_interval_ps` are the executed times. New records also include
  `requested_sampling_time_ps`, `requested_frame_interval_ps`, `n_frames`,
  the integration grid and the step count. Older records stored only the
  requested times. Force constants must be finite and strictly positive.
  Anchor selection requires defined torsions in every sampled frame. For
  reduced periodic cells, a restraint also requires a unique nearest
  image consistent with OpenMM. Bulk ion exclusions use the shortest
  image. The ordinary topology builder's box restrictions still apply.
  Ligand bonds come from the System
  (`bonded_pairs`), since `topology.pdb` has no CONECT records. Re-issues the
  XML triple with one `CustomCompoundBondForce` scaled by the global
  `fep_restraint` (default 1) and writes the 24-window protocol (`restrain`,
  `decharge`, `decouple_sterics`; `--restraint-lambdas`). Protocols now name
  their parameters (`global_parameters`, `protocol_parameter_names`) and may
  name their `phases`.
- `extract_ligand(ligand)` (`prep` child of the complex's `prep`): the
  ligand's atoms and matching `ligand_chemistry` record. The parent chain
  map ties the selected copy to one complete atom range. Each new merge
  keeps its own map and chemistry alongside the PDB. Keep these files
  together, including the referenced ligand files. They are checked against
  the prepared PDB and ligand content before selection. Derived preparations
  publish offsets for the final coordinates after removing water clashes.
  Solvation preserves the selected solute prefix. Decoupling checks the
  projected residue address and ordered ligand atom names after alternate
  positions and virtual sites have changed the absolute numbering.
  When using a hash-verified solvated box directly, keep the original preparation accessible at the location in
  the solvation receipt. A shared author
  chain alone cannot distinguish copies. A unique ligand in a legacy prep
  with a generated Gemmi subchain label can still be matched after chain
  relabelling with a warning. The derived node carries `leg_role =
  solvent`. The receipt lists only the extracted ligand in
  `applied.facts.ligands`, using the author chain for its instance when available.
- `estimate_binding_dg(...)` (`comparison` analyze over two `analyze_fep`
  nodes; legs identified from each leg's manifest): `dG_bind = dG_solvent -
  dG_complex + dG_restraint - kT ln(sigma)` with the analytic Boresch term
  (`standard_state_restraint_free_energy`, 1 M) and
  `--ligand-symmetry-number` (refused as `abfe_symmetry_already_sampled` when
  the ligand turned in its site during the selection run, since the restrain
  phase already paid for that). `abfe_legs_invalid` / `abfe_legs_incompatible`
  otherwise. Both reports must give the same positive temperature. Any
  recorded thermal energy must agree. Compare the two shared phases after
  normalizing endpoint roundoff and check the actual protocol windows
  against their declarations when available. Both binding and mutation
  comparisons require a signed value in kJ/mol and check any kcal/mol
  counterpart for consistency. Writes `artifacts/binding_dg.json`,
  `analysis = "abfe_binding"`.

## `visualization/`

`mdclaw molstar-mcp` starts the persistent stdio MCP service in the selected
runtime. It is a transport entry point, not a DAG tool or JSON-result command.
It starts without files; `open_molstar_probe` selects an absolute host PDB and
optional DCD after connection. See [deployment](../agents/deployment.md#molstar-mcp-display).

- `serve_molstar(structure_file, trajectory_file=None, port=0, public_origin=None, stage="auto", wrap=True, max_frames=1000, fit=False)`:
  foreground Mol* viewer for PDB and matching DCD; rotation, zoom, playback,
  and frame seeking in Codex / Claude Code desktop Browser panes. Prints the
  ready URL to stderr; Ctrl-C stops it. Keeps the DCD on the host and reads
  only the requested frame (12 bytes/atom); never serves the whole DCD.
  Defaults to whole-molecule wrap; stage presets retain translucent water for
  preparation and remove water and ions for production, sampling at most
  1,000 frames.
  Protein-backbone average fitting is opt-in (`fit=True`).
  Binds loopback. Use SSH forwarding for a remote Mac; `public_origin` permits
  an existing authenticated HTTPS proxy's exact origin, without deploying or
  configuring it. No input or DAG changes. See
  [startup, host setup, and limits](molstar-viewer.md).
- `export_molstar_page(structure_file=None, trajectory_file=None, output_file=None, stage="auto", wrap=True, max_frames=1000, fit=False, title=None, max_bytes=8000000, job_dir=None, node_id=None)`:
  writes a self-contained Mol* playback page for Claude Code, which publishes
  it as an Artifact (Claude Code does not render the MCP viewer). With
  `--job-dir` and `--node-id` it picks that node's files and stage; a running
  production shows the frames written so far (`in_progress`), and a running
  stage without coordinates returns `molstar_node_not_ready`.
  Same `DisplayData` selection and presentation as `serve_molstar`; embeds the
  retained display frames, sampling production frames further to fit
  `max_bytes`, and loads Mol* 5.13.0 from jsDelivr with an SRI hash of the
  bundled build. Refuses with `molstar_page_too_large` when even sampling
  cannot fit. Read-only on inputs; no DAG changes. See
  [the Claude Code section](molstar-viewer.md#claude-code-self-contained-artifact-page).
- `render_structure_preview(...)`: PyMOL headless PNG rendering for PDB/mmCIF.
  `style="system_box"` is the assembled-system view used from `solv` onward
  (`overview` after `prep`, which has no solvent or cell): protein cartoon
  coloured per chain, lipids sticks, water a transparent surface, ions spheres,
  everything else sticks, and the periodic cell as a wire box drawn around the
  solvent and lipids — centring it on the whole system would let a protein
  leaving the box drag the box after it. It renders two axis-aligned
  orthographic views, `structure_preview_png` down x with z vertical and
  `structure_preview_png_top` down z, because one projection hides whatever
  lines up with it; other styles keep their own camera and one image. Only
  orthorhombic cells are drawn. The manifest reports the representations
  actually rendered, read back from PyMOL, so a fallback cannot make it
  disagree with the image
  structure artifacts. In node mode it resolves a representative structure
  artifact from the current node, parent, or ancestors, writes a ray-rendered
  preview PNG plus PyMOL script and manifest under `artifacts/previews/`, and
  registers `structure_preview_png` / `structure_preview_manifest` on the node
  (for terminal nodes, whose `node.json` is sealed, the attachment is recorded
  as an append-only `preview_registered` event that the resolvers also read).
  The executed Python script is `structure_preview_pymol_script`; the companion
  `.pml` preview is registered separately as `structure_preview_pymol_pml`.
  Styles include `overview`, `publication`, `ligand_site`, `membrane`,
  `solvent_ions`, and `topology_check`; the manifest records camera/view and
  representation choices for human review.
- `register_visual_review(...)`: register a best-effort visual QA review of a
  preview PNG as `visual_review_json`. The tool does not perform image
  understanding; a multimodal LLM or human reviews the PNG first and records
  coarse accident-check findings (`severity`, `recommendation`, `findings`,
  `limitations`). This is not scientific validation and high-severity findings
  request user confirmation without marking the DAG node failed.

## `literature/`

- `pubmed_search(...)`: PubMed search.
- `pubmed_fetch(...)`: article metadata fetch.

## `slurm/`

- `inspect_cluster(...)`: discover partitions, GPUs, and local policy. A
  partition that mixes GPU models reports `gpu_type: null` and lists them in
  `gpu_types` / `gpu_inventory` (nodes and GPUs per model) / `node_gres`
  (raw GRES and, when sinfo knows it, GresUsed per node) so a caller can pin
  `--gres gpu:<model>:N`; the text fallback (sinfo without the JSON
  serializer plugin) is announced in `warnings`. Every GPU entry of a node's
  GRES counts (`gpu:3090:1,gpu:a5000:1` is two models on one node,
  `node_gres[].gpu_models`). `gpu_inventory` and `node_gres` also sit at the
  top level, aggregated per physical node (a node in several partitions is
  counted once, as is `total_gpus`), with `gpus_total` / `gpus_used` /
  `gpus_free` per model and per node (`null` when the site reports no
  GresUsed); the mixed-partition warning carries the per-model summary.
  The output does not grow with the machine: above 32 nodes, host lists fold
  into Slurm ranges capped at 8 entries (`rk[0001-3000]`, `+N more`),
  `node_gres` becomes one row per distinct GRES string with node count and
  summed usage (`node_gres_grouped: true`), and `gpu_inventory` adds
  `nodes_with_free_gpus` / `free_node_list` so "where is something free" stays
  answerable without a per-node table. A 3000-node site returns < 6 kB.
- `submit_job(...)` accepts exactly one of `external` or `script`.
  For a new independent application, use
  `mdclaw submit_job --external '{"executable":"python","argv":["-m","train"],"paths":[]}' --gpus 1`.
  Declare all required shared files and directories in `external.paths`.
  An empty list declares none. Omitting the key uses legacy path-option
  inference before the first standalone `--`.
  Omit DAG fields, request Slurm resources explicitly and provide literal
  strings. A dollar sign or wildcard stays literal. Use a direct workflow
  command in `script` for an MDClaw stage with its original job and node.
  See [Slurm execution inputs](slurm-execution.md) for trust boundaries,
  file visibility, arrays, tracking and recovery.

  A linked node first receives the structural half of the run-time
  execution-context check (`node_structure_preflight`): every declared parent
  must be of a type the node's stage accepts and must not have failed, and a
  literal command's tool must run on the node's stage (`run_production` on an
  `eq` node is `node_type_mismatch`). Pending, queued and running parents
  pass, so dependency chains still submit; a job directory without
  `progress.json` is not judged. A violation is refused before sbatch as
  `node_execution_context_invalid` with the same `blocking_codes` and
  `next_action` the run-time guard gives (until 2026-09-28 a prod under a
  topo passed submission and failed only inside the job, after the agent had
  left). `submit_array_job` and `submit_mps_job` apply it per task.
  The `multi_gpu_device_index` refusal supplies a single-device
  `corrected_command`. For an array or MPS worker replace only that
  task's command. Preserve its ordered members and the original submitter.
  With a variable in the launcher or a leading shell assignment, follow
  the edit instructions in `next_action`. Re-quoting that prefix could
  change its meaning. A correctable condition mismatch can be fixed on
  the same pending node even when a complete rewrite is unavailable.
  A literal `run_production` command is also sized against the job's
  `--time-limit` (`production_time_budget`): the parent eq/prod's measured
  `ns_per_day` on the same platform family, plus its setup overhead (at least
  120 s) and the deadline margin, give an estimate; one that does not fit is
  refused as `production_exceeds_time_limit` with `time_budget` (segments and
  `segment_ns` for a `--continue-from` chain, or a `--time-limit` that fits);
  a pending parent or another platform family gives no estimate.
  A packed MPS worker runs its members in order. Its estimate adds the
  measured MD and setup costs of those members, with one deadline margin
  per worker. Concurrent workers each get the job's wall time. A missing
  rate contributes no estimate (`null` in the multi-member cost table).
  Treat a partial estimate as a lower bound on accounted work. A suggested
  retry preserves the packing options and raises the MPS time limit.
  Requests follow sbatch units. For example, `10:00` requests ten minutes
  and `10:00:00` requests ten hours. Use three fields for clarity.
  The cluster policy's legacy two-field maximum is still hours and minutes.
  Estimates use the requested limit. Avoid `--time-min` for fixed-length
  segments since it lets the scheduler shorten the allocation.
  A node-linked submission writes `#SBATCH --comment=mdclaw:<intent>`. When
  sbatch's answer is lost (`Socket timed out on send/recv operation`, an
  unreachable controller, a client timeout) the queue is searched for that
  marker for up to `MDCLAW_SLURM_CONFIRM_SECONDS` (30 s): a job found is the
  submission (adopted with a warning); none found answers
  `slurm_submit_uncertain` and keeps the node's reservation, so a second
  `submit_job` is refused until `check_job --job-dir J --node-id N` settles
  it (010_membrane_6kux r3 of campaign v4 resubmitted on the generic
  `unhandled_error` advice and two jobs computed the node). Every other
  definitive sbatch rejection is `slurm_submit_failed` and frees the node.
  An interrupt during submission or queue lookup also keeps the reservations.
  An unknown positive client exit requires the same check unless the
  diagnostic confirms rejection, for example an invalid partition.
  DAG arrays and MPS jobs also retain reservations when the reply is missing
  or lacks a job ID. The comment identifies the submission and each
  reservation identifies its array task or packed slot. Follow the
  returned `check_job` commands before retrying. A delayed worker cannot
  run on the strength of an unresolved or withdrawn submission.
  External jobs and external arrays have no reservation. If the reply is
  lost, look up the comment in `squeue --me -o '%i %k'` and check accounting
  before retrying. Use the Slurm ID for follow-up.
  Within a submission, all tasks of each DAG use the same index and
  member records for structure and dependencies. A parent can finish
  while the checks run. Its current node record supplies the status and
  allocation together. If the index, registered settings or a required
  member cannot be read, inspect storage and retry (`progress_unreadable`).
  A repair directory without an index or sampling records retains the
  existing checks on the node alone.
  Automatic rounds supply immutable argv. Handwritten jobs supply a command
  or script file. Both feed fixed invocations to the CLI parser before
  sbatch (`mdclaw/slurm/script_check.py`). What the CLI would
  refuse is refused as `script_arguments_invalid` with argparse's own message
  (until 2026-10 it was swallowed: "Cannot validate production CLI before
  submission: 2"), `suggestions` per unknown argument and, when every fix is
  unambiguous, `corrected_command` in `next_action`: `--nvt_time_ns` ->
  `--nvt-time-ns`, `--duration-ps 1` -> `--simulation-time-ns 0.001`,
  `--simulation-time-ns 100ps` -> `0.1`, submit_job options (`--gpus`) and
  create_node options (`--continue-from`) dropped from the script,
  `--timestep-fs` dropped from `run_minimization`; an ambiguous one
  (`--equilibration-time-ns`) names its candidates only. Also refused there:
  an unknown tool (`mdclaw slurm ...`), a workflow tool without
  `--job-dir/--node-id` (corrected with the submission's node) or with
  another job/node than the submission's, `--job-dir/--node-id` on a
  standalone helper. Example text -- a bare `...`, `<job_dir>`, `<node_id>`,
  `[--dependency afterok:<job>]` -- in `--script` or `--dependency` is
  `script_placeholder_unfilled` (filled from the submission when known).
  For a linked node, `condition_preflight` (`mdclaw/slurm/condition_check.py`)
  compares the node's declared conditions with the values the command will
  use -- its arguments, the tool's defaults and, for `run_minimization` /
  `run_equilibration`, the completed topo ancestor it inherits HMR, implicit
  solvent and the timestep from (so an omitted `--nvt-time-ns` is 250000
  steps: 1 ns at 4 fs, 0.5 ns at 2 fs) -- with the runtime comparator. A
  mismatch is `node_execution_context_invalid` / `condition_mismatch` with the
  command plus the flags giving the declared values in `next_action`
  (verified to match before it is offered; a declared `ensemble` is met
  through `--pressure-bar`). Keys that depend on a parent that has not run
  are `deferred_conditions` (an omitted production `--temperature-kelvin`,
  pressure, membrane state); a declared key the tool never reports under that
  name or unit (`total_time_ps`, `simulation_time_ps`; the vocabulary is read
  from the `actual_conditions` literal of the tool's source) is refused as
  `condition_missing` with `unreported_conditions` and a `next_action` that
  abandons the node and recreates it with the reported key, unit-converted
  (`{"simulation_time_ns": 100.0}`). A `prod` node whose script cannot be
  read is `skipped` (a warning); the runtime guard remains authoritative.
  The dependency (`mdclaw/slurm/dependency.py`): for each unfinished parent
  (and `dependency_node_ids`) of a linked node, a parent queued or running as
  a Slurm job and missing from `--dependency` is added as `afterok:<its
  slurm_job_id>` (`dependency_added`, a warning; the returned `dependency` is
  what the job carries); a parent that was never submitted is
  `parent_not_submitted` (`next_action` lists the order to submit the chain
  in; a parent running outside Slurm is told to `wait_node`, a preparation
  stage to finish on the login node); a job of a node that is neither an
  ancestor nor of the node's own stage is `dependency_not_parent_job`
  (siblings may be chained to serialise them); an afterok on a job that
  already ended FAILED / CANCELLED / TIMEOUT / ... (read-only `squeue --me`
  then `sacct`), or COMPLETED without completing its node, is
  `dependency_unsatisfiable` with the parent's recovery (a node still queued:
  `update_workflow_state --clear-slurm-metadata` and resubmit; a running one:
  `check_job`, then a new node). An unparseable or `?` (OR) spec is never
  rewritten (`parent_dependency_missing`).
  Paths (`mdclaw/slurm/paths.py`): the output directory, the working
  directory, the job directory and the script's `--*-dir` / `--*-file`
  values must be visible from a compute node; one under `/tmp`, `/var/tmp`,
  `/dev/shm`, `/run/user`, or on a memory filesystem (`tmpfs`/`ramfs` by
  `/proc/self/mounts`, which also catches a typo directory created on an
  agent sandbox's tmpfs root), or a `--job-dir` that does not exist, is
  `submission_path_not_shared`. `MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS=1` lifts the
  host-local check for a single-machine Slurm.
  CUDA and OpenCL request a GPU. Single jobs and arrays receive one
  automatically when no allocation was specified. A supplied GRES takes
  precedence and must include a positive GPU count for a GPU job. Bare
  `gpu` means one per node. The allocation also sets MPS distribution. MPS
  requires one CUDA stage per task or one direct ordered segment batch.
  Local `run_rounds` inherits the scheme's device and platform unless
  explicitly overridden. MPS assigns devices to its workers.
  Use the submission fields for allocation, dependency, working directory
  and task selection. Do not override them in `extra_sbatch`. Alternate
  per-GPU, per-CPU, per-task and TRES resource requests belong outside
  this field. For a scheme-owned segment with conflicting conditions,
  inspect the scheme and use `run_rounds`. A different set of conditions
  requires a new scheme. If the time budget is too short, raise
  `run_rounds --executor mps --mps-time-limit` for the whole batch. Leave
  the member nodes intact. The generated header ends before environment
  setup and the payload.

  **Handwritten job compatibility** (single, array and MPS)

  - Use a direct command with fixed words, for example
    `mdclaw --job-dir jobs/main --node-id prod_001 run_production --json-input '{"platform":"CUDA","simulation_time_ns":1}'`.
    The final JSON object supplies the entire tool payload. Include all
    intended tool parameters in it. Keep global context before the tool.
    Programmatic rounds use argv internally. The public `script` and
    `tasks[i].command` formats remain strings.
  - Literal `python -m mdclaw._cli`, known launcher forms such as
    `srun -n 1`, static functions called by name (including a complete
    `"$@"` word forwarding fixed arguments), pipelines, redirections and
    substitutions with fixed calls share CLI, device, target and condition
    checks. The checker inspects potential calls without running the
    script. A definition alone, a comment or a log is not a GPU request.
    Keep calls within the static scope of the definition. A function
    defined inside another function cannot be used after the outer call.
    Unknown argument counts are fine as data in `python worker.py "$@"`
    or `printf "%s" "$@"`. They cannot select an executable or supply
    MDClaw arguments. Keep directory changes out of MDClaw payloads.
    For local `run_rounds`, the recorded stage arguments must be a JSON
    object even when both resource selectors are supplied explicitly.
    Older records without the field still use defaults.
  - The previous checker tried to predict mutable function bindings,
    EXIT handlers, array evaluation and conditional flow. Submissions
    involving these constructs and MDClaw now require a rewrite. This also
    covers indirect dispatch such as `set -- f` followed by `"$@"`, protected
    functions followed by `unset`, dynamic arguments (including a quoted
    platform variable), nested interpreters, and wrappers with ambiguous
    options or directory changes. `script_arguments_invalid` includes a
    `next_action`. Replace dispatch with the direct command above and
    give each task a distinct node. Explicit GPUs do not override this rule.
  - Use one module, activation, assignment or export statement per line
    in `environment`. Use literal export names such as `export OMP_NUM_THREADS=1`.
    Put the workload in the payload. Keep Slurm job and array identifiers
    and the MPS slot intact. A linked job must inherit the scheduler
    environment. With a configured image, compound payloads run
    inside the image using Bash. A custom container invocation requires
    `allow_container_command`, which still leaves the other checks in force.
  - For manual external workloads the checker locates the executable first.
    Application arguments such as `--platform`, `--device-index`,
    `--node-id` and `--json-input` do not identify an MDClaw stage.
    Request Slurm resources explicitly. Shared paths (including literal
    `--job-dir` and `--*-file` values), environment and container rules
    still apply. External tasks can use single jobs and arrays. MPS
    requires a verifiable CUDA stage for each task or ordered batch.
  - Examples include `mkdir -p results && ./train --platform cuda`,
    `srun -w node python worker.py "$X"` and a simple forwarding function
    such as `f() { worker --dest "$@"; }; f test`. External programs can
    use `&&` and `||` when all sides are fixed and independent of shell
    functions. Simple external calls in an `if` or `for name in ...`
    body follow the same rule whether they follow a keyword or a newline.
    Conditional MDClaw execution or binding is ambiguous.
    For mixed workloads use separate lines with unconditional, literal
    MDClaw calls. Only those calls supply stage parameters.
  - Keep launcher subcommands literal. Quote scalar operands such as
    `srun -n "$SLURM_NTASKS" python train.py`. A slice or an unquoted
    expansion can supply an unexpected executable. If option widths
    are unknown, move placement to submission options. Keep functions
    self-contained. A separate opaque command may change their bindings.
    Put complex external processing in a file and invoke it by path.
    The contents of installed programs, module definitions, activation
    files and external scripts are trusted. Keep MDClaw invocations
    visible to the checker. An unrecognized wrapper carrying another
    command or an embedded CLI reference can still be refused. Give a
    shell interpreter a fixed script file, never an inline command or
    file descriptor as its program. For Python, use a regular application
    file or a literal module name. A second module selector naming the
    CLI, CLI source files, dynamic inline code and programs read from
    standard input cannot establish a verified stage. Supply a literal
    filename when passing arguments or redirecting input. A standalone
    Python filename with a fixed prefix and a variable suffix can still
    be used without arguments or redirection. An ordinary data
    argument or a constant print does not select a module. A project
    directory named `mdclaw` alone is data. Combining a possible entry
    point with a registered tool name or forwarding a variable command
    can be ambiguous. Prefer literal external argv for independent work.
  - For external arrays, correct the indicated `tasks[i].external` object.
    For a rejected DAG array or MPS entry, edit the indicated
    `tasks[i].command` in the same submission. Preserve the ordered node
    mapping and any surrounding setup. Use `corrected_command` for the
    affected invocation only. An external workload with no verifiable
    CUDA stage can use an array with explicit resources.
    Preflight reads scheme defaults at submission time. Keep those settings
    and the scheduler environment unchanged until the job starts.

  Before sbatch, the container runtime is resolved to an absolute path on the
  worker search path (`MDCLAW_SLURM_PATH`, else the launcher's host PATH when
  readable, else PATH) and written into the script
  (`resolve_container_runtime`); when it cannot be resolved (a submission from
  inside the image), the script keeps the bare name and its preamble sources
  the node's `/etc/profile` (and the module init) first
  (`_container_runtime_preamble`). Inside an image that is the expected case
  and is said in `notes` ("do not cancel it"), not `warnings` (kimi 023 r3
  read the warning as an error and cancelled its own job); outside an image
  it stays a warning. A configured absolute `--runtime` that does not exist
  is refused outside an image (`container_runtime_not_found`, `next_action`:
  a bare `--runtime singularity`, never the refused path again); inside an
  image, where host binaries are not mounted, it is used unchecked with a
  note. `configure_container --runtime` pins the binary or its command name.
  Each submitted task carries the [validated mount plan](slurm-execution.md#container-mounts)
  used to write its runtime command. A bind source that does
  not exist here is `container_bind_missing` (`next_action` keeps the
  configured binds that do exist); a missing `--*-dir` of the script whose
  parent exists is created first for eligible script options. External
  argv never triggers directory creation for a bind. A GPU job (`gpus > 0` or a gpu `gres`)
  under Singularity/Apptainer whose flags lack `--nv` gets `--nv` for that
  submission with a `container_gpu_flag_added:` warning. A partition copied
  from sinfo with its default mark (`gpu*`) is submitted as `gpu` (warning).
  For single, array and MPS submissions use the returned `script_file`
  to inspect that attempt. The script is written exclusively per attempt,
  even if an output directory and job name are reused. Existing script
  paths remain readable.
- `submit_array_job(...)` accepts either all external tasks or all DAG tasks.
  Use `--tasks '[{"external":{"executable":"./solver","argv":["a b"],"paths":[]}}]'`
  with explicit resources for independent work. External tasks have no DAG
  fields. Each DAG task maps a command to a node. The array parent id is returned as both `parent_job_id` and
  `slurm_job_id` (the latter is what `submit_job` returns, so
  `--dependency afterok:<slurm_job_id>` reads the same field for either).
  For MDClaw stages it shares the same `--platform`-driven GPU autodetection as
  `submit_job`; a single GPU-platform task command flips the whole array to
  `--gpus 1`, and it applies the same container-command guard.
  Each DAG task also receives the same script, condition, dependency and path
  checks before any task is submitted (refusals prefixed `tasks[i]: `);
  `condition_preflight` is indexed by `task_index`, and parents' jobs missing
  from the one `--dependency` of the array are added to it.
- `submit_mps_job(...)`: run several DAG nodes concurrently on one GPU
  allocation under NVIDIA MPS (Multi-Process Service). If the process
  cannot hold all registration locks at once, `mps_file_descriptor_limit`
  asks for a smaller submission or a larger file limit before sbatch.
  Takes only the DAG form of the
  `tasks` list from `submit_array_job`; one sbatch job holds `gpus` whole GPUs
  (default 1), starts a per-job MPS control daemon (private
  `CUDA_MPS_PIPE_DIRECTORY` under `$TMPDIR`, logs next to the job's), exports
  `CUDA_MPS_ACTIVE_THREAD_PERCENTAGE = 200 / tasks_per_gpu` (NVIDIA's rule
  for OpenMM, overridable), launches every task in the background round-robin
  over `CUDA_VISIBLE_DEVICES`, waits, stops the daemon, and exits non-zero if
  any task failed. Each task must select CUDA in its effective arguments
  (`--json-input` takes precedence over separate flags)
  (`mps_task_requires_cuda_platform`); more than 16 tasks per GPU is refused
  (`mps_tasks_per_gpu_exceeded`), more than 8 warned. `cpus_per_task` defaults
  to `cpus_per_sim` (2) per task. For packed rounds, the driver supplies
  `batch_node_ids` in execution order, starting with the tracked node.
  The command must name exactly those nodes once each in that order.
  Workers check the job and slot even for a single member, plus the registered
  list for a batch. A clean container receives the worker's MPS pipe, active
  thread percentage and device mask when set. Submission holds each leader
  until all leaders have durable registrations. A partial registration revokes
  the group. A per-attempt file under the output directory records ordered
  slots, members and the registration decision. Preserve these files along
  with the job directories. When the submitter dies, a worker with access
  to the group or a node-directed `check_job` can finish registration.
  Resume a round through `run_rounds`. For standalone tasks with no tracker
  entry use `check_job --job-dir ... --node-id ...` from a host that sees
  the entire group. After registration, interrupted tracker bookkeeping
  leaves the workers authorized. Each tracked node is stamped with the shared
  `slurm_job_id`, `slurm_parent_job_id` and its `slurm_mps_slot`, and its own
  `<job_name>_<id>.task<slot>.out/.err`; the tracker carries one record per
  node under the same job id (`mps_slot`, `job_stdout_log`/`job_stderr_log`
  for the wrapper's logs). `check_job` reflects the job state onto every
  packed node, using each slot's own stderr as failure evidence, and
  `list_tracked_jobs --sync` queries Slurm once per job id. Container wrapping
  binds each task's `job_dir` plus `$CUDA_MPS_PIPE_DIRECTORY`. Same policy,
  partition, container, `--nv`, script/condition/dependency/path checks as `submit_array_job`.
  Rationale and GB200 measurements: `docs/memo.md` (2026-09-16).
- `check_job(...)`: query squeue → scontrol → sacct, sync SLURM state and
  reflect failures into linked nodes. Returns `state_source` and `checked_at`.
  `--job-dir J --node-id N` without `--job-id` checks the node's own
  submission and first settles a lost sbatch answer (`slurm_submit_uncertain`):
  the queued job carrying the submission's marker (`--comment
  mdclaw:<intent>`) is adopted — stamped on the node, tracked, then checked
  (`adopted_slurm_job_id`) — or, when the queue was listed and holds none,
  the reservation is cleared and the node is free again
  (`slurm_submit_not_found`, state `NOT_SUBMITTED`); an unanswered queue
  leaves the reservation (`slurm_status_unavailable`). A worker that starts
  before the submitter receives its job ID waits through the submitter's
  queue confirmation window and final query. The job ID must still match.
  If submission stopped after stamping an MPS leader but before publishing
  its tracker record, a node-directed check can recover the record and
  release that submission's pending followers once Slurm confirms the
  job has ended.
  If a worker seals a node after a refusal, `next`, `trace_failure` and
  subsequent CLI attempts reconstruct the recorded branch from the current job directory. For
  example, retained waters in an alchemical input require a new prep from
  the source. A terminal Slurm state
  never fails a `running` node whose owner record names another live job or
  process (`_live_owner_elsewhere`): the duplicate's end is an event only.
  Missing/expired records return `slurm_status_unavailable`, never inferred
  completion; `last_observation`, when present, is historical, not current.
  For a `RUNNING` job linked to a `fep` node it adds `time_budget`
  (`fep_time_budget`: windows done / total, mean measured wall time per window
  from `fep_windows.json`, estimated remaining vs. time limit left, from the
  tracker's `time_limit` and Slurm's elapsed time) and a `time_limit_risk:`
  warning when the remaining windows will not fit; `list_tracked_jobs --sync`
  repeats that warning.
  When squeue answers, no longer lists the job, and a non-terminal node still
  carries that job id, the code is `slurm_job_vanished` with `stranded_nodes`, `stderr_tail`, and a `--clear-slurm-metadata` `next_action`;
  the node is reported, never sealed on that inference.
  `reason` carries Slurm's pending/held reason (`Priority`, `Resources`,
  `JobHeldUser`, `launch_failed_requeued_held`, ...) from `squeue --json`,
  the text fallback (`%r`) or `scontrol` (`Reason=`), so a caller can tell a
  held job from one that is merely waiting.
- `list_jobs(...)`, `cancel_job(...)`, `check_job_log(...)`: operational
  helpers.
- `set_policy(...)`, `show_policy(...)`: resource policy management.
- `list_tracked_jobs(...)`: read `.mdclaw_jobs.jsonl` history and optionally
  sync state. Records are replicated to the cwd, `output_dir`, and `job_dir`
  trackers (or the single `MDCLAW_JOBS_FILE`); reads de-duplicate and updates
  touch every copy. `--sync` returns `stranded_jobs` / `warnings` for
  `slurm_job_vanished` jobs.
- Submitters append a `container_not_configured:` warning when an `mdclaw`
  payload has no container config and no `environment` while the submitting
  mdclaw itself runs from an image (`uncontained_mdclaw_warning`).
- `configure_container(...)`: configure Singularity wrapping for SLURM jobs.
  Put files and directories in `bind_paths` as `src[:/dest[:ro|rw]]`.
  Conflicting destinations and redirects of required paths fail before
  reservation. Move mounts out of `extra_flags`. Unsupported switches and
  incomplete arguments give `container_extra_flags_invalid`.
  Use `--extra-flags=--nv` for GPU passthrough. The invalid `-nv` flag is
  rejected with `container_extra_flags_invalid` when configuring or submitting
  a container job (including arrays), also for previously saved settings.
  `source_mode` chooses which mdclaw the compute node runs. `image` (default)
  runs the package baked into the `.sif`, so a queued job is unaffected by later
  edits to a checkout. `overlay` binds the checkout and puts it on `PYTHONPATH`,
  matching what `bin/mdclaw` already does on the login node -- use it while
  developing, or a fix reaches the login node but not the job it submits.
  Overlay needs a checkout or plugin install (a directory holding both
  `bin/mdclaw` and `mdclaw/`); it is refused with
  `container_overlay_source_unavailable` where the package lives in
  site-packages, because binding that would replace the image's dependencies
  with the host's.

## `node/`

- `create_node(...)`: create a DAG node. `continue_from=<prod_id>` is restricted
  to production continuation and records explicit extension intent. Analyze nodes
  require `conditions.analysis_data_scope`; comparison analyses also require
  explicit subjects and mapping. Declared `conditions` of the other stages are
  screened against the keys the node type's stage tools report
  (`node/condition_vocabulary.py`, read from the tools' `actual_conditions`
  literals): a key none reports is refused with `condition_key_unknown`
  before anything is written (`accepted_condition_keys`,
  `suggested_conditions` with keys renamed and values converted to the
  reported unit, e.g. `total_time_ps: 2500` -> `simulation_time_ns: 2.5`, and
  the corrected command in `next_action`); curated aliases (`chains`,
  `chain_ranges`, `force_field`, `buffer_distance`, ...) are recorded under the
  reported key with a warning. `source` and `analyze` are not screened. A
  parent id that is not in the job (`--parent-node-ids eq`) answers
  `referenced_node_missing` with the ids of that type
  (`candidate_parent_node_ids`) and the command with the frontier one. When `parent_node_ids` is omitted, the
  canonical forward parent auto-resolves from the current completed frontier
  (the single completed leaf of the preferred parent type) and is reported as
  `auto_resolved_parent`. In canonical study jobs, ambiguous or empty frontiers
  return `node_context_required` plus candidate parents without creating a
  node; bare repair job directories keep the legacy parent-less behavior.
  Every explicit parent is checked against the parent-type table
  (`_ALLOWED_PARENT_TYPES`) at creation, not only when the stage tool runs:
  a `prod` under a `topo` answers `parent_type_invalid` with the allowed
  types, the stages the parent still needs, and a `next_action` naming the
  open leaf of the right stage (004_membrane_5zkb r3 of campaign v4 created
  min, eq and prod all under `topo_001` and learnt of it only inside the Slurm
  job). An `eq` under a `topo` that already carries a `min` answers
  `eq_parent_should_be_min` (the live tip of the min chain is the candidate);
  `topo -> eq` stays legal for DAGs without a min, with an `eq_parent_is_topo`
  warning in study jobs. `analyze` keeps `analyze_parent_invalid_type`.
  Failure returns carry a stable `code` (e.g. `invalid_node_type`,
  `source_already_exists`, `analyze_parents_mixed`, `referenced_node_missing`).
  A validation refusal before execution can leave the node pending.
  If a reserved stage fails after `begin_node`, it records the failure before
  releasing ownership. Use `trace_failure` and branch from the failed node's
  parents. Successful creation returns a `next_command`
  pointing to the read-only `explain_node` preflight for the new node.
  Python drivers that create many nodes under one naming rule pass the
  private `_node_id` (a structured id `<type>_<scope>_<letter><4 digits>...`,
  e.g. `prod_h3flip_r0013_w0050`; `node_id_invalid` / `node_id_exists`);
  it is never a CLI flag. Parent candidates in `parent_required` are capped
  at `ID_LIST_CAP` entries (`candidate_parent_count` carries the total).
- `inspect_job(...)`: read-only summary of node statuses, leaves, unfinished-node
  claims/open needs, warnings, and the progress index for weak-agent re-entry.
- `wait_node(...)`: read-only polling helper for long-running nodes. It waits
  for a node to reach `completed` or `failed` and reports timeout with a
  structured `node_wait_timeout` code instead of encouraging duplicate branches.
- `explain_node(...)`: read-only node details plus execution-context validation
  and auto-resolved inputs for a candidate node. Top-level `blocking_codes`
  unions `validation.blocking_codes` with the input-resolution code
  (`hybrid_topology_production_blocked`, ...); when the context is valid but
  inputs cannot be assembled, `next.action` is `blocked` rather than `run`.
- `trace_failure(...)`: read-only failed-node
  diagnosis. Reads `metadata.errors`, the latest failure artifact, recent
  events, and parent/dependency status, then returns `recovery_options` and
  `next_commands` for explicit branch creation.
- `begin_node` (every stage tool's first write): claims the node with the
  owner record `nodes/<id>/owner.json` (`mdclaw/node/owner.py`: host, pid,
  Slurm job, heartbeat kept fresh by a daemon thread until the node completes
  or fails). A node whose record names another live process — a duplicate
  Slurm job, 010_membrane_6kux r3 of campaign v4 — is refused with
  `node_already_running` (the CLI maps `NodeAlreadyRunningError` to it and
  neither fails the node nor records a failure on it; `run_equilibration`
  and `run_minimization`, whose `begin_node` sits inside their generic
  `except`, re-raise it and `NodeSealedError` instead of failing the node);
  a dead owner's node is taken over; a record this
  process or one of its ancestors wrote (an in-process rounds driver, also
  when it runs the tool through the launcher) is kept. Slurm's terminal
  report of a job other than the owner's never seals a `running` node.
- `update_workflow_state(...)`: unified writer for node status (`--node-id` +
  `--status`) and/or job-level params (`--params`, e.g. `execution_mode`). Merges
  the former `update_node_status` and `update_job_params` tools; the underlying
  `update_node_status` / `update_job_params` functions remain importable. Direct
  terminal updates are rejected; producer/failure helpers seal nodes only after
  recording their evidence. `--clear-slurm-metadata` frees a non-terminal node
  from a dead submission (drops `slurm_*` metadata, status -> `pending`, writes
  a `slurm_metadata_cleared` event; `slurm_job_still_active` while squeue lists
  the job). The node retains all cleared and rolled-back execution IDs in
  `cleared_slurm_job_ids`. If Slurm issued an ID but registration failed
  partway through, releasing each reservation also revokes the issued
  worker ID. This includes unstamped array tasks (`parent_task`) and the
  shared job ID of an MPS group. A late worker remains blocked across
  further releases unless a new submission explicitly registers its ID.
  A release records the event details on the node. Retrying a release or
  reserving the node again replays a missing event once. A `REVOKED` job
  is terminal for dependencies, ownership and packed task recovery.
  `--abandon [--reason]` seals a never-run `pending` node without a
  SLURM job or live children as `failed` / `node_abandoned`
  (`node_abandon_refused` otherwise). Invalid legacy execution conditions
  do not prevent recording abandonment or failure. A failed status write
  reports the recording error and the status read back from disk.
  Generic parameter updates cannot overwrite `sampling_schemes`. Use
  `setup_rounds` or `close_rounds` to manage a scheme.
- `rebuild_progress_index(...)` refreshes the node index while preserving
  the job's parameters and named study plan. A status update retries a
  failed index write without repeating the node transition. If the write
  still fails, restore write access and rebuild the index from the nodes.
  A missing node file for a known entry blocks rebuilding. Restore
  visibility before retrying. If the original index remains
  unreadable, restore it before retrying (`progress_unreadable`).
- `manage_node_need(...)`: manage a node's open needs behind an `--action`
  selector (`add` / `clear` / `record_attempt`). Merges the former
  `add_node_need` / `clear_node_need` / `record_node_need_attempt` tools.

## `study/`

- `init_study(...)`: create a study directory used by both direct runs and
  campaigns. A new study is refused in a non-empty directory that is not a
  study (`study_dir_not_empty`; dot files do not count) and inside another
  study or a job directory (`study_dir_nested`); `bootstrap_md_workflow`
  applies the same checks, with the corrected bootstrap command as
  `next_action`. A relative `--study-dir` that resolved under `$HOME` inside a
  container (`singularity exec --containall` starts there) and a study that is
  not at `$MDCLAW_STUDY_DIR` (when a harness sets it) are flagged in
  `warnings` (`study_dir_under_home`, `study_dir_mismatch`) and in `message`.
- `bootstrap_md_workflow(...)`: create or reuse the canonical
  `study_dir/study.json` + `study_plan.json` + `jobs/<job_id>/progress.json`
  layout for any MD workflow, including simple one-system direct runs. Default
  `workflow_steps` are written for every job the `plan` declares;
  `sampling_stage` (`prod` default, `fep` for hybrid-topology FEP) names the
  stage after `eq`. A `job_id` the plan does not declare is refused with
  `job_not_in_study_plan` (`planned_job_ids`, and a `next_action` naming
  `record_study_plan --overwrite true`).
- `add_study_job(...)`: register existing or planned jobs.
- `list_study_jobs(...)`, `summarize_study(...)`: inspect study state.
- `record_study_plan(...)`, `get_study_plan(...)`, `list_study_plans(...)`:
  persist and inspect a lightweight scientific-question-to-MD-plan record
  (`plan` is the stored record, so the plan body is `plan.plan`; `job_ids` is
  the flat list of declared jobs; an existing plan id without `overwrite`
  is `study_plan_exists`). Reading and writing use the same validator.
  A plan requires `question`, `md_goal`, `jobs`, `analysis` and `decision`.
  Custom plans can omit `workflow_steps`. When present, `solvent_regime` must
  be `explicit`, `implicit`, `vacuum` or `membrane`. The generated steps
  and `next` use the same solvent choice as prep, including jobs added to
  an existing plan. Implicit and vacuum workflows go directly from prep
  to topo. The suggested implicit Amber command defaults to `ff14SB` with
  `GBn2`. Derived prep nodes inherit the nearest recorded prep solvent
  choice. An unreadable or inconsistent parent chain produces repair
  guidance. A valid plan without a solvent setting can use an existing
  solv node. Membrane workflows use `embed_in_membrane` for solv.
  Job DAGs own execution state.
- `record_study_log(...)`: append study-level JSONL logs behind a
  `--record-type` selector (`decision` / `question` / `token_usage`). Merges the
  former `record_study_decision` / `record_study_question` / `record_token_usage`
  tools.

## `rounds/`

Round-driven sampling on the job DAG: a *scheme* runs a batch of `prod`
segments (one node each), a *policy* plans the next batch, and the driver
creates it as the next round. Seed-varied replicas (built-in `replicas`
policy: every replica continues), a weighted ensemble (`we_resample`) and any
analyze tool that writes `next_round.json` share the loop. Segments are
ordinary `prod` nodes run by the scheme's stage tool (`run_production` by
default; `run_sst2` accepted), so restart resolution,
`concat_trajectory` over a lineage and `trace_failure` work on them
unchanged. Design notes: `docs/research/weighted-ensemble-plan.md`.

- `setup_rounds(job_dir, scheme, overwrite=False)`: validate and record a
  scheme in `sampling_schemes.json`, visible in `progress.json.params.sampling_schemes[<scheme_id>]`. `scheme`
  is a JSON object: `scheme_id` (`[a-z][a-z0-9]{0,15}`), `policy`
  (`replicas` or an analyze-stage tool), `policy_args`, `stage_tool` (a
  prod-stage tool), `stage_args` (its arguments; never `job_dir`, `node_id`,
  `random_seed` or restart paths), `start` (`node_ids`: completed `eq` /
  `prod` nodes with a `state`, cycled over `n_replicas`), `initial_weights`
  (`uniform`, one number per replica, or none; weighted policies default to
  `uniform`), `segment_conditions` (declared on every segment), `seed` (base
  of every segment's `random_seed`), `max_rounds`. A `we_resample` policy is
  checked here, before any segment runs: the arguments resolve, the CVs
  compile on the scheme's topology, each start structure's pcoord is
  evaluated (`scheme.start_pcoords`) and must lie outside the target
  (`we_start_in_target`), and an intermolecular target stays below half the
  box. The segment temperature is pinned here as well, when the stage tool
  takes `temperature_kelvin` (`run_production`; `run_sst2` takes a ladder and
  gets `segment_temperature_source: not_applicable`):
  `stage_args.temperature_kelvin` when given (the scheme runs there on
  purpose), else the temperature every start node and every explicit
  `policy_args.basis_node_ids` entry ran at (read as `run_production` reads a
  restart source), which must agree; nodes that record none take the others'
  value, and with none recorded the segments run at 300 K. Disagreement, or a
  `segment_conditions.temperature_kelvin` that differs from the pinned value,
  is `rounds_start_temperature_mismatch`, and so is a
  `stage_args.temperature_kelvin` / `timestep_fs` that a prod start or basis
  node could not be continued with (a segment from a prod node is a prod ->
  prod continuation, refused by `run_production`; eq start nodes may change
  the temperature). The result reports `segments_run_at_kelvin`, the value
  every segment is run with. The scheme records
  `segment_temperature_kelvin`, `segment_temperature_source` (`stage_args`,
  `start_nodes`, `default`, `not_applicable`) and
  `start_temperatures_kelvin`, and the driver passes that temperature to
  every segment explicitly; a scheme recorded before this runs its segments
  at 300 K, the temperature they already used. Pinned rather than inherited
  per segment: round-1 and recycled walkers restart from start / basis nodes
  and continued ones from their parent segment, so start nodes at different
  temperatures — or a running scheme whose continued walkers would inherit
  300 K from their parents and recycled ones the basis's temperature — would
  mix temperatures in one ensemble (the 2026-09-26 `run_production`
  inheritance change; `docs/memo.md`). Codes: `rounds_scheme_invalid`,
  `rounds_scheme_exists`, `rounds_tool_invalid`, `rounds_start_node_invalid`,
  `rounds_start_temperature_mismatch`, plus the `we_*` / `cv_*` codes of the
  policy check.
- `run_rounds(job_dir, scheme_id, max_rounds=None, max_aggregate_ns=None,
  max_wall_hours=None, executor="local", platform=None, device_index=None,
  mps_tasks_per_gpu=8, mps_gpus=1, mps_segments_per_task=None,
  mps_max_jobs=8, mps_time_limit="04:00:00", mps_poll_seconds=30.0,
  slurm_output_dir=None)`:
  advance the scheme. Per round: run the pending segments (`executor=local`:
  one after another in this process; `executor=mps`: submitted as
  `submit_mps_job` tasks, `mps_tasks_per_gpu x mps_gpus` segments per job,
  each single segment uses `mdclaw --job-dir .. --node-id .. <stage_tool>
  --json-input '<object>'`. The object carries the scheme arguments, CUDA,
  the segment seed and its temperature when supported. Unset optional
  parameters use stage defaults. Packed tasks pass `--stage-args`
  to `run_segment_batch`. The submitter checks the ordered segment roles
  and conditions with the worker's argument builder. The driver waits
  for completion with `check_job`;
  a failed replica is retried as a `_t000N` sibling with a
  new seed, `rounds_replica_unstable` after three), plan the next round
  (`replicas`, or the policy tool on `analyze_<scheme>_r<round>` whose parents
  are the round's completed segments and whose dependency is the previous
  policy node), create it (`prod_<scheme>_r<round>_w<replica>`,
  `continue_from` the parent segment or `parent_node_ids=[start_node_id]`,
  `dependency_node_ids=[policy node]`, `metadata.scheme` with round, replica,
  seed, weight and lineage, `conditions.random_seed`; the whole round goes
  into the index in one write through `lifecycle._create_nodes_bulk`, with
  no per-node `explain_node` preflight — one node at a time cost 0.22 s per
  node on a 26k-node index, the bulk path 0.003 s). Returns at a round
  boundary on `max_rounds`, `max_aggregate_ns`, `max_wall_hours` or the
  policy's `stop`; rerun to continue — the state is read from the DAG.
  When another round can run, `next.run_command` and `next_action` give
  the same continuation with the requested executor, limits and MPS
  options. The aggregate target applies across calls. The driver finishes
  a started round and its policy before applying the target to the next
  round. Once reached, running again with the same target advances zero
  rounds. New schemes pin the stage duration when available. For older
  schemes, keep the completed segments' recorded durations. An unverifiable
  duration blocks a time-limited run.
  The driver retains ownership through policy result handling. If the
  launcher exits with its policy node still running, the driver records
  failure before releasing the node. Codes:
  `rounds_scheme_missing`, `rounds_job_dir_unreachable` (the job directory
  does not exist from this process — inside a container, not bound),
  `rounds_executor_invalid`, `rounds_round_in_progress`, `rounds_segment_refused`,
  `rounds_replica_unstable`, `rounds_policy_failed`, `rounds_plan_invalid`,
  `rounds_create_failed`, `rounds_submit_failed` (`submit_mps_job` refused
  the round; its code is in the message), `rounds_slurm_unavailable`
  (`check_job` could not read the queue 20 polls in a row),
  `rounds_scheme_closed` (closed by `close_rounds`). Every node the
  driver runs in-process (local segments, in-process policy runs) carries an
  owner record while it runs (`nodes/<id>/owner.json`: host, pid, the
  driver's `SLURM_JOB_ID`, a heartbeat touched every 30 s;
  `mdclaw/node/owner.py`, the record every stage tool's `begin_node` also
  writes: a second live run of a node is refused with `node_already_running`,
  a dead owner's node is taken over, and the record is dropped when the node
  completes or fails). Local and packed workers claim the node under the
  same lock, including the interval before a pending segment begins.
  An unreadable owner record cannot grant another worker permission to run. A `running` node whose owner is gone — its
  process dead on this host, or its heartbeat older than 5 min from another
  host — is stale: `run_rounds` seals it `rounds_owner_lost`, retries it
  and lists it under `recovered`; a live owner answers
  `rounds_round_in_progress` naming host, pid, Slurm job and heartbeat age
  plus the manual release (`update_workflow_state --clear-slurm-metadata`).
  Nodes without a record (run by hand, mps tasks) are never judged stale.
  When the record names the owner's Slurm job and this host has `squeue`,
  a job that has ended (or that the controller no longer knows) makes the
  owner stale at once instead of after the heartbeat timeout (WE-16b).
- `executor=mps` runs the driver on the host: the launcher routes
  `run_rounds --executor mps` to the host Python (it needs `sbatch`), the
  policy runs through the launcher — inside the container — when the driver's
  interpreter has no OpenMM and in-process otherwise, and the Slurm scripts
  and logs go to `slurm_output_dir` (default `<job_dir>/slurm`). A segment
  whose job ended without sealing it is failed by `check_job`'s node sync
  (`slurm_completed_without_node_completion`; `slurm_job_vanished` when the
  queue kept no record) and retried like any failed replica. Segments left
  queued or running by an earlier driver are waited for, never resubmitted
  (the local executor answers `rounds_round_in_progress` for them). The MPS
  jobs run `mps_segments_per_task` segments per task one after another in
  one process (`run_segment_batch`, so the ~11 s container/Python/CUDA
  start-up is paid once per task; the task's first node is the one Slurm
  tracks, the others carry owner records while they run; segments a task
  never reached stay pending and go out again with the same seed). The
  default chooses it per round so the round still fills `mps_max_jobs`
  jobs — `ceil(pending / (tasks_per_gpu x gpus x mps_max_jobs))`, at most
  8 — because a task's segments run in series on one GPU and a large value
  with few segments would leave GPUs idle; `mps_time_limit` must cover that
  many packed segments (`slurm_jobs[].segments_per_task` reports the value
  used). The MPS
  jobs are submitted `--no-requeue`, so a node-side launch failure ends the
  job (FAILED / NODE_FAIL → segments failed and retried) instead of leaving
  it requeued and held; a job that is nevertheless PENDING with a held
  `reason` (`check_job` now reports Slurm's pending reason) is released
  twice for `launch_failed_requeued_held`, then cancelled so its segments
  are retried, while a user/admin hold is reported in `warnings` and waited
  for.
- `inspect_rounds(job_dir, scheme_id)`: read-only rounds: per-round status
  counts, the policy node and its ledger summary (`policy_summary`: walkers
  in / out, recycling events and weight, target weight, weight range),
  running nodes, `stale` (running nodes whose owner is gone: rerun
  `run_rounds` to recover them) with the owners' liveness reasons, totals
  (`aggregate_ns` = completed segments x `stage_args.simulation_time_ns`
  when the scheme states it — `aggregate_ns_source`; reading every
  segment's node.json took 298 s on a 13,300-segment scheme —
  `flux_events_total`) and
  `next_action` — `wait` while a round has running or queued nodes (a
  `run_rounds` process owns them), otherwise `run_rounds`; a closed scheme
  reports `closed` and `next` = `done`. Each round also lists `retired`
  replicas (failed with `node_abandoned`: never retried, the round completes
  without them — a weighted policy then refuses on the weight sum).
- `run_segment_batch(job_dir, node_ids, stage_tool="run_production",
  stage_args=None, platform=None, device_index=None)`: the MPS task command
  behind `mps_segments_per_task`. It runs the listed segments in order with the
  scheme's stage tool, each with its recorded seed, the scheme's segment
  temperature (unless `stage_args` names one; see `setup_rounds`) and an
  owner record and heartbeat. For a submitted batch, the worker checks
  the tracked node's Slurm job ID before claiming each segment under lock.
  The matching worker may start the first segment even if the scheduler
  has already marked it running. A lost reservation stops the batch.
  Ordinary stage failures allow subsequent segments to run. Pending
  segments without a submission history can also run by hand inside an
  interactive allocation. Returns per-segment `results` and `completed` /
  `failed` / `refused` / `skipped` counts; `rounds_batch_invalid` for a
  non-segment or missing node, `rounds_tool_invalid` for an unknown stage
  tool.
- `close_rounds(job_dir, scheme_id, reason=None)`: end a scheme on purpose
  (a durable closure in `sampling_schemes.json`, cached as
  `scheme.closed = {at, reason}` in `progress.json`). `run_rounds` answers
  `rounds_scheme_closed`, `inspect_rounds` and the envelope's `next` of every
  node of the scheme say `done`; running segments finish, pending ones stay
  pending (retire them with `update_workflow_state --abandon`). A scheme with
  rounds is never replaced: continue under a new `scheme_id`.
- `next_round.json` (the policy contract, `mdclaw/rounds/plan.py`): a policy
  tool registers artifact `next_round` on its analyze node with
  `children[] = {replica, parent_node_id | start_node_id, weight?,
  random_seed?, conditions?, extra?}` and optional `stop` / `stop_reason`.
  Parents must be completed segments of the round; starts must be completed
  `eq` / `prod` nodes with a `state`.
- Every node of a scheme carries `metadata.scheme`, and the result envelope's
  `next` for such a node is `run_rounds` (never a single-node command). The
  scheme-level results (`setup_rounds`, `run_rounds`, `inspect_rounds`) carry
  a `message` and their own `next` (`scheme_next`: `run` with the
  `run_rounds` command, `wait` while another driver owns a round, `done`
  once the policy stopped the scheme).

## `we/`

Weighted ensemble (Huber & Kim 1996) as the policy of a `rounds` scheme:
walkers are the scheme's segments (`prod` nodes carrying
`metadata.scheme.weight`), the round's analyze node resamples them, and the
terminal analyze node turns the recycled flux into a rate. Design notes:
`docs/research/weighted-ensemble-plan.md`.

- `we_resample(job_dir, node_id, pcoord=None, bins=None, walkers_per_bin=None,
  target=None, recycle=None, basis_node_ids=None, extend_bins=None, chunk=1000)`:
  the policy tool (`scheme.policy = "we_resample"`; arguments default to the
  scheme's `policy_args`). Evaluates `pcoord` (CV specs of `analyze/cv.py`:
  `distance`, `rmsd`, `dihedral`, `q`) over every parent segment's
  trajectory, bins the last frame on `bins.edges` (outer bins run to
  infinity unless `extend_bins` is false), recycles walkers inside
  `target.pcoord_ranges` to `basis_node_ids` (default: the scheme's start
  nodes) with their weight when `recycle` is on (default: a target is given),
  merges the lightest pair and splits the heaviest walker until every bin
  holds `walkers_per_bin` (default 5). Artifacts: `next_round` (the `rounds`
  contract), `we_round` (walkers with weight, pcoord, bin, fate; bin ledger;
  flux; `target_weight`; `segment_temperatures_kelvin`, what the round's
  segments ran at), `we_pcoords` (every frame). Merged-away and
  recycled walkers get `we_merged` / `we_recycled` events. Codes:
  `we_policy_args_invalid`, `we_weights_invalid`, `we_pcoord_out_of_bins`,
  `we_target_exceeds_half_box` (an intermolecular distance is a minimum-image
  distance), `we_inputs_missing`, `we_scope_unsupported`,
  `rounds_start_temperature_mismatch` (an explicit `basis_node_ids` entry ran
  at another temperature than the one `setup_rounds` pinned from the scheme's
  nodes: a recycled walker would restart in another ensemble), and the CV
  codes `cv_spec_invalid`, `cv_selection_invalid`, `cv_box_missing`,
  `cv_trajectory_empty`. Argument errors leave the node pending.
- `analyze_we(job_dir, node_id, tau_ns=None, burn_in_rounds=None,
  temperature_kelvin=None, n_bootstrap=200, min_events=10,
  drift_tolerance_kt=1.0)`: terminal analysis over
  `we_resample` policy nodes (the latest round is enough; the chain is
  followed back through `metadata.scheme.previous_policy_node_id`).
  `temperature_kelvin` omitted is the temperature the segments ran at (each
  round's `we_round.segment_temperatures_kelvin`, else the segments'
  node.json for older ledgers), refused when they ran at different
  temperatures whether or not `--temperature-kelvin` is given
  (`rounds_start_temperature_mismatch`: the weights mix ensembles, and kT
  does not repair that), 300 K with a warning when they record none; an
  explicit value that differs from theirs (all at one temperature) is used
  with a warning. The result carries
  `temperature_kelvin_source` (`segments`, `explicit`, `default`). It sets
  the kT of `-kT ln P` in `we_bins` and does not enter the rate; since
  segments now run at their start node's temperature, a fixed 300 K default
  would mis-scale a 340 K scheme's distribution. With
  recycling: the per-round flux `F(t)` is fitted with `F_ss (1 - exp(-t/tau))`,
  the rate is the mean over the rounds after a burn-in of two relaxation
  times (never less than the last quarter; `window` in the result; Hill
  relation). `verdict` is `flux_steady` when the window mean agrees with a
  determined plateau (`f_ss_err / f_ss < 0.5`), the relaxation is shorter
  than half the run — or, when the fit cannot pin the relaxation down (a
  spiky fast flux fits an exponential badly), when the flux has a stationary
  stretch at the end of the run: no Mann-Kendall trend (`p >= 0.05`) over at
  least a quarter of the run holding `min_events` events, the earliest such
  start after the first recycling event (a burst in the middle of a flat
  flux fails the test only for starts right at the burst and does not
  shorten the window; `window.stationarity`: test, start, p-value,
  candidates tested); the window is then that whole stretch and the
  bootstrap block its integrated autocorrelation time. Either way the window
  must be level (`window.level_check`: its first quarter against the rest,
  block-bootstrap intervals or 20 %), the fit path's burn-in is counted from
  the first recycling event, and `window.sensitivity` reports the mean for
  the start pushed later by quarters of the window (WE-24: an overshoot
  after the first arrivals and a rise a trend test missed moved rates by
  1.5x);
  `flux_undersampled` when the window holds fewer than
  `min_events` recycling events (default 10; `rate` is null — the window
  mean is a fluctuation, not a bound); `flux_transient` otherwise (enough
  events but still rising: a lower bound); `no_target_events` when nothing
  was recycled. A steady window is not yet a converged rate:
  `kinetics.convergence` follows the rate the analysis would have reported
  had the run stopped after each round (`rate_history`: `steady_state_rate`
  on the rounds up to that one, window choice included; every round of the
  second half, the first half thinned) and takes its range over the second
  half of the run, `ln(max k / min k)` in kT of barrier (`history_drift`;
  `analyze_metadynamics` takes the range of dF(t) the same way); at
  `drift_tolerance_kt` (1 kT = a factor of e) or more, or with no estimate
  yet at the middle of the run, `flux_steady` becomes `rate_not_converged`
  (`next_rounds_suggested` = half the run, 10-50). Every non-steady verdict
  carries `next_rounds_suggested`
  (two fitted relaxation times, or the rounds that fill the window with
  `min_events` at the observed event rate; 10-50) and the result
  envelope's `next` is then `run_rounds`. A
  moving-block bootstrap (block = the relaxation time in rounds, capped so
  at least five blocks fit the window — `window.block_capped` marks an
  optimistic interval instead of a zero-width one) gives the interval,
  `mfpt_ns = 1/k`, and, when the
  pcoord holds an intermolecular distance and the box volume is known, the
  rate per molar (`k_on` if the target is a bound state). Without
  recycling: the target population is fitted with the two-state relaxation
  (`k_ab`, `k_ba`). Several schemes as parents are analysed separately and
  pooled (mean, SEM); the node's `verdict` is the least settled scheme's
  (`verdict_scheme_id`; `next` extends `next_scheme_id`), and schemes whose
  rates differ by the drift tolerance or more draw a `schemes_disagree`
  warning. Artifacts: `we_kinetics` (JSON, with the per-stop history),
  `we_iterations`, `we_bins` (weighted bin populations after burn-in,
  `-kT ln P`), `we_frames` (every frame with its walker weight — the input
  of any weighted observable), `we_plot` (flux and distribution),
  `we_convergence` (CSV: scheme, round, rate and interval had the run
  stopped there) and `we_convergence_plot` (`we_convergence.png`, one panel
  per scheme, the second half shaded green / red).
- `analyze/cv.py` (no tool): `normalize_cv_specs`, `compile_cvs`,
  `evaluate_cvs` — the CV evaluators shared by `we_resample` and future
  adaptive schemes. A `distance` inside one molecule is measured on raw
  coordinates, between molecules with the minimum image; `rmsd` may align on
  one selection (`align_selection`) and measure another; `dihedral` is in
  degrees; `q` is the Best-Hummer-Eaton fraction of native contacts.

## `evidence/`

- `generate_md_report(...)`: deterministic, read-only report for selected DAG
  targets, replacing `generate_md_evidence_report` and
  `generate_study_evidence_report` (removed, with CLI migration hints).
  Pass **one** of `--job-dir`, `--study-dir` (optional `--plan-id`), or
  `--targets '[{"job_dir":"/path/jobs/r1","node_id":"prod_001","label":"r1"}, ...]'`.
  With no explicit targets, a unique leaf is selected. Multiple leaves, including
  failed/pending ones, return `report_selection_required` without writing files:
  ask which to combine as replicas, separate, or omit, then supply explicit
  targets and `--grouping replicas|separate`. Labels and target identities must
  be unique. Shared ancestors (including a common production prefix before
  branching) are reported explicitly, never counted as independent samples.
  Ancestor/descendant targets or two analyses of the same production frontier
  cannot be grouped as replicas. Independence of distinct branches is not certified.
  Each subject retains its parent/dependency history, declared conditions,
  recorded metadata/results, artifact bases and node-file hashes. Runtime
  integrator/System XML attributes and canonical per-Force definition hashes
  are read without importing OpenMM or running MD, with separate artifact hashes.
  Force hashes include nested bond/particle/group parameters. Attributes retain
  OpenMM serialization names and units (e.g. integrator `stepSize` is ps). Comparison separates
  declarations from recorded settings, including runtime restraints, custom
  forces, steering and PLUMED protocols, and compares stage occurrences, not
  trajectory frames. Steering progress and its file locator remain in history.
  Missing versus null are distinct. The output never
  certifies equal physical conditions, independence or convergence.
  JSON is returned on stdout; `--output-dir <new-directory>` also writes
  `report.json` and `references.bib`. Re-running into the same directory
  refreshes those two files and lists them under `files.replaced`; paths
  inside node directories are rejected. No DAG changes, trajectory conversion,
  pooling, Methods prose or MDDB upload are performed.
  Citation selection currently covers explicit OpenMM 8, LF-middle/BAOAB,
  MC barostats, HMR, ff14SB/ff19SB and selected water-model records. It distinguishes
  official method, related/base method and documentation-only evidence.
  The OpenMM version comes from the runtime System of a production node, or
  else from the root `openmmVersion` of the State (`state`, min/eq) or System
  (`system_xml`, topo) XML the node wrote (`runtime.openmm_serialization`).
  Preparation and ligand parameterisation are selected from what the stages
  recorded: `protonation_baseline_method` (PDB2PQR: Dolinsky 2004/2007, Jurrus
  2018; plus PROPKA: Olsson 2011, Søndergaard 2011, unless `pdb2pqr_no_prediction`),
  the solv node's `backend` / `membrane_backend` = `packmol-memgen`
  (PACKMOL-Memgen and PACKMOL; a solv node recorded before the backend was named
  is judged by the `Packmol Memgen` REMARK in its `solvated_pdb`), and the topo
  node's `forcefield_provenance` (GAFF, Antechamber and AmberTools when a ligand
  went through the GAFF template generator; the NAGL Ash 1.0 working paper or
  AM1-BCC per `ligand_charge_assignment`). PDBFixer (`pdbfixer_version` on the
  prep node), openmmforcefields, the exact GAFF2 release and the NAGL model are
  documentation entries with their versions: none has a dedicated paper.
  Other force fields, analysis/custom methods and constraint-solver
  identity remain explicit unresolved items, not fabricated references.
- `export_mddb(output_dir, ...)`: create an **offline** MDDB-workflow bundle with
  the same target/grouping contract. Each project has `inputs.yaml`; each MD has
  a paired `system.pdb` / `trajectory.dcd`. Replicas remain separate `mds`, never
  concatenated; differing selected atom/bond identities require `separate`
  projects. A completed analysis target resolves its nearest unique parent-lineage
  DCD, recording both identities. Existing `combined_trajectory` artifacts use
  their recorded `reference_pdb`; no new concatenation or analysis is performed.
  For combined trajectories, `metadata.source_trajectories` must identify completed
  parent-lineage trajectory nodes. Settings are inherited only when recorded for
  every included source and consistent across them; runtime XML takes precedence
  over nominal metadata. Conflicting settings fail before writing, even if an
  override is supplied. Missing force field, temperature, timestep or ensemble
  (and water model unless the topology records implicit solvent or vacuum) return
  `mddb_metadata_required`. Partially recorded settings also require explicit
  metadata consistent with the known values. Export segments separately when one
  value cannot describe all included segments. Frame spacing always refers to the
  combined artifact, never an input segment's sampling interval.
  Single, non-combined trajectories also require force field, temperature,
  timestep, ensemble, frame spacing, and (unless implicit solvent or vacuum is
  recorded) water model. Missing values return `mddb_metadata_required` with
  `missing_fields` and the source node before any bundle is written.
  Extraction uses the selected trajectory's runtime XML, recorded metadata and
  integrator signature, plus its parent-lineage topology's force-field provenance
  and recorded `amber_metadata` build result. The build-result path and hash are
  included in the report. Saved runtime System/Integrator/State XML can identify
  the OpenMM version. Missing conditions are never borrowed from an earlier
  production/equilibration segment, a dependency, or requested node conditions.
  Conflicting build records or solvent regimes fail; conflicting temperature or
  timestep records require runtime XML to resolve them. Explicit metadata can
  fill remaining gaps but cannot override known values.
  Supply `--metadata '<JSON>'` with `name`, `authors`, `contact`, `license`,
  `linkcense` (official spelling), and `method`. These are exporter safeguards,
  not claims about mandatory website fields. Missing values return
  `mddb_metadata_required`; never invent identity, licensing or MD methods.
  The same metadata object accepts optional `ligands` and `forced_references`:
  ```json
  {
    "ligands": [{"pubchem": 2244, "vmd_selection": "resname LIG"}],
    "forced_references": {"A": "Q9BYF1", "B": "noref"}
  }
  ```
  Add these fields to the required metadata above, using the identifiers and
  chains for the actual system. Each ligand needs at least one of `pubchem`
  (positive integer or numeric string), `drugbank` or `chembl` (nonempty strings).
  A bare positive PubChem CID in the ligand list is also accepted and expanded
  to an entry. Optional `vmd_selection` is a nonempty VMD expression or list of
  expressions; `selection` is not a supported ligand key. UniProt references
  accept an ID list (downstream sequence matching) or a chain-to-ID mapping;
  `noref` marks a chain without a reference. Empty lists/maps and null mean no
  supplied references. These project-level values apply to every exported project;
  use separate exports when the reference metadata differs.
  Malformed types, empty entries, missing ligand identifiers and unknown ligand
  keys fail before writing. This offline check does not verify accession existence,
  sequence/chemical identity, or VMD selection matches; those require the MDDB
  workflow. Its [reference schema](https://github.com/mmb-irb/MDDB-workflow/blob/2b380ae29b682c97665c8290fce06da46f49eb57/mddb_workflow/core/inputs_schema.py)
  defines the supported shapes.
  Recorded settings cannot be overridden by conflicting metadata. MDDB units:
  frame spacing in ns, timestep in fs, temperature in K. Missing source frame
  spacing may be supplied as `metadata.framestep` before applying `stride`.
  CSV/frame-time artifacts must have regular spacing and match DCD frame counts.
  Default filtering removes water and standard Na/K/Cl counter ions, retaining
  lipids, ligands and other ions/metals. Optional `selection` uses MDTraj syntax
  and must exclude water. Chunked conversion preserves source PDB atom/residue
  identifiers and paired order; omitted residue gaps receive TER records, and
  reloaded PDB bonds must match the selected source topology. No imaging or
  fitting occurs. `manifest.json`
  records source/output hashes, retained atom indices, frame counts and labels;
  `report.json` and `references.bib` accompany the bundle. PDB is a structure
  fallback (`input_topology_filepath: 'no'`), **not** a force-field topology.
  Before publishing any output, every generated YAML is validated against the
  bundled official MDDB schema, including each MD's effective metadata overrides
  and unknown fields. Schema violations or unavailable/corrupt schema resources
  return `mddb_export_failed` and remove staging files; no final bundle is created.
  The manifest's `schema_validation` records the schema repository, commit and
  SHA-256. Validation is offline and requires neither pytest nor the MDDB workflow.
  It does not set `mddb_server_validated`: schema compatibility is not ingestion/QA.
  Output must be new and outside node directories. No upload, ingestion,
  scientific QA or MDDB acceptance is implied. The minimal template follows the
  [official template at pinned commit 4e6dceee](https://github.com/mmb-irb/MDDB-workflow/blob/4e6dceeee67ce83650eed4aa2cfffe10107e2564/mddb_workflow/resources/inputs_file_template.yml).
  `skills/md-report/` routes reviews, Methods/BibTeX, and this export through
  deterministic CLIs without reconstructing facts in LLM-generated scripts.

Topology validation distinguishes `input_conservation` (prepared heavy-atom
identities across loading) from `core.atom_count_preserved` (output artifact
consistency). S–S validation checks specific atom pairs in Topology and System
(bond force or constraints), and checks CYX connectivity even without a plan.
`disulfide_chemistry_conflict` fails before System generation, and so does
`unbonded_disulfide_geometry`: two cysteine sulfurs within 2.5 A with no S-S
bond and no metal within 3.5 A of both (pairs declared `form_bond: false`
pass); the final validation repeats the check on the relaxed positions
(`disulfides.unbonded_disulfide_geometry`). Inspection and
split share AMBER sequence aliases; `cap_count` reports ACE/NME separately
from `sequence_length`.
