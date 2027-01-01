"""Read-only checks of the ``mdclaw`` commands inside a submitted script.

A job whose payload the CLI would refuse used to pass ``submit_job`` and die
on the compute node seconds after it started, when the agent had already left
and ``afterok`` cancelled the rest of the chain. MDDataBench v5 (2026-10):
14 attempts lost their first MD job to an argument the parser rejects
(``--nvt_time_ns``, ``--duration-ns``, ``--gpus 1`` inside the script), 3 to
a ``...`` pasted from an example command, and 28 more were refused with
"Cannot validate production CLI before submission: 2", argparse's message
having been swallowed. The parser the CLI builds runs here, before sbatch;
its message comes back with the corrected command when the fix is
unambiguous.

All fixed invocations use the same CLI and node checks. An unresolved
dispatch cannot establish a resource request or a node grant.
"""

from __future__ import annotations

import contextlib
import difflib
import inspect
import io
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from mdclaw._common import create_validation_error
from mdclaw.slurm.execution import PayloadKind
from mdclaw.slurm.shell import Expansion, literal_prefix, shell_commands, variable_width


_INFORMATIONAL = {"--help", "-h", "--version", "--list", "--list-json", "--workflow"}
_NUMBER = re.compile(r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")

# Text an example command carries in place of a value: "<job_dir>",
# "[--dependency afterok:<job>]", a bare "..." (the envelope's next.run_command
# ended in " ..." until 2026-10; three v5 attempts submitted it verbatim).
_ANGLE_PLACEHOLDER = re.compile(r"<[A-Za-z_][\w.:/-]*(?: [\w.:/-]+)*>")
_BRACKET_OPTION = re.compile(r"\[--[\w-]+[^\]]*\]")
_ELLIPSIS_TOKENS = {"...", "…"}


def find_placeholders(text: Optional[str]) -> list[str]:
    """Placeholder text left in a command or script (comment lines aside)."""
    found: list[str] = []
    for line in (text or "").replace("\\\n", "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for pattern in (_BRACKET_OPTION, _ANGLE_PLACEHOLDER):
            for match in pattern.finditer(stripped):
                if match.group(0) not in found:
                    found.append(match.group(0))
        try:
            tokens = shlex.split(stripped, comments=True)
        except ValueError:
            tokens = stripped.split()
        for token in tokens:
            if token in _ELLIPSIS_TOKENS and token not in found:
                found.append(token)
    return found


def script_lines(command: str) -> list[str]:
    """The non-blank, non-comment lines of a script, continuations joined."""
    lines = []
    for raw in (command or "").replace("\\\n", "").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


_TOOLS_CACHE: Optional[dict] = None


def tool_registry() -> dict:
    """The CLI's tool table: the running CLI's, else a one-off discovery."""
    global _TOOLS_CACHE
    from mdclaw import _cli

    if _cli._TOOLS:
        return _cli._TOOLS
    if _TOOLS_CACHE is None:
        _TOOLS_CACHE = _cli._discover_tools()
    return _TOOLS_CACHE


# ---------------------------------------------------------------------------
# Near-miss suggestions for arguments the parser does not know
# ---------------------------------------------------------------------------

_TIME_TO_NS = {"fs": 1e-6, "ps": 1e-3, "ns": 1.0, "us": 1e3}
_VALUE_WITH_UNIT = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*(fs|ps|ns|us)?\s*$", re.I)
_UNIT_SUFFIX = re.compile(r"^(?P<stem>.+)-(?P<unit>fs|ps|ns|us)$")

# Stems agents used for a tool flag (flag names with hyphens and without a
# time unit). Applied only when the tool has the target flag.
_FLAG_STEMS: dict[str, set[str]] = {
    "--simulation-time-ns": {
        "duration", "time", "length", "sim-time", "simulation-time", "simulation-length",
        "production-time", "production-length", "production-duration", "prod-time",
        "total-time", "total-simulation-time", "run-time", "run-length", "md-time",
        "sim-length", "simulation-duration",
    },
    "--temperature-kelvin": {"temperature", "temp", "temp-k", "temperature-k"},
    "--pressure-bar": {"pressure"},
    "--random-seed": {"seed", "rng-seed"},
    "--device-index": {"device", "device-id", "gpu-id", "gpu-index", "cuda-device"},
    "--output-frequency-ps": {
        "output-frequency", "output-interval", "output-freq", "save-interval", "save-frequency",
        "report-interval", "report-frequency", "traj-interval", "trajectory-interval",
        "frame-interval", "write-interval", "dcd-interval",
    },
    "--timestep-fs": {"timestep", "time-step", "dt", "step-size"},
    "--max-iterations": {"iterations", "max-iter", "maxiter", "max-steps", "steps", "n-steps", "nsteps"},
    "--restraint-atoms": {"restraint-atom-selection", "restraint-selection", "restraint-atoms-selection",
                          "restraints", "restraint", "restrain"},
}
# Stems with more than one honest reading: named, never auto-corrected.
_AMBIGUOUS_STEMS: dict[str, tuple[str, ...]] = {
    "equilibration-time": ("--nvt-time-ns", "--npt-time-ns"),
    "eq-time": ("--nvt-time-ns", "--npt-time-ns"),
    "equil-time": ("--nvt-time-ns", "--npt-time-ns"),
    "simulation-time": ("--nvt-time-ns", "--npt-time-ns"),
}
# Targets whose value needs a stated unit before it can be carried over.
_TIME_FLAGS = {"--simulation-time-ns": "ns", "--output-frequency-ps": "ps", "--timestep-fs": "fs"}

# submit_job's own options, misplaced inside the script.
_SUBMIT_JOB_FLAGS = {
    "--gpus", "--gres", "--ntasks", "--nodes", "--cpus-per-task", "--time-limit", "--memory", "--mem",
    "--partition", "--account", "--qos", "--dependency", "--job-name", "--nodelist", "--extra-sbatch",
    "--environment", "--gpus-per-node", "--ntasks-per-node", "--output-dir-slurm",
}
# create_node's options: the node's parents and conditions are fixed there.
_CREATE_NODE_FLAGS = {"--continue-from", "--parent-node-ids", "--conditions", "--label", "--node-type",
                      "--dependency-node-ids"}
# Dynamics settings a minimization has no use for.
_IRRELEVANT_FLAGS = {
    "run_minimization": {"--timestep-fs", "--temperature-kelvin", "--pressure-bar", "--simulation-time-ns",
                         "--nvt-time-ns", "--npt-time-ns", "--nvt-steps", "--npt-steps", "--random-seed",
                         "--output-frequency-ps", "--ensemble"},
}
# Hints for flags that map onto another setting rather than onto one flag.
_FLAG_HINTS = {
    "ensemble": "the ensemble follows --pressure-bar (> 0: NPT, 0: NVT); there is no --ensemble flag",
}


def _normalize_flag(token: str) -> str:
    name = token.split("=", 1)[0].lstrip("-").lower().replace("_", "-")
    return f"--{name}"


def convert_time_value(value: str, from_unit: Optional[str], to_unit: str) -> Optional[str]:
    """``value`` (a number, optionally with a time unit) in ``to_unit``."""
    match = _VALUE_WITH_UNIT.match(str(value))
    if not match:
        return None
    unit = (match.group(2) or from_unit or "").lower()
    if unit not in _TIME_TO_NS:
        return None
    converted = float(match.group(1)) * _TIME_TO_NS[unit] / _TIME_TO_NS[to_unit]
    return f"{converted:.12g}"


@dataclass
class Suggestion:
    argument: list[str]
    replacement: Optional[list[str]]  # None: drop the argument
    confident: bool
    reason: str
    candidates: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        out: dict[str, Any] = {"argument": " ".join(self.argument), "reason": self.reason,
                               "confident": self.confident}
        if self.replacement is not None:
            out["replacement"] = " ".join(self.replacement)
        else:
            out["replacement"] = None
        if self.candidates:
            out["candidates"] = self.candidates
        return out


def _suggest(tool: str, group: list[str], tool_flags: set[str]) -> Suggestion:
    """What an unknown argument group (a flag and its values) probably meant."""
    head = group[0]
    if not head.startswith("-"):
        return Suggestion(group, None, False, f"unexpected value {head!r} with no flag in front of it")
    values = group[1:]
    if "=" in head:
        values = [head.split("=", 1)[1], *values]
    flag = _normalize_flag(head)
    name = flag[2:]
    if flag in tool_flags:
        return Suggestion(group, [flag, *values], True, "flags are spelled with hyphens")
    unit_match = _UNIT_SUFFIX.match(name)
    stem, unit = (unit_match.group("stem"), unit_match.group("unit")) if unit_match else (name, None)
    if unit:
        for other in ("ns", "ps", "fs"):
            target = f"--{stem}-{other}"
            if other != unit and target in tool_flags:
                converted = convert_time_value(values[0], unit, other) if len(values) == 1 else None
                if converted is not None:
                    return Suggestion(group, [target, converted], True,
                                      f"{tool} takes {target} ({values[0]} {unit} = {converted} {other})")
                return Suggestion(group, None, False, f"{tool} takes {target} (in {other})", [target])
    if flag == "--time" and values and re.match(r"^\d+(?:-\d+)?:\d", values[0]):
        return Suggestion(group, None, True,
                          "--time HH:MM:SS is the job's wall time: set --time-limit on the submission")
    for target, stems in _FLAG_STEMS.items():
        if stem not in stems or target not in tool_flags:
            continue
        target_unit = _TIME_FLAGS.get(target)
        if target_unit is None:
            return Suggestion(group, [target, *values], True, f"{tool} takes {target}")
        value_unit = None
        if len(values) == 1:
            match = _VALUE_WITH_UNIT.match(values[0])
            value_unit = match.group(2) if match else None
        if len(values) == 1 and (unit or value_unit):
            converted = convert_time_value(values[0], unit, target_unit)
            if converted is not None:
                return Suggestion(group, [target, converted], True,
                                  f"{tool} takes {target} ({values[0]}{' ' + unit if unit else ''} = "
                                  f"{converted} {target_unit})")
        return Suggestion(group, None, False, f"{tool} takes {target}, in {target_unit}", [target])
    if stem in _AMBIGUOUS_STEMS:
        options = [t for t in _AMBIGUOUS_STEMS[stem] if t in tool_flags]
        if options:
            return Suggestion(group, None, False,
                              f"{tool} sets each stage on its own: {' and/or '.join(options)}", options)
    if flag in _SUBMIT_JOB_FLAGS:
        return Suggestion(group, None, True,
                          f"{flag} is a scheduler option. Remove it from the stage arguments")
    if flag in _CREATE_NODE_FLAGS:
        return Suggestion(group, None, True,
                          f"{flag} belongs to create_node (it fixes the node's parents and conditions); "
                          f"{tool} reads them from the node")
    if flag in _IRRELEVANT_FLAGS.get(tool, set()):
        return Suggestion(group, None, True, f"{tool} has no {flag} (no dynamics run); drop it")
    if name in _FLAG_HINTS:
        return Suggestion(group, None, False, _FLAG_HINTS[name])
    names = sorted(f[2:] for f in tool_flags)
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
    if close:
        best = close[0]
        ratio = difflib.SequenceMatcher(None, name, best).ratio()
        if len(close) == 1 and ratio >= 0.85:
            return Suggestion(group, [f"--{best}", *values], True, f"did you mean --{best}?")
        return Suggestion(group, None, False, "did you mean " + " or ".join(f"--{c}" for c in close) + "?",
                          [f"--{c}" for c in close])
    return Suggestion(group, None, False, f"{tool} has no {flag}; see mdclaw --list-json {tool}")


def _unknown_groups(extras: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    for token in extras:
        if token.startswith("-") and not _NUMBER.match(token):
            groups.append([token])
        elif groups and groups[-1][0].startswith("-"):
            groups[-1].append(token)
        else:
            groups.append([token])
    return groups


def _replace_groups(argv: list[str], fixes: list[tuple[list[str], Optional[list[str]]]]) -> Optional[list[str]]:
    """argv with each unknown group replaced (None drops it), or None when a
    group cannot be located."""
    out = list(argv)
    position = 0
    for group, replacement in fixes:
        index = None
        for i in range(position, len(out) - len(group) + 1):
            if out[i:i + len(group)] == group:
                index = i
                break
        if index is None:
            return None
        new = replacement or []
        out[index:index + len(group)] = new
        position = index + len(new)
    return out


# ---------------------------------------------------------------------------
# Parsing one literal command the way the CLI would
# ---------------------------------------------------------------------------


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.12g}"
    return str(value)


@dataclass
class CommandCheck:
    line: str
    prefix: list[str]
    argv: list[str]
    tool: Optional[str] = None
    info: Optional[dict] = None
    values: dict = field(default_factory=dict)
    explicit: set = field(default_factory=set)
    json_payload: Optional[dict] = None
    target_job_dir: Optional[str] = None
    target_node_id: Optional[str] = None
    informational: bool = False
    log_file: Optional[str] = None
    error: Optional[str] = None           # the parser's own message
    problems: list[str] = field(default_factory=list)
    suggestions: list[Suggestion] = field(default_factory=list)
    corrected_argv: Optional[list[str]] = None

    def rewrite_parameters(self, updates: dict[str, Any], *, remove: set[str]) -> list[str]:
        """Edit scalar tool arguments in the representation the CLI consumes.

        With --json-input only the final payload supplies tool arguments.
        Replace all copies with one, and clear shadowed flags for edited keys.
        Keep the original command and its parsed payload intact.
        """
        flags = {"--" + key.replace("_", "-") for key in remove | updates.keys()}
        drop = flags | {"--no-" + flag[2:] for flag in flags}
        if self.json_payload is not None:
            drop.add("--json-input")
        argv = []
        skip = False
        for i, token in enumerate(self.argv):
            if skip:
                skip = False
                continue
            head, sep, _ = token.partition("=")
            if head in drop:
                skip = (not sep and not head.startswith("--no-") and i + 1 < len(self.argv)
                        and not self.argv[i + 1].startswith("--"))
                continue
            argv.append(token)
        if self.json_payload is not None:
            payload = {k: v for k, v in self.json_payload.items() if k not in remove}
            argv.extend(["--json-input", json.dumps({**payload, **updates})])
        else:
            for key, value in updates.items():
                argv.extend(["--" + key.replace("_", "-"), _format_value(value)])
        return argv

    @property
    def command(self) -> str:
        return shlex.join([*self.prefix, *self.argv])

    def literal_rewrite(self, argv) -> Optional[str]:
        """A dynamic launcher cannot be re-quoted as literal CLI words."""
        if argv is None or not literal_prefix(self.prefix):
            return None
        return shlex.join([*self.prefix, *argv])

    @property
    def corrected_command(self) -> Optional[str]:
        return self.literal_rewrite(self.corrected_argv)

    @property
    def ok(self) -> bool:
        return not self.error and not self.problems


def _argparse_message(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if "error:" in line:
            return line
    return lines[-1] if lines else "the command line could not be parsed"


def _parse_argv(argv: list[str], tool: str | None = None, info: dict | None = None):
    """Parse global and optional tool arguments with the CLI's own parser."""
    from mdclaw import _cli

    hoisted = argv
    if info is not None:
        specs = _cli._tool_param_specs(info["fn"], requires_node=bool(info.get("requires_node")))
        hoisted = _cli._hoist_global_options(argv, {spec.cli_flag for spec in specs})
    parser = _cli._build_parser({tool: info} if info is not None else {})
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stderr(buffer), contextlib.redirect_stdout(io.StringIO()):
            namespace, extras = parser.parse_known_args(hoisted)
    except SystemExit as exc:
        # The CLI parser raises _CliUsageError carrying argparse's message
        # (no usage dump on stderr); a stock parser writes it to stderr.
        message = getattr(exc, "message", None) or buffer.getvalue()
        if getattr(exc, "message", None):
            return None, [], message, hoisted
        return None, [], _argparse_message(message), hoisted
    return namespace, extras, None, hoisted


_INVALID_VALUE = re.compile(r"argument (--[\w-]+): invalid (?:float|int) value: '([^']*)'")


def _repair_value(argv: list[str], message: str) -> Optional[tuple[list[str], Suggestion]]:
    """``--simulation-time-ns 100ps`` -> ``--simulation-time-ns 0.1``."""
    match = _INVALID_VALUE.search(message or "")
    if not match:
        return None
    flag, value = match.group(1), match.group(2)
    if re.match(r"^\d+(?:-\d+)?:\d", value):
        # "--time 00:20:00": argparse read --time as an abbreviation of a
        # tool flag (--timestep-fs); it is the job's wall time.
        for i, token in enumerate(argv[:-1]):
            if argv[i + 1] == value and token.startswith("--") and flag.startswith(token):
                out = argv[:i] + argv[i + 2:]
                return out, Suggestion([token, value], None, True,
                                       f"{token} {value} is the job's wall time: set --time-limit on the submission")
        return None
    unit_match = _UNIT_SUFFIX.match(flag[2:])
    if not unit_match:
        return None
    converted = convert_time_value(value, None, unit_match.group("unit"))
    if converted is None:
        return None
    out = list(argv)
    for i, token in enumerate(out):
        if token == flag and i + 1 < len(out) and out[i + 1] == value:
            out[i + 1] = converted
            return out, Suggestion([flag, value], [flag, converted], True,
                                   f"{flag} takes a number in {unit_match.group('unit')}")
        if token == f"{flag}={value}":
            out[i] = f"{flag}={converted}"
            return out, Suggestion([token], [f"{flag}={converted}"], True,
                                   f"{flag} takes a number in {unit_match.group('unit')}")
    return None


def check_command(line: str, prefix: list[str], argv: list[str], *,
                  job_dir: Optional[str] = None, node_id: Optional[str] = None,
                  _depth: int = 0) -> CommandCheck:
    """Parse one literal mdclaw command exactly as the CLI would and say what
    it would refuse; ``corrected_argv`` when every fix is unambiguous."""
    from mdclaw import _cli

    check = CommandCheck(line=line, prefix=list(prefix), argv=list(argv))

    def recheck(candidate: list[str]) -> Optional[CommandCheck]:
        # A correction is re-checked as its own command, at most a few
        # levels deep and never when it did not change the command.
        if _depth >= 4 or list(candidate) == list(argv):
            return None
        return check_command(line, prefix, candidate, job_dir=job_dir, node_id=node_id, _depth=_depth + 1)
    def query():
        # The CLI configures logging before it prints a list or workflow.
        check.informational = True
        namespace, *_ = _parse_argv(argv, tool, tools.get(tool))
        check.log_file = getattr(namespace, "_log_file", None)
        return check

    tools = tool_registry()
    tool = _cli._detect_subcommand(argv)
    sub = _cli.subcommand_index(argv, _cli.GLOBAL_VALUE_OPTIONS)
    if (any(a.split("=", 1)[0] in _INFORMATIONAL for a in argv[:sub])
            or any(a in {"--help", "-h"} for a in argv)):
        return query()
    problem = _cli.node_id_value_problem(argv, tools)
    if problem:
        check.error = f"--node-id has no value: {problem['reason']}"
        return check
    if tool is None:
        return query()
    if tool not in tools:
        check.tool = tool
        replacement = _cli._RENAMED_TOOLS.get(tool)
        candidates = difflib.get_close_matches(tool, list(tools), n=3, cutoff=0.75)
        remainder = argv[argv.index(tool) + 1:]
        # "mdclaw slurm submit_job" / "mdclaw slurm.submit_job": a namespace in front of a tool.
        stripped = tool.split(".")[-1]
        if stripped in tools and stripped != tool:
            check.corrected_argv = [*argv[:argv.index(tool)], stripped, *remainder]
        elif remainder and _cli._detect_subcommand(remainder) in tools and not remainder[0].startswith("-"):
            check.corrected_argv = [*argv[:argv.index(tool)], *remainder]
        elif len(candidates) == 1 and difflib.SequenceMatcher(None, tool, candidates[0]).ratio() >= 0.85:
            check.corrected_argv = [*argv[:argv.index(tool)], candidates[0], *remainder]
        check.error = f"Unknown MDClaw tool {tool!r}"
        if replacement:
            check.problems.append(f"{tool} was consolidated; use: mdclaw {replacement}")
        elif candidates:
            check.problems.append("did you mean: " + ", ".join(candidates) + "?")
        else:
            check.problems.append("mdclaw --list names every tool")
        if check.corrected_argv:
            again = recheck(check.corrected_argv)
            check.corrected_argv = None if again is None else (again.argv if again.ok else again.corrected_argv)
        return check
    info = tools[tool]
    check.tool, check.info = tool, info
    if info.get("contract_error"):
        check.error = f"Tool {tool!r} cannot be run: its CLI contract is invalid ({info['contract_error']})"
        return check
    specs = _cli._tool_param_specs(info["fn"], requires_node=bool(info.get("requires_node")))
    spec_by_name = {spec.name: spec for spec in specs}
    tool_flags = {spec.cli_flag for spec in specs} | {f"--no-{s.name.replace('_', '-')}" for s in specs
                                                     if s.inner is bool} | {"--json-input"}

    namespace, extras, message, hoisted = _parse_argv(argv, tool, info)
    working = hoisted
    repaired_value = False
    if message:
        repaired = _repair_value(working, message)
        if repaired is None:
            check.error = message
            return check
        # "--simulation-time-ns 100ps": the original is still refused (with
        # the parser's message); the repaired line is the correction.
        working, suggestion = repaired
        check.suggestions.append(suggestion)
        check.error = message
        repaired_value = True
        namespace, extras, message, working = _parse_argv(working, tool, info)
        if message:
            return check
    if extras:
        groups = _unknown_groups(extras)
        suggestions = [_suggest(tool, group, tool_flags) for group in groups]
        check.suggestions.extend(suggestions)
        check.error = f"mdclaw {tool}: error: unrecognized arguments: {' '.join(extras)}"
        if all(s.confident for s in suggestions):
            fixed = _replace_groups(working, [(s.argument, s.replacement) for s in suggestions])
            again = recheck(fixed) if fixed is not None else None
            if again is not None:
                check.corrected_argv = again.argv if again.ok else again.corrected_argv
        return check

    requires_node = bool(info.get("requires_node"))
    try:
        decoded = _cli._decode_tool_arguments(
            namespace, spec_by_name, requires_node=requires_node,
            job_dir_is_data=info.get("job_dir_is_data", _cli.tool_job_dir_is_data(info["fn"])),
        )
    except _cli._CliValueError as exc:
        check.error = str(exc)
        if exc.error["code"] == "unknown_parameter":
            check.problems.extend(exc.error["hints"])
        return check
    check.log_file = namespace._log_file
    check.json_payload = decoded.json_payload
    check.explicit = decoded.explicit
    check.target_job_dir, check.target_node_id = decoded.job_dir, decoded.node_id
    if any("\0" in str(x) for x in (decoded.job_dir, decoded.node_id)):
        check.error = "NUL in job directory or node id"
        return check
    # Model what the function receives after Python fills omitted defaults.
    check.values = {
        spec.name: decoded.kwargs.get(spec.name, None if spec.default is inspect.Parameter.empty else spec.default)
        for spec in specs
    }
    missing = decoded.missing
    if missing:
        check.problems.append(f"{tool} is missing required arguments: {', '.join(missing)}")

    fixed = list(working)
    takes_context = "job_dir" in spec_by_name or "node_id" in spec_by_name
    if requires_node:
        absent = [flag for flag, have in (("--job-dir", check.target_job_dir), ("--node-id", check.target_node_id))
                  if not have]
        if absent:
            check.problems.append(
                f"{tool} is a workflow tool and runs only on a node: the command has no "
                f"{' / '.join(absent)}")
            if job_dir and node_id:
                insert = []
                if not check.target_job_dir:
                    insert += ["--job-dir", str(job_dir)]
                if not check.target_node_id:
                    insert += ["--node-id", str(node_id)]
                fixed = insert + fixed
        elif job_dir and node_id:
            same_job = Path(check.target_job_dir).resolve() == Path(job_dir).resolve()
            if not same_job or check.target_node_id != node_id:
                check.problems.append(
                    f"the command runs {tool} on --job-dir {check.target_job_dir} --node-id "
                    f"{check.target_node_id}, but this submission is for --job-dir {job_dir} "
                    f"--node-id {node_id}")
                script_node = Path(check.target_job_dir) / "nodes" / str(check.target_node_id) / "node.json"
                if not script_node.is_file() and (Path(job_dir) / "nodes" / str(node_id) / "node.json").is_file():
                    fixed = _set_context(fixed, str(job_dir) if not same_job else None,
                                         node_id if check.target_node_id != node_id else None)
                else:
                    fixed = None
    elif (namespace._global_job_dir is not None or namespace._global_node_id is not None) and not takes_context:
        check.problems.append(
            f"{tool} is a standalone helper: --job-dir/--node-id do not apply and the CLI refuses them")
        fixed = _set_context(fixed, None, None, drop=True)
    elif check.target_node_id and not check.target_job_dir:
        check.problems.append("--node-id requires --job-dir")
    if check.problems and fixed is not None and not missing:
        again = recheck(fixed)
        if again is not None and again.ok:
            check.corrected_argv = again.argv
    elif repaired_value and not check.problems:
        check.corrected_argv = working
    return check


def _set_context(argv: list[str], job_dir: Optional[str], node_id: Optional[str], *,
                 drop: bool = False) -> list[str]:
    out: list[str] = []
    skip = False
    for i, token in enumerate(argv):
        if skip:
            skip = False
            continue
        name = token.split("=", 1)[0]
        if name in {"--job-dir", "--node-id"}:
            value = job_dir if name == "--job-dir" else node_id
            if drop:
                skip = "=" not in token
                continue
            if value is not None:
                if "=" in token:
                    out.append(f"{name}={value}")
                else:
                    out.extend([name, value])
                    skip = True
                continue
        out.append(token)
    return out


# ---------------------------------------------------------------------------
# The whole script
# ---------------------------------------------------------------------------


@dataclass
class ScriptCheck:
    commands: list[CommandCheck]
    error: Optional[dict] = None
    shell_commands: list[CommandCheck] = field(default_factory=list)
    kind: PayloadKind = PayloadKind.STRUCTURED
    reason: str = ""

    @property
    def unresolved_shell(self) -> bool:
        return self.kind is PayloadKind.UNKNOWN

    @property
    def all_commands(self) -> list[CommandCheck]:
        return self.commands + self.shell_commands

    @property
    def resource_commands(self) -> list[CommandCheck]:
        return [c for c in self.all_commands if not c.informational]

    @property
    def platforms(self) -> set[str]:
        """Platform values after JSON precedence, quoting and repeated options."""
        return {str(c.values["platform"]).lower() for c in self.resource_commands if "platform" in c.values}


def _quote_script(command: str) -> str:
    return shlex.quote(command)


def placeholder_error(field_name: str, found: list[str], *, command: Optional[str] = None,
                      corrected: Optional[str] = None) -> dict:
    listed = ", ".join(repr(p) for p in found)
    message = f"{field_name} still holds example text ({listed}). Replace it with the intended values."
    hints = ["Replace each placeholder with the actual value for the indicated field."]
    error = create_validation_error(
        field_name, message,
        expected="literal values only", actual=listed,
        hints=hints, code="script_placeholder_unfilled",
        context_extra={"placeholders": found},
    )
    if corrected:
        error["corrected_command"] = corrected
        error["next_action"] = f"Resubmit with --script {_quote_script(corrected)}"
    elif field_name == "dependency":
        error["next_action"] = ("Resubmit with the placeholder in --dependency replaced by the slurm_job_id "
                                "the parent's submit_job returned, or without --dependency: submit_job adds "
                                "the afterok on a queued parent's job itself")
    else:
        error["next_action"] = "Replace the placeholders in the submitted command with real values and resubmit"
    return error


def _placeholder_fix(command: str, found: list[str], job_dir: Optional[str], node_id: Optional[str]) -> Optional[str]:
    """The command with placeholders filled where the value is known."""
    lines = script_lines(command)
    if len(lines) != 1:
        return None
    text = lines[0]
    known = {"<job_dir>": job_dir, "<jd>": job_dir, "<job-dir>": job_dir,
             "<node_id>": node_id, "<node-id>": node_id, "<nid>": node_id}
    for placeholder in found:
        lowered = placeholder.lower()
        if lowered in known and known[lowered]:
            text = text.replace(placeholder, shlex.quote(str(known[lowered])))
        elif placeholder in _ELLIPSIS_TOKENS:
            text = " ".join(tok for tok in text.split(" ") if tok not in _ELLIPSIS_TOKENS)
        elif _BRACKET_OPTION.fullmatch(placeholder):
            text = text.replace(placeholder, " ").strip()
        else:
            return None
    text = text.strip()
    if find_placeholders(text):
        return None
    checked = check_script(text, job_dir=job_dir, node_id=node_id)
    if len(checked.commands) != 1 or checked.shell_commands:
        return None
    again = checked.commands[0]
    if again.informational or not again.tool:
        return None
    return again.literal_rewrite(again.argv) if again.ok else again.corrected_command


class ManualScript:
    """One lexical pass supplies the container guard and the CLI adapter."""

    @staticmethod
    def possible_cli(entry, argv):
        """Only the child argv can select a tool. Never inspect preceding data."""
        from mdclaw._cli_names import (
            GLOBAL_VALUE_OPTIONS, PREFIX_WORDS, canonical_tool_name, first_tool_option, subcommand_index,
        )

        pos = subcommand_index(argv, GLOBAL_VALUE_OPTIONS)
        if variable_width(argv[:pos]):
            return True
        if pos is None:
            return False
        # The CLI can move a misplaced tool option behind a later tool.
        # Its value is not itself a tool selector.
        if first_tool_option(argv, pos) is not None:
            candidates = argv[pos + 1:]
        else:
            candidates = argv[pos:pos + (2 if argv[pos].lower() in PREFIX_WORDS else 1)]
        return any((entry == "mdclaw" and isinstance(w, Expansion)) or canonical_tool_name(w, tool_registry())
                   for w in candidates if not w.startswith("-"))

    def __init__(self, text: str):
        self.text = text
        self.containers = []
        self.changes_identity = False
        self.external = []
        self.reason = ""
        self.cli_context = False
        self.calls = []
        try:
            self.calls = shell_commands(self)
        except ValueError as exc:
            self.reason = str(exc)
            self.kind = PayloadKind.UNKNOWN
        else:
            self.kind = self._kind()

    def _kind(self):
        if self.calls:
            return PayloadKind.MIXED if self.external else PayloadKind.MDCLAW
        return PayloadKind.EXTERNAL


def check_script(command: str | ManualScript, *, job_dir: Optional[str] = None, node_id: Optional[str] = None,
                 field_name: str = "script", script_file: Optional[str] = None) -> ScriptCheck:
    """Feed exact argv from either input adapter to one CLI and context check."""
    from mdclaw.slurm.execution import MdclawCommand

    if isinstance(command, MdclawCommand):
        words = command.argv
        if (len(words) < 2 or words[0] != "mdclaw"
                or any(type(w) is not str or "\0" in w for w in words)):
            return ScriptCheck([], create_validation_error(
                field_name, "Expected mdclaw and a nonempty argument vector without NUL bytes.",
                code="script_arguments_invalid"))
        check = check_command("", ["mdclaw"], list(words[1:]), job_dir=job_dir, node_id=node_id)
        if check.informational:
            check.error = "An automatic task must specify an executable MDClaw tool."
        return ScriptCheck([check], None if check.ok else _arguments_error(check, field_name, None, 1))

    source = command if isinstance(command, ManualScript) else ManualScript(command)
    command = source.text
    found = find_placeholders(command)
    if found:
        corrected = (_placeholder_fix(command, found, job_dir, node_id)
                     if not script_file and source.cli_context else None)
        return ScriptCheck([], placeholder_error(field_name, found, command=command, corrected=corrected),
                           kind=source.kind)
    if job_dir and node_id and source.changes_identity:
        return ScriptCheck([], kind=PayloadKind.UNKNOWN,
                           reason="Keep scheduler identity names and the inherited worker environment intact")
    result = ScriptCheck([], kind=source.kind, reason=source.reason)
    for line, prefix, argv in source.calls:
        check = check_command(line or "", prefix, argv, job_dir=job_dir, node_id=node_id)
        direct = line is not None
        (result.commands if direct else result.shell_commands).append(check)
        if not check.ok and not check.informational and result.error is None:
            result.error = _arguments_error(check, field_name, script_file, len(script_lines(command)))
    return result


def _arguments_error(check: CommandCheck, field_name: str, script_file: Optional[str], n_lines: int) -> dict:
    reasons = [check.error] if check.error else []
    reasons += check.problems
    message = (f"The CLI would refuse this command when the job starts: {'; '.join(reasons)}")
    hints = [s.reason if not s.candidates else f"{' '.join(s.argument)}: {s.reason}"
             for s in check.suggestions]
    if check.tool and check.info:
        hints.append(f"Every parameter of {check.tool}: mdclaw --list-json {check.tool}")
    error = create_validation_error(
        field_name, message,
        expected="a command line the mdclaw CLI accepts",
        actual=check.command,
        hints=hints,
        code="script_arguments_invalid",
        context_extra={"tool": check.tool, "argparse_error": check.error,
                       "problems": check.problems},
    )
    error["suggestions"] = [s.as_dict() for s in check.suggestions]
    corrected = check.corrected_command
    if corrected:
        error["corrected_command"] = corrected
        if script_file or n_lines > 1:
            where = f"the script file {script_file}" if script_file else "the script"
            error["next_action"] = f"In {where}, replace the line `{check.command}` with `{corrected}`, then resubmit"
        else:
            error["next_action"] = f"Resubmit with --script {_quote_script(corrected)}"
    else:
        error["next_action"] = (f"Fix the command ({'; '.join(reasons)}); check it with "
                                f"mdclaw --list-json {check.tool or '<tool>'}, then resubmit")
    return error
