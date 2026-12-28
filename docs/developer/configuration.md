# Configuration

## Environment Setup

```bash
pixi install         # locked environment from pixi.toml + pixi.lock
pixi run mdclaw --version
```

`pixi.toml` plus the committed `pixi.lock` are the authoritative local
development environment: conda-forge scientific dependencies (AmberTools,
OpenMM, RDKit, PDBFixer, `pymol-open-source`) and the PyPI layer (editable
`mdclaw`, git-pinned hpacker / openff-pablo / SST2) resolve into one
multi-platform lockfile. The legacy conda route (`conda env create -f
environment.yml`, env name `mdclaw`) still works but has no lockfile; see
`docs/developer/deploy-v2-plan.md` for the migration state. The PyMOL package
is required only for `render_structure_preview`; when it is missing, that tool
returns `code=pymol_not_available` without blocking MD workflow tools.

## Common Environment Variables

```bash
export MDCLAW_OUTPUT_DIR="."
export MDCLAW_DEFAULT_TIMEOUT=300
export MDCLAW_SOLVATION_TIMEOUT=7200
export MDCLAW_MEMBRANE_TIMEOUT=7200
export MDCLAW_AMBER_TIMEOUT=3600
export MDCLAW_CHARGE_FIT_TIMEOUT=1800
export MDCLAW_MD_SIMULATION_TIMEOUT=3600
export MDCLAW_VISUALIZATION_TIMEOUT=300
export MDCLAW_LOG_LEVEL=WARNING
export MDCLAW_OUTPUT=brief
export MDCLAW_LOG_FILE="$PWD/mdclaw.log"
export MDCLAW_HEARTBEAT_SECONDS=30
export MDCLAW_CACHE_DIR="$HOME/.cache/mdclaw"
export MDCLAW_SLURM_TIMEOUT=120
export MDCLAW_MODULE_LOADS="cuda/12.0 amber/24"
export MDCLAW_MODULE_INIT="/etc/profile.d/modules.sh"
export MDCLAW_SURROGATE_DIR="$HOME/.cache/mdclaw/surrogates"
export MDCLAW_SST2_HOME="$HOME/SST2"   # optional override of the packaged SST2
```

Notes:

- `MDCLAW_LOG_LEVEL` sets what the CLI writes to stderr; the default is
  `WARNING` so that a successful call prints only its JSON on stdout.
  `MDCLAW_LOG_FILE` (or `--log-file`) additionally writes INFO logs to a file.
- `MDCLAW_OUTPUT` selects the default result mode (`brief`, `full`, `id`);
  `--output` overrides it per call. See "Result Envelope And Output Modes" in
  `cli-internals.md`.
- `MDCLAW_HEARTBEAT_SECONDS` sets the interval of the `still running` line on
  stderr while a tool runs (`0` disables it; `--heartbeat-seconds` overrides).
- `MDCLAW_AMBER_TIMEOUT` controls the `build_amber_system` wall-time budget for
  the openmmforcefields `SystemGenerator` build + initial `LocalEnergyMinimizer`
  pass (no tleap is invoked); raise it for very large fusions and glycoproteins.
- `MDCLAW_CHARGE_FIT_TIMEOUT` bounds the fallback ligand charge-fitting step.
  The normal path assigns small-molecule partial charges with OpenFF NAGL
  before `SystemGenerator` sees the molecules; when NAGL is unavailable or
  fails, `GAFFTemplateGenerator` falls back to AM1-BCC via antechamber/sqm.
  A large, highly charged ligand such as AP5 can keep sqm busy for many
  minutes. The value has a hard **floor of 1800 s**: it may be *raised* for an
  exceptionally large ligand but is silently *clamped up* to the floor if set
  lower. This is deliberate — an agent driving the CLI cannot shorten the
  fallback budget and induce a spurious `openmmforcefields_build_timeout`.
  There is no CLI/function argument for it, only this floored env override. On
  expiry the build fails with `code: openmmforcefields_build_timeout`; the
  documented recovery is to re-run the same build node (sqm timing varies) or
  raise this variable — never to hand-roll a custom build script.
