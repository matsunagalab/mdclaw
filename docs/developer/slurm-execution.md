# Slurm execution inputs

Choose the workload first. Put scheduler options on the submission itself.

| Workload | Input | Authority and resources |
| --- | --- | --- |
| Generated workflow stage | Internal `MdclawCommand` | The CLI, conditions, DAG and batch membership determine eligibility. Only verified stages can require an automatic GPU allocation. |
| Independent application | `submit_job --external` or `submit_array_job --tasks` with an `external` object per entry | Explicit scheduler resources. No DAG reservation or stage grant. |
| Existing shell code or a hand-written workflow stage | `script` or a DAG task's `command` | Only fixed stage invocations can supply MDClaw conditions. Ambiguous dispatch is refused. |

## Submit an application

The program must be accessible on the workers or installed in the selected image.
These examples assume an installed Python module called `train` and an existing
input file, or an executable called `./solver` in the submission directory.

```bash
mdclaw submit_job --gpus 1 --cpus-per-task 4 --time-limit 02:00:00 \
  --external '{"executable":"python","argv":["-m","train","--platform","cuda","--input-file","data/input file.pdb"],"paths":["data/input file.pdb"]}'

mdclaw submit_array_job --gpus 0 --max-concurrent 2 --tasks '[
  {"external":{"executable":"./solver","argv":["a b",""],"paths":[]}},
  {"external":{"executable":"./solver","argv":["c","*.pdb"],"paths":[]}}
]'
```

For the Python API, pass the same object as `submit_job(external=payload, gpus=1)`
or pass `submit_array_job(tasks=[{"external": payload}], gpus=1)`.
Use exactly one form throughout an array. External entries contain just
`external`. They have no `job_dir`, `node_id`, `batch_node_ids` or `command`.
A single job similarly omits `script` and both DAG fields. Split mixed arrays
without converting any DAG task. Use the original `dag_indices` and
`external_indices` in the error context to map each index to its new
zero-based slot. Keep each job, node, command and dependency. Adjust any
references to array IDs and task indices, including index-dependent
dependencies. If splitting cannot preserve them, revise the schedule first.
MPS requires verified CUDA stages with the original ordered node membership.

Each `argv` item is one literal UTF-8 string. Supply an empty list for no arguments.
NUL bytes cannot be passed. Empty strings, quotes, spaces and newlines are data.
For example, `$INPUT` stays literal, including the dollar sign.
To use a variable, resolve it in the submitting program
before JSON encoding, or let the application read its environment. Use an
independent executable file for an external pipeline that needs shell expansion.
Review the values before submitting. There is no automatic conversion of shell text.

An application's `--platform`, `--device-index`, `--json-input` and tool-like
operands are its own data. Use `gpus` or `gres` for an allocation under the site
policy. An explicit `environment` selects host execution even with an image
configured. The working directory remains the submission directory. `output_dir`
selects submission artifacts. Program lookup and availability on the workers
are runtime requirements.

## Declare application paths

For new submissions supply `external.paths` in each payload, even if empty.
List all shared inputs, including positional files, and existing directories
needed for outputs. For example, a program that reads a model and writes
results can declare `"paths":["models/a.bin","results"]`. Use `"paths":[]`
when no additional paths are required. The application receives only `argv`.
Adding or reordering its arguments cannot change these path declarations.

Paths are literal, resolved from the submission directory. Supply distinct,
existing regular files or directories using their real names. Use the same
names in application arguments. The tracker records absolute paths. Each
declaration is checked for shared storage and bound at that same location
when using a container. A file declaration binds the file itself. Use a
directory to expose its contents. Use canonical names in argv too. Resolving
`subdir/../input` requires access to `subdir` even if only `input` was declared.
Working directory, submission output, host executable
paths and cluster bind settings retain their independent checks.
An existing same-location mount also covers its children and retains its
configured permissions. A mapping in `bind_paths` that remaps a declared
location, its ancestor or its contents is refused.

**Migration.** Omitting the key selects compatibility mode. It still checks
recognized `--*-file` and `--*-dir` options, binding the parent for files.
A standalone `--` in the application's operands now ends this scan. A
separator consumed while selecting the Python program belongs to the
interpreter. Both orderings of
`git ls-files -- --job-dir '*.py'` treat the pathspecs as data. Declare real
paths after that separator explicitly. Compatibility mode can still mistake
data for options or miss positional files. To migrate, identify all the
resources the application actually uses and declare them together.
An explicit list replaces **all** option inference, including for
`--input-file`. Undeclared inputs cannot be checked. No application directory
is created from argv or a declaration.

## Container mounts

