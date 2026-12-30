# CLI Internals

`mdclaw/_cli.py` auto-discovers tools from `SERVER_REGISTRY` and exposes them
as argparse subcommands. Tool output is JSON on stdout; logs go to stderr.
While a tool runs, file descriptor 1 is a copy of stderr
(`_NativeStdoutToStderr`): compiled libraries that print past Python's
`sys.stdout` (mdtraj's DCD reader, OpenMM plugins) cannot reach the JSON
stream, and the C stdio buffers are flushed before the descriptor is
restored for the result.

## Tool Module Pattern

Server modules define plain Python functions and register them in `TOOLS`.

```python
def my_tool(param: str) -> dict:
    return {"result": "..."}


TOOLS = {
    "my_tool": my_tool,
}
```

## Registry

`mdclaw/_registry.py` maps server names to import paths:

```python
SERVER_REGISTRY = {
    "research": "mdclaw.research",
    "structure": "mdclaw.structure",
}
```

Each entry points to a `mdclaw/<tool>/` package. The CLI imports each package
and collects the `TOOLS` dict assembled in its `__init__.py`.

## Parameter Mapping

One introspection pass (`_tool_param_specs`) feeds the argparse builder, the
`--list-json` schema, and kwargs assembly, so the three views cannot drift.

- `snake_case` parameters become `--kebab-case` flags.
- `bool` parameters use `--flag` / `--no-flag` (explicit `true`/`false` values
  are also accepted).
- `list[str]` uses `nargs='+'`.
- `dict`, `list[dict]`, and `list[list]` accept JSON strings.
- A bare `list` / `typing.List` annotation is refused: it would be neither
  `nargs` nor JSON and the raw string would reach the tool. Name the element
  type. Discovery runs the introspection pass once per tool and isolates a
  tool whose pass raises `TypeError` (`contract_error` in its entry, a
  one-line stderr warning): it gets no subparser, `--list` names it under
  "Not callable", `--list-json` marks it `callable: false` with empty
  parameters, and invoking it or `--list-json <tool>` returns the structured
  `tool_contract_invalid` error. Every other tool and entry point keeps
  working; the previous behaviour was a traceback from every `mdclaw` call.
- An unhandled exception fails a node the tool had begun (`running`) before the
  process exits, whatever the tool's node contract; a `NodeSealedError` is
  reported as `node_terminal` rather than `unhandled_exception`.
- `--json-input '{...}'` passes all parameters as JSON, with the same
  required-argument validation as flags.

Exit code `0` means success. Exit code `1` means the tool returned
`success: False` or raised an exception. Exit code `2` is a command-line
error (`unknown_parameter`, `invalid_parameter_value`,
`node_id_value_missing`), still answered with the JSON envelope.

`mdclaw --list` is a compact server-grouped tool-name index; use it only when
the tool name is not already known. `mdclaw --list-json` returns the full
discovered tool contract. Pass one exact tool name, for example
`mdclaw --list-json run_minimization`, to return only its summary, execution
metadata, and parameter schema as compact single-line JSON.
Structured parameters may also expose non-validating `json_examples` declared
on the tool; these document accepted shapes without narrowing runtime inputs.
The targeted form omits the long docstring; use full `--help` only when that
compact contract is insufficient. An unknown name returns the structured
`tool_not_available` error instead of argparse text.

Reading the command line (`mdclaw/_cli_names.py`, MDDataBench v5 slips):

- Read as the tool, with a note in `warnings`: case and hyphen variants
  (`Build_Amber-System`), a server or stage word before an exact tool name
  (`mdclaw slurm submit_job`, `slurm_submit_job`, `slurm.submit_job`;
  `--list-json` too), and tool options written before the tool name
  (`--job-dir J --node-type solv create_node` runs `create_node --node-type
  solv`).
- Refused as `tool_not_available`, always with up to five `suggestions`: a
  guessed verb (`TOOL_ALIASES`: `fetch_pdb`, `remove_node`, `inspect_node`, ...)
  gets the corrected command in `next_action`; a node id in the tool position
  (`--job-dir J source_001 fetch_structure`) gets the command with
  `--node-id`; a tool option with no tool (`--node-type prep`) gets the one
  tool that takes it.
- `node_id_value_missing` (exit 2): `--node-id` is last, empty, followed by an
  option or by a tool name — an empty shell variable. `next_action` names the
  single pending node of the tool's type, or captures a new one with
  `NODE_ID=$(mdclaw --output id create_node ...)`.
- argparse refusals are JSON on stdout (exit 2), never a usage dump:
  `unknown_parameter` for tokens the tool does not take (near flags are named
  in `hints`, never substituted; a pasted `...` is dropped in `next_action`),
  `invalid_parameter_value` for a flag without its value or a bad value.
- Tool parsers do not accept abbreviated flags (`allow_abbrev=False`), except
  a missing unit or plural ending (`--temperature` for
  `--temperature-kelvin`, `--residue-range` for `--residue-ranges`; see
  `_FLAG_COMPLETIONS`). argparse prefix matching had read `--output <file>` as
  `--output-dir` and `--forcefield` as `--forcefield-xml`.

When a command runs with both `--job-dir` and `--node-id`, CLI-level failures
are also recorded on that node. The node stays small (`metadata.errors`,
optional `metadata.failure_code`, and `artifacts.failure`); detailed evidence
is written under `nodes/<node_id>/artifacts/failure/latest/` as
`failure_manifest.json`, `tool_result.json`, `stdout_tail.txt`,
`stderr_tail.txt`, and, for unhandled exceptions, `traceback.txt`. Tool writes
to stdout are captured into the failure artifact without corrupting the final
JSON stdout response.

## Node Context Injection

Global `--job-dir` and `--node-id` flags provide schema v3 state tracking.
Workflow tools require both flags. The CLI injects them into tool kwargs before
execution.

Which tools require node context is declared on the tool functions themselves
via `@node_tool(node_type="...")` (`mdclaw/_tool_meta.py`), not a
hand-maintained list. `_discover_tools()` exposes both `requires_node` and
`node_type` through `--list-json`. Before execution, the CLI compares the
declared type with the selected node's `node.json` and rejects a mismatch
without changing that node.

`add_study_job` is intentionally excluded because its `job_dir` argument is data
registered under a `study_dir`; relative paths such as `jobs/wt` must remain
relative to the study. It carries the `@job_dir_data_tool` marker so the CLI
treats `job_dir` as data rather than execution context.

## Result Envelope And Output Modes

Every exit path of the CLI (success, refusal, crash) goes through
`_emit_result` in `mdclaw/_cli.py`, which applies `mdclaw/_envelope.py`:

- The first keys of every result are `success`, `code`, `message`, `node_id`,
  `node_status`, `next_action`, `next`, `warnings_count`, `result_file`, `dag`
  (`ENVELOPE_ORDER`). A success without a message gets `"<node_id> <status>"`
  or `"ok"`.
- `--output brief` (default, `MDCLAW_OUTPUT`) replaces top-level values whose
  JSON exceeds `BRIEF_LIMIT` (4000 chars) with
  `{"_omitted": true, "chars": N, "see": "<result_file>#<key>", "keys"|"items"}`.
  `PROTECTED_KEYS` (errors, hints, guidance, confirmations, resolved inputs,
  ...) never shrink. `--output full` prints everything; `--output id` prints
  only the node id (for `create_node`) or the job dir. A failure in id mode
  prints nothing on stdout (so `NODE=$(...)` is visibly empty) and one line
  `mdclaw error: {"success": false, "code": ..., "next_action": ...}` on
  stderr, with a non-zero exit.
- The last key of every printed result is `status_line`
  (`success=false code=X node=Y status=Z next=<command or fix>`), so
  `| tail -2` still shows the head of the envelope.
- Python warnings raised while a tool runs are shown three times per site
  (category, file, line) and then counted in one `[mdclaw] N more ...
  suppressed` line on stderr (OpenMM's PDB reader warned once per lipid
  residue pair).
- Node tools also write the complete, ordered result to
  `<job_dir>/nodes/<node_id>/result.json` and report it as `result_file`.
  The CLI tracks which nodes it sealed at the locked status update. Only
  that invocation can enrich a terminal failure with its argv and exit code
  or publish the terminal result. Publication rechecks ownership under
  `node.lock` because the state may have changed since preflight. A local
  refusal can still publish on an unclaimed pending node.
- stderr carries WARNING and above by default (`MDCLAW_LOG_LEVEL` raises or
  lowers it; `--log-file` / `MDCLAW_LOG_FILE` writes INFO to a file). A
  heartbeat line `[mdclaw] <tool> still running after Ns` is written every
  `--heartbeat-seconds` (`MDCLAW_HEARTBEAT_SECONDS`, default 30, 0 disables)
  once a tool has run for 20 s. When stderr had output, the line
  `--- mdclaw result follows on stdout ---` precedes the JSON so a parser that
  merged both streams can split them. A closed stdout (`| head`) is handled:
  the result file is already written and the process exits cleanly.
- The INFO log trail is still kept in memory (`_LogTailHandler`) and stored
  with failure artifacts.

## The Applied Receipt

Every successful stage tool result carries `applied` (`mdclaw/_receipt.py`),
placed directly after `message` and never stubbed by brief output:

- `options`: one line per option the caller actually passed (flags seen on
  the command line, or `--json-input` keys), with the value the tool used:
  `applied`, `changed` (`requested` and `effective` differ) or `not_reported`
  (the tool has no `parameters` entry or top-level key of that name). A
  `<name>_source` entry in `parameters` (for example
  `water_model_source: inherited from solv node solv_001`) is carried along.
- `ignored_options`: in node mode, options the DAG supersedes (`output_dir`,
  and the stage's resolved inputs such as `pdb_file` or the XML triple).
  If prep accepted a coordinate override, `structure_file` appears under
  `options` with `source=coordinate_override` and the resolved input path.
  The parent still supplies polymer identity and sequence.
- `facts`: the stage's figures, taken from the result the tool already
  produced. prep: chains with residue counts and termini, residue-range
  pieces, ligands with charges and protonation, disulfides, unmodeled
  residues, the gap policy, atoms. solv: water model, box, atoms, ions and
  salt, solute charge, lipids and orientation. topo: force-field files, water
  model and its source, HMR, ligand parameterization, atoms, net charge,
  validation. min: iterations, energies, max force, restraints, platform. eq:
  stages and times, temperature, pressure, timestep (and the requested one
  after a NaN retry), restraints, restart source, platform. prod: length,
  ensemble, conditions, timestep, restart source and integrator changes.
- `summary`: the one-line form; when the tool set no `message`, the result's
  `message` becomes `<node_id> <status>: <summary>`.

The receipt answers the checks agents ran by hand after every stage in the
2026-09-10 campaign (ligands 46 of 64 attempts, node status 43, force field
and water 38, lipids 37, atom counts 35, ions 33, disulfides 32, protonation
27, box 26, gap bonds 18) without another tool call or a script over the
artifacts.

## DAG Context: `dag` And `next`

Whenever a job dir is known, `_emit_result` attaches `dag_context(...)`:

- `dag`: `dag_snapshot(progress.nodes)` from `mdclaw/node/snapshot.py`
  (`node_count`, `leaves`, and the ids per status, in creation order).
- `next`: `next_step(...)`, the structurally next command. An empty job gets
  `create source`. A pending refusal that requires different fixed conditions
  gets `branch`. Other pending nodes get `run` with `stage_tools` (the declared
  tools of its type, the normal-path one first, `embed_in_membrane` first
  when `params.solvent_regime == "membrane"`) and, for `min`/`eq`/`prod`, a
  `batch_command`; a completed node gets `create` of the canonical forward
  type (or `run` of an already-created open child); a failed node gets
  `branch` with `trace_command` and `create_command`. A node whose parent is
  not completed gets the parent's step with `blocked_node_id` and `reason`
  (`wait` for a running parent). `next` names tools and ids, never
  scientific parameters.
- Every command string in `next` runs as written (agents pasted `run_minimization
  ...` and `[--dependency afterok:<job>]` into sbatch scripts): a node still to
  be created is `"$NODE_ID"`, set by `node_id_capture`
  (`NODE_ID=$(mdclaw --output id create_node ...)`); arguments only the caller
  can supply are listed in `required_args`; `options_from` names the
  `--list-json` call for the stage's options. A queued or running node gets
  `wait`, and when it carries a `slurm_job_id`, a `chain_command` that submits
  the forward stage (creating it if needed) with `--dependency
  afterok:<that id>`; a pending node blocked by queued parents gets the same
  for itself.
- `mdclaw --workflow` prints the same contract as text (`_workflow_text`) and
  `mdclaw --list` groups stage tools by stage before listing the rest by
  server. `mdclaw --help` is one screen; per-tool help is unchanged.

## Structured Preflight Errors

CLI preflight failures emit the standard validation envelope on stdout (exit
code 1) instead of an argparse stderr message, so weak agents can branch on a
stable `code`. Each carries the fix (`hints`, `next_action`) computed from the
job's node index (`_preflight_fix`), plus `dag` and `next`:

- `missing_required_arguments`: a required tool flag was omitted; query the
  exact contract with `mdclaw --list-json <tool>`. For a standalone helper
  that has a stage counterpart (`HELPER_STAGE_TOOL` in `_envelope.py`, e.g.
  `clean_protein` -> `prepare_complex`) the hint names the stage command.
- `unknown_parameter`: `--json-input` carried keys the tool does not accept
  (close matches and the accepted names are listed), or a flag the tool's
  parser does not take. Previously a `TypeError` surfaced as
  `unhandled_exception`, and an unknown flag as argparse text on stderr.
- `node_context_not_applicable`: `--job-dir`/`--node-id` given to a tool that
  has neither parameter; they would have been silently ignored.
- `tool_contract_invalid`: the tool's own signature is broken (see Parameter
  Mapping); not recoverable by the caller, and the node is never touched.
- A stage tool that refuses *before* `begin_node` (declared `--conditions`
  the call does not carry, an explicit file that is not the DAG input, a
  disulfide plan that differs from the prep's, a missing input file) leaves
  the node **pending**: the evidence bundle is written under
  `artifacts/failure/latest`, `metadata.last_refusal` records the code, the
  result normally recommends a retry, and `trace_failure` answers `run_node`.
  If the remedy requires a different parent or a change to a fixed condition,
  the refusal carries `retry_same_node=false`. The node stays pending,
  `next.action` becomes `branch`, and `trace_failure` recommends `create_node`.
  The node records the target type, parent IDs and corrective action for
  a suggested branch. Both `next` and `trace_failure` rebuild its command
  using the current job directory, including after a study is copied.
  `prepare_complex` reserves the node before writing source selection
  files. Guarded calls with a job and node ID use the retrying node reader
  before claiming the node. A missing record cannot authorize a write.
  The OpenMM XML builder reserves it during in-memory validation.
  Failure recording also checks ownership under the node lock before
  writing evidence or changing status. A competing process receives
  `node_already_running` and leaves the live owner's work untouched.
  Slurm synchronization rechecks the current submission under the lock.
  A terminal notification can supersede a fresh heartbeat only for the
  matching owner job. Resubmission must wait until that observation is
  recorded. Clearing a submission or reserving a new one invalidates old
  scheduler notifications. A queued node is reserved for its submitted
  job or array task even before that worker writes a heartbeat. A different
  caller cannot seal the queued node by failing a preflight check.
  Job ID and queued status are published together. A worker that starts
  first waits outside the lock for the submission timeout plus five seconds.
  If the submitter lost the response, the worker may claim the submission
  only when its job ID matches the reservation marker in the queue.
  A container with a clean environment receives the job and array IDs from
  its host. A numeric cgroup ID alone cannot identify an array task.
  These reservations do not start execution. A refusal through
  `fail_node_from_result` releases its reservation. An explicit
  `fail_node` by the owner seals the node.
  `prepare_complex` begins its node only after `split_molecules` has
  delivered the selection: inspection, the disulfide/cap/range argument
  checks and the split itself only describe the source, so their refusals
  (`associated_ligands_require_selection`, `residue_range_chain_not_found`,
  `residue_range_selects_nothing`, `ligand_component_invalid`, ...) keep the
  node pending and the corrected call runs the same node. The split output
  of a refused call stays under `artifacts/` (the rerun gets `split_2/`).
  The CLI's own failure record (`_record_cli_node_failure`) skips a result
  whose `node_status` is `pending` when the node is, so it never seals a
  node the tool deliberately left open; likewise a result whose
  `node_status` is the node's `queued` / `running` status (an MD stage
  refused on the login node while its Slurm job holds the node,
  `md_outside_allocation`). A `NodeAlreadyRunningError` from `begin_node`
  (another live run owns the node) is reported as `node_already_running`
  and recorded nowhere: recording it sealed the node under its owner
  (021_antibody_3eoa cli_sif r1 of MDDataBench v5). Two more refusals are decided from
  the split output before the node begins: `disulfide_site_not_selected`
  (a declared cysteine the selection cannot hold) and
  `residue_range_endpoint_unobserved` (a range end nothing will build); the
  protonation-state names are validated before the split.
- CLI-level options written after the tool name (`--output brief|full`,
  `--log-file`, `--heartbeat-seconds`) are moved in front of it before
  parsing (`_hoist_global_options`), unless the tool declares the same flag;
  argparse otherwise read `--output brief` as an abbreviation of the tool's
  `--output-dir`. `--output` with a path still reaches `--output-dir`.
- `node_id_requires_job_dir`: `--node-id` without `--job-dir`.
- `node_context_required`: a node-required workflow tool (one marked with
  `@node_tool`) ran without both `--job-dir` and `--node-id`.
- `node_missing`: the node id does not exist; the error lists the existing
  ids (of the expected type first) and the create command
  (`node_missing_error` in `mdclaw/node/snapshot.py`, shared by
  `explain_node`, `trace_failure`, `wait_node`, `manage_node_need` and the
  run-time context check).
- `node_type_mismatch`: the selected node's type does not match the tool's
  declared `node_type`; the fix names the open node of the right type or the
  create command.
- `node_terminal` reports a completed or failed node. A failed worker's
  recorded recovery takes precedence over creating a sibling. The hints,
  `next_action`, `next` and `trace_failure` use that same recovery even when
  it requires a new upstream stage.
- `parent_not_completed`: a parent or dependency is not completed. Refused
  before the tool starts so the node stays pending (stage tools that resolve
  their own inputs would otherwise seal it as failed); the fix names the
  parent's stage command or `wait_node`.
- `progress_unreadable`: the job's `progress.json` could not be read even
  after retries (`_load_nodes_strict`: 5 reads, 0.4 s apart) — a transient
  shared-file-system error or a torn index, never reported as a missing
  parent. The node stays pending; rerun the same command.
- `tool_renamed`: a consolidated/renamed tool name was invoked; the message and
  `context.replacement` name the current tool.

Inside tools, `validate_node_execution_context` returns the same kind of
fix-carrying result (`message`, `hints`, `next_action`, `blocking_nodes`,
`dag`), `create_node` answers `parent_required` with `candidate_parents` and
`candidate_commands` when no single open parent of the right type exists,
`invalid_node_type` suggests the stage a made-up name refers to
(`suggest_node_type`; long names such as `minimization` are accepted as
aliases by `normalize_node_type`), and a second `create_node --node-type source` hands back the job's source
node while it is still pending (`reused_existing_node`) or answers
`source_already_exists` naming it once it has run. `update_workflow_state --status completed` is refused
with `node_terminal_transition_reserved` pointing at the stage tool.
Enumerated parameters use `create_choice_error` (`invalid_parameter_value`)
instead of raising.

## Recovery Hint Envelope

When a workflow tool fails with
`code="input_resolution_blocked"` (a parent/dependency node is stuck
`running`/`failed`/`pending` instead of `completed`), the CLI appends a
`recovery_hint` block instead. It is computed via `_build_recovery_hint`
(wrapping `input_resolution_recovery` in `mdclaw/node/inputs.py`) and points the
agent at `action=create_node` for the *blocking node's stage* with a ready-to-run
`next_command`, so a weak agent re-creates the stuck ancestor rather than
re-running the same blocked node. Also best-effort and never contractual.

For general failures, use `trace_failure(job_dir, node_id)` or its CLI alias
`mdclaw trace_failure --job-dir ... --node-id ...`. It reads the failed node,
failure artifacts, events, and parent/dependency statuses, then returns
read-only `recovery_options` and `next_commands`. It does not mutate the DAG or
create retry branches automatically.

SLURM monitoring uses the same failure artifact path. When `check_job` links a
terminal scheduler state to a DAG node, it records available stdout/stderr log
tails from the tracker, job metadata, or standard SLURM log-name fallbacks before
marking failed/zombie nodes. `trace_failure` can therefore explain direct CLI
failures and SLURM-observed failures through one interface.

## Timeouts

Use `get_timeout()` from `_common.py`:

```python
from mdclaw._common import get_timeout

timeout = get_timeout("solvation")
```

## Structured Guardrails

Shared guardrail helpers live in `_common.py` (`CANONICAL_WATER_MODELS` moved
to `mdclaw/chemistry_constants.py`):

```python
from mdclaw._common import (
    normalize_choice,
    create_guardrail_result,
    split_guardrail_results,
    create_validation_error_from_guardrails,
    guardrail_messages,
)
```

Guardrails carry stable `code` strings. Skills and agents should branch on
`code`, not human-readable messages.

Current enforcement points include:

- `amber.build_amber_system`: forcefield/water compatibility.
- `solvation.solvate_structure`: OpenMM fallback water-model limits.
- `slurm.submit_job`: partition, GPU, CPU, node, time, and memory policy.