- `MDCLAW_MODXNA_DIR` is a legacy/experimental modXNA hook only. Modified
  DNA/RNA is not supported by the standard MD-ready topology path.
- `MDCLAW_ZAFF_DIR` is the folder with the published `ZAFF.prep` and
  `ZAFF.frcmod`, read by `build_amber_system --metal-model zaff` when
  `--zaff-dir` is not given. MDClaw does not ship these files. The tests that
  need them are skipped when it is unset.
- `MDCLAW_MODULE_LOADS` and `MDCLAW_MODULE_INIT` are used for HPC module setup.
- Slurm clients are resolved from `PATH`, without an installation-prefix
  assumption. `MDCLAW_SLURM_PATH` optionally supplies a separate search path
  (e.g. the host PATH for clients bound into a SIF); when explicitly set it
  does not fall back to a different installation. It selects executables,
  not mounts: files and their dependencies must already be visible.
- `MDCLAW_ALLOW_LOCAL_MD=1` lets the MD stage tools (`run_minimization`,
  `run_equilibration`, `run_production`, `run_metadynamics`, `run_sst2`,
  `run_fep`, `add_boresch_restraint`, `run_rounds --executor local`)
  integrate on a Slurm cluster outside an allocation. Without it a
  node-mode run on a host that looks like a Slurm cluster (`SLURM_CONF`,
  `SLURM_CONF_SERVER`, `sbatch`/`squeue` on `MDCLAW_SLURM_PATH` or `PATH`, a
  `slurm.conf` under `/etc/slurm*`, `/usr/local/etc` or `/opt/slurm/etc`, or
  a `.mdclaw_cluster.json` in the working directory or above the job) and
  outside a Slurm job (no `SLURM_JOB_ID`, and no `job_<id>` Slurm cgroup in
  `/proc/self/cgroup`, which still names the job when a container dropped
  the variables with `--cleanenv`) is refused with `md_outside_allocation` and the
  node's `submit_job` command (`mdclaw/simulation/run_guard.py`). For a
  deliberate test, or a workstation that only looks like a cluster. Refusals
  do not mention it: an agent should submit, not bypass. The test suite sets
  it in `tests/conftest.py`.
- `MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS=1` lets `submit_job` / `submit_array_job` /
  `submit_mps_job` accept job, output and script paths under `/tmp`,
  `/var/tmp`, `/dev/shm` or on a memory filesystem, which a compute node
  normally cannot see (`submission_path_not_shared`). Set it only on a
  single-machine Slurm, where jobs run on the submitting host; the test
  suite sets it because pytest's `tmp_path` lives under `/tmp`.
- `MDCLAW_SST2_HOME` is a development override for `run_sst2`: a checkout of
  the matsunagalab/SST2 fork (branch `mdclaw`) whose `src` (and optional
  `.pylib` side-install for `pdb_numpy`) go on the driver's `PYTHONPATH`
  ahead of the packaged copy. The runtime images ship SST2 pinned to the
  commit in `MDCLAW_SST2_REVISION`, so the variable is normally unset. The
  tempering runs as a subprocess; MDClaw never imports the GPL package.
- `MDCLAW_SURROGATE_DIR` controls where isolated model backend venvs are
  stored (`$MDCLAW_SURROGATE_DIR/<model>/venv`). BioEmu and Boltz-2 are never
  installed into the conda `mdclaw` environment.

## Model Backend Runtime

Heavy AI model backends (BioEmu for MD surrogate ensembles, Boltz-2 for
structure prediction) run outside the conda `mdclaw` environment in isolated
venvs, because they ship their own Torch/CUDA stacks that conflict with the
OpenMM `cu118` pin:

```bash
mdclaw setup_model_backend --model bioemu --device cuda
mdclaw setup_model_backend --model boltz  --device cuda
mdclaw check_model_backend  --model bioemu
mdclaw check_model_backend  --model boltz
```

Installs use an isolated venv under `$MDCLAW_SURROGATE_DIR/<model>/venv`
(default: `~/.cache/mdclaw/surrogates/<model>/venv`). Backends are installed at
runtime, not baked into the container image. On a read-only SIF, point
`MDCLAW_SURROGATE_DIR` at a writable (ideally shared) filesystem and bind-mount
it so the venv and model weight caches persist across runs:

```bash
export MDCLAW_SURROGATE_DIR=/shared/fs/mdclaw-model-backends
singularity exec --nv --bind "$MDCLAW_SURROGATE_DIR:$MDCLAW_SURROGATE_DIR" \
  mdclaw.sif mdclaw setup_model_backend --model boltz --device cuda
```

Boltz is pinned to `mdclaw.surrogate_server.BOLTZ_VERSION`.

BioEmu candidate generation uses the backend venv through subprocess:

```bash
mdclaw generate_surrogate_candidates \
  --model bioemu \
  --amino-acid-sequence YYDPETGTWY \
  --num-samples 100 \
  --max-candidates 20 \
  --job-dir <job_dir> \
  --node-id source_001
```

The tool writes a `source_bundle.json` with `source_type="surrogate"` and
`origin.kind="bioemu"`. BioEmu currently supports monomer sequences only; use
Boltz-2 for multimers, ligands, and PTMs.

## Generic Harness Runtime

Non-plugin harnesses do not need a special integration layer. Make `skills/`
readable, put `mdclaw` on `PATH`, and provide one runtime:

- pixi: `pixi install` in the checkout (locked env under `.pixi/`); on NVIDIA
  drivers older than R575 also `pixi install -e cuda118`.
- conda: create `environment.yml` and install the package in that environment.
- SIF: set `MDCLAW_SIF=/path/to/mdclaw.sif`.
- Docker: set `MDCLAW_DOCKER_IMAGE` if using a non-default image.

The launcher, setup and doctor use the same runtime selection. Explicit
`MDCLAW_RUNTIME=pixi|conda|singularity|apptainer|docker` takes priority;
a missing selected environment is an error. See
[Runtime Selection](../agents/deployment.md#runtime-selection) for the full
order and setup behavior. Pixi commands use the installed environment without
automatically updating it; run `pixi install` explicitly when it needs updating.
Within pixi, the environment follows the NVIDIA driver (`cuda118` below R575
when installed, else `default`); `MDCLAW_PIXI_ENV=default|cuda118` overrides it
and refuses when that environment is missing.
The SIF and Docker options provide scientific dependencies, separately from
the agent-facing skill files.

## CLI Basics

```bash
mdclaw --list
mdclaw --version
mdclaw fetch_structure --help
mdclaw fetch_structure --source pdb --pdb-id 1AKE
mdclaw inspect_molecules --structure-file 1AKE.cif
mdclaw solvate_structure --pdb-file merged.pdb --water-model opc --dist 15.0 --salt --saltcon 0.15
mdclaw prepare_complex --json-input '{"structure_file": "1AKE.pdb", "select_chains": ["A"]}'
```

When preserving ligands while narrowing chains, include the ligand's chain as
reported by `inspect_molecules`; `select_chains=["A"]` alone is protein-chain
selection. `inspect_molecules` reports `associated_ligand_candidates` for
same-author ligand candidates. `split_molecules` / `prepare_complex` block
with `code="associated_ligands_require_selection"` instead of silently dropping
those candidates when `ligand` is in `include_types`; pass the recommended
`--include-ligand-ids ...`, pass `--include-associated-ligands`, or omit
`ligand` from `include_types` for ligand-free prep.

Skills reference these tools through the same CLI.