Use `configure_container` with `bind_paths` for additional files and directories.
For example, `{"bind_paths":["/shared/models:/models:ro","/shared/results:/results"]}`
exposes models read-only and results at a different name. Each entry is
`src[:/destination[:ro|rw]]`. Relative sources start in the submission
directory. The source follows host symlinks. The default destination keeps
the absolute name supplied, including aliases. Explicit destinations are
absolute names in the image. Use real paths in MDClaw command arguments
and remove intermediate `name/..` components before submitting.

Each task gets a checked, frozen list before reservation. The list combines
configuration, working directory, submission output for single or external
jobs, the task's DAG, overlay checkout and effective inputs. Array and MPS
workflow logs are opened by the host. Sharing a file as an input does not
add its parent. The working directory and configured directories are already
visible, so work outside private input directories when isolating tasks.

Equal mappings coalesce. Different sources or modes for one destination
give `invalid_parameter_value` with the conflicting origins and destination.
Required paths cannot be redirected. Matching read-only parents cover
automatic children. DAG state and known tool outputs require write access.
An explicit writable child can narrow a read-only parent's scope. A read-only
reference directory can sit beside the DAG's writable nodes and events.
Bind the job directory as a unit. Individual file mounts in writable DAG
state block atomic replacement even with `:rw`.
Mount parents precede their children. Avoid child targets that pass through
symlinks or incompatible file types in a mounted parent.

Emitted bind paths cannot contain commas, colons or carriage returns.
The writer quotes embedded double quotes and newlines as CSV, then quotes
the resulting argument for Bash. Missing sources give `container_bind_missing`.
Filesystems local to the submitter give `submission_path_not_shared`.
The worker checks its dynamic MPS pipe against the static destinations
before starting the daemon. Use a canonical absolute `TMPDIR`.

Move mounts from `extra_flags` into `bind_paths`. Unknown flags, positional
arguments, missing values and alternate mount options such as `-B`, `--bind`
and `--mount` give `container_extra_flags_invalid`. Supported flags include
`--nv`, `--rocm`, `--nvccli`, `--cleanenv`, `--no-home`, `--contain`,
`--containall`, `--compat`, `--env NAME=value` and `--env-file FILE`.
See `_supported_flags` for the complete set. The worker clears inherited
`BIND`, `BINDPATH` and `MOUNT` variables with either runtime prefix.
Administratively configured mounts, image contents and later filesystem
changes remain outside the submitter's checks.

## Where validation stops

The external adapter checks the executable and the interpreter options
selecting a Python file or module. The Python family includes `python` and
`pypy` with optional numerical versions, alphabetic build tags on versions,
and the `-dbg` suffix. Direct MDClaw commands, including
`python -m mdclaw._cli`, require the workflow path. Known launcher wrappers,
shell interpreters and inline Python are outside the external contract.
A rejected payload returns `script_arguments_invalid` with a repair suggestion.
Preflight never invokes the submitted program.

The caller controls executable resolution, aliases on disk, application files,
module contents, forwarded arguments, the environment and the selected image.
They must be trusted. This interface provides argument boundaries and scheduler
checks. It cannot prove what a program does, isolate untrusted code, or infer a
workflow stage hidden behind a renamed binary or a forwarding module. Submit
all workflow stages directly with their job and node. The manual compatibility
grammar retains a conservative check for apparent forwarding, a literal logging
check and fixed command boundaries. It does not predict arbitrary function
rebinding, traps or dynamic dispatch.

The generated Bash script uses a quoted argument vector at the execution boundary.
On the host the shell uses `exec --`. An image runtime receives the program and
its argument vector directly. The tracker records the external object with
the Slurm ID and log paths. Check or cancel by job ID. If the submission reply
is lost, follow the marker lookup in `next_action` and check accounting before
retrying. External tasks have no node reservation to prevent a second submission.
For an interrupted client, the exception note gives the lookup. If the process
was killed, find the attempt's `mdclaw-*.sbatch` file under `output_dir` and
use its `#SBATCH --comment` value. Verify the cluster as well as the job ID.
Keep credentials out of arguments, which are present in scripts and records.

## Execution paths

Previously all independent applications needed a shell string.

```mermaid
flowchart LR
    A[Generated stage] --> V[CLI and DAG checks]
    B[Independent application] --> S[Manual shell classification]
    C[Manual stage] --> S
    S --> V
    S --> X[Execution]
    V --> X
    X --> P[Slurm checks and submission]
```

The external adapter now bypasses manual shell classification.

```mermaid
flowchart LR
    A[MdclawCommand] --> V[CLI and DAG checks]
    B[External program and argv] --> T[Literal target validation and declared paths]
    C[Manual shell] --> S[Fixed calls and compatibility checks]
    S -->|Stage| V
    S -->|External| X[Execution]
    S -->|Unknown| R[Refuse and explain]
    V --> X
    T --> X
    X --> P[Resources, site policy, dependencies, paths, environment and image]
    P --> W[Write sbatch script]
    W --> M[Submit, track and recover]
```
