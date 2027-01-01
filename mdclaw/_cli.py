"""MDClaw CLI — invoke any tool directly from the command line.

Usage:
    mdclaw --list                          # List all tools
    mdclaw --list-json [tool]              # Machine-readable tool contract
    mdclaw --version                       # Show version
    mdclaw molstar-mcp                     # Serve the Molstar MCP UI over stdio
    mdclaw <tool> --help                   # Tool-specific help
    mdclaw <tool> [--param value ...]      # Run a tool
    mdclaw <tool> --json-input '{...}'     # Pass all params as JSON

Output is always JSON on stdout; logs go to stderr.
"""

import argparse
import asyncio
import difflib
import inspect
import json
import logging
import os
import re
import shlex
import sys
import threading
import types
import time
import traceback
from pathlib import Path
from typing import NamedTuple, TextIO, Union, get_args, get_origin

from mdclaw import __version__
from mdclaw._benchmark_log import _write_benchmark_harness_record
from mdclaw.confirmation_report import report_confirmation_items
from mdclaw._common import create_validation_error, finalize_error
from mdclaw._envelope import (
    OUTPUT_MODES,
    _load_nodes,
    _load_nodes_strict,
    _next_command_text,
    blocking_ancestor,
    brief_result,
    dag_context,
    helper_stage_hint,
    order_envelope,
    stage_tools_for,
    with_status_line,
    write_result_file,
)
from mdclaw._registry import SERVER_REGISTRY
from mdclaw._cli_names import (
    GLOBAL_FLAG_OPTIONS,
    GLOBAL_VALUE_OPTIONS,
    LIST_REQUESTS,
    NODE_ID_SHAPE,
    PREFIX_WORDS,
    TOOL_ALIASES,
    canonical_tool_name,
    command_text,
    nearest_tools,
    node_id_value_problem,
    option_value,
    subcommand_index,
    tool_option_rewrite,
    tools_taking,
)
from mdclaw.node.snapshot import describe_nodes, node_missing_error, nodes_of_type
from mdclaw.node.lifecycle import sealed_by_this_invocation, track_node_seals
from mdclaw.node.validation import _terminal_node_sealed_response
from mdclaw.node.constants import CANONICAL_FORWARD_NODE_TYPE, DAG_GUIDANCE, NODE_TYPE_ORDER, STAGE_CHAIN_TEXT
from mdclaw._tool_meta import (
    tool_job_dir_is_data,
    tool_node_type,
    tool_parameter_example_map,
    tool_requires_node,
)

# Consolidated tools whose work still exists under another name. Invoking an
# old name returns a structured ``tool_renamed`` error naming the replacement,
# so an agent gets the migration target rather than the generic
# ``tool_not_available`` reply every other unknown name receives. Each value
# must reproduce the OLD tool's behavior, including defaults the replacement
# does not share. Names whose functionality was removed outright belong in
# neither table — they are simply unknown tools.
_RENAMED_TOOLS = {
    "generate_md_evidence_report": "generate_md_report --job-dir <job_dir>",
    "generate_study_evidence_report": "generate_md_report --study-dir <study_dir>",
    "record_study_decision": "record_study_log --record-type decision",
    "record_study_question": "record_study_log --record-type question",
    "record_token_usage": "record_study_log --record-type token_usage",
    "add_node_need": "manage_node_need --action add",
    "clear_node_need": "manage_node_need --action clear",
    "record_node_need_attempt": "manage_node_need --action record_attempt",
    "update_node_status": "update_workflow_state (--node-id/--status)",
    "update_job_params": "update_workflow_state (--params)",
    "download_structure": "fetch_structure --source pdb --pdb-id <ID>",
    "get_alphafold_structure": "fetch_structure --source alphafold --uniprot-id <ID> --format pdb",
    "setup_surrogate_backend": "setup_model_backend --model bioemu",
    "check_surrogate_backend": "check_model_backend --model bioemu",
    "explain_failure": "trace_failure",
}

# Global options that consume a following value, used to locate the subcommand
# token when scanning argv for a renamed tool.
_GLOBAL_VALUE_OPTIONS = GLOBAL_VALUE_OPTIONS
_GLOBAL_FLAG_OPTIONS = GLOBAL_FLAG_OPTIONS

# Set once per invocation from the global flags; read by the emit helpers.
_OUTPUT_MODE = "brief"
_TOOLS: dict[str, dict] = {}
_HEARTBEAT_DEFAULT_SECONDS = 30.0
# The command line as the CLI read it (after argv normalization), for
# next_action commands that repeat it with one thing corrected.
_ARGV: list[str] = []
# Notes on how the command line was read (a server prefix dropped, options
# moved behind the tool); added to the result's warnings.
_ARGV_NOTES: list[str] = []


def _attach_dag_handoff(result, job_dir, node_id):
    """Add the completed node contract to a workflow tool result."""
    if not isinstance(result, dict) or not job_dir or not node_id:
        return result
    result.setdefault("dag_guidance", DAG_GUIDANCE)
    try:
        node = json.loads(
            (Path(job_dir) / "nodes" / node_id / "node.json").read_text()
        )
    except (OSError, json.JSONDecodeError):
        return result
    handoff = {
        "node_id": node_id,
        "status": node.get("status"),
        "artifact_keys": sorted((node.get("artifacts") or {}).keys()),
        "next_node_inputs": "auto_resolved",
    }
    node_type = node.get("node_type") or node.get("type")
    next_node_type = CANONICAL_FORWARD_NODE_TYPE.get(node_type)
    if node.get("status") == "completed" and next_node_type:
        handoff["default_forward_branch"] = {
            "optional": True,
            "node_type": next_node_type,
            "create_command": (
                f"mdclaw create_node --job-dir {Path(job_dir).resolve()} "
                f"--node-type {next_node_type} --parent-node-ids {node_id}"
            ),
        }
    result["dag_handoff"] = handoff
    return result


def _detect_subcommand(argv: list[str]) -> str | None:
    """Return the subcommand token from ``argv``, skipping global options."""
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            option = tok.split("=", 1)[0]
            if option in _GLOBAL_VALUE_OPTIONS and "=" not in tok:
                skip_next = True
            continue
        return tok
    return None


# Output-shaping options that belong to the CLI itself and read the same
# wherever they are written. Agents put them after the tool name too
# ("prepare_complex ... --output brief"), where argparse took "--output" as an
# abbreviation of the tool's "--output-dir" and silently wrote a directory
# named "brief" (032_nanobody_1xfp, 004_membrane_5zkb; campaign v2).
_HOISTED_GLOBAL_OPTIONS = ("--output", "--log-file", "--heartbeat-seconds")


def _hoist_global_options(argv: list[str], tool_flags: set[str]) -> list[str]:
    """Move CLI-level options found after the tool name in front of it.

    Only options the tool itself does not declare are moved, so a tool
    parameter of the same name keeps its value; ``--output`` only with an
    output-mode value, so "--output /some/dir" still reaches the tool's
    ``--output-dir`` as before.
    """
    subcommand = _detect_subcommand(argv)
    if subcommand is None:
        return argv
    at = argv.index(subcommand)
    head, tail = argv[:at], argv[at + 1:]
    moved: list[str] = []
    kept: list[str] = []
    i = 0
    while i < len(tail):
        tok = tail[i]
        option = tok.split("=", 1)[0]
        value = tok.split("=", 1)[1] if "=" in tok else (tail[i + 1] if i + 1 < len(tail) else None)
        if option == "--output" and value not in OUTPUT_MODES:
            kept.append(tok)
            i += 1
            continue
        if option in _HOISTED_GLOBAL_OPTIONS and option not in tool_flags:
            if "=" in tok or i + 1 >= len(tail):
                moved.append(tok)
                i += 1
            else:
                moved.extend(tail[i:i + 2])
                i += 2
            continue
        kept.append(tok)
        i += 1
    return head + moved + [subcommand] + kept if moved else argv


# ---------------------------------------------------------------------------
# Logging: force all loggers to stderr so stdout stays clean JSON
# ---------------------------------------------------------------------------

class _LogTailHandler(logging.Handler):
    """Keep the tail of every log record for failure artifacts.

    stderr shows warnings and above by default (agents merge stderr into the
    JSON stream in half of their invocations, and a clean success must parse),
    but a failure manifest still wants the INFO trail, so it is kept here.
    """

    def __init__(self, limit: int = 65536):
        super().__init__(level=logging.DEBUG)
        self._limit = limit
        self._tail = ""

    def emit(self, record):
        try:
            text = self.format(record) + "\n"
        except Exception:  # noqa: BLE001 - logging must never break the CLI
            return
        self._tail = (self._tail + text)[-self._limit:]

    def get_tail(self) -> str:
        return self._tail

    def reset(self) -> None:
        self._tail = ""


_LOG_TAIL = _LogTailHandler()


def _configure_logging(log_file: str | None = None):
    """stderr gets warnings and above unless MDCLAW_LOG_LEVEL says otherwise.

    ``--log-file`` / ``MDCLAW_LOG_FILE`` receives every record at INFO and
    above, so a quiet stderr costs no evidence.
    """
    root = logging.getLogger()
    root.handlers.clear()
    formatter = logging.Formatter("%(name)s - %(levelname)s - %(message)s")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    env_level = os.getenv("MDCLAW_LOG_LEVEL", "").upper()
    handler.setLevel(getattr(logging, env_level, logging.INFO) if env_level else logging.WARNING)
    root.addHandler(handler)
    _LOG_TAIL.setFormatter(formatter)
    _LOG_TAIL.reset()
    root.addHandler(_LOG_TAIL)
    log_file = log_file or os.getenv("MDCLAW_LOG_FILE")
    if log_file:
        try:
            file_handler = logging.FileHandler(log_file)
        except OSError as exc:
            root.warning("cannot open log file %s: %s", log_file, exc)
        else:
            file_handler.setFormatter(formatter)
            file_handler.setLevel(logging.INFO)
            root.addHandler(file_handler)


class _Heartbeat:
    """Say on stderr that a long tool is still running.

    Agents that saw no output for a minute backgrounded stage tools and
    polled them with ``sleep`` (338 polls in 33 attempts of the 2026-09-10
    campaign). One line every ``interval`` seconds, after a ``delay``, keeps
    the command in the foreground.
    """

    def __init__(self, tool_name: str, stream: TextIO, interval: float, delay: float = 20.0):
        self._tool_name = tool_name
        self._stream = stream
        self._interval = max(float(interval), 1.0)
        self._delay = max(float(delay), 0.0)
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="mdclaw-heartbeat", daemon=True)

    def _run(self) -> None:
        if self._stop.wait(self._delay):
            return
        while not self._stop.is_set():
            elapsed = time.monotonic() - self._started
            try:
                self._stream.write(f"[mdclaw] {self._tool_name} still running after {elapsed:.0f}s\n")
                self._stream.flush()
            except Exception:  # noqa: BLE001 - never let progress output break the tool
                return
            if self._stop.wait(self._interval):
                return

    def start(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)


def _observes_existing_run(result: dict) -> bool:
    """A competing or late invocation never owns the stage's durable result."""
    context = result.get("context")
    return result.get("code") in {"node_terminal", "node_already_running"} or (
        isinstance(context, dict) and context.get("actual_status") in ("completed", "failed")
    )


def _result_file_path(job_dir: str | None, node_id: str | None) -> str | None:
    if not job_dir or not node_id:
        return None
    node_dir = Path(job_dir) / "nodes" / node_id
    return str(node_dir / "result.json") if node_dir.is_dir() else None


def _publish_stage_result(payload: dict, job_dir: str, node_id: str) -> str | None:
    """A DAG snapshot can be stale. Check ownership and publish under node.lock."""
    from mdclaw._lock import file_lock
    from mdclaw.node.io import _read_node_json
    from mdclaw.node.owner import read_owner

    try:
        with file_lock(Path(job_dir) / "nodes" / node_id / "node.lock"):
            node = _read_node_json(job_dir, node_id)
            if not node:
                return None
            if not sealed_by_this_invocation(job_dir, node_id):
                # A local preflight refusal may publish on a free pending
                # node. A queued or running stage has a different owner.
                meta = node.get("metadata") or {}
                if (node.get("status") != "pending" or meta.get("slurm_submission_intent_id")
                        or meta.get("slurm_job_id") or read_owner(job_dir, node_id, strict=True)):
                    return None
            return write_result_file(payload, job_dir, node_id)
    except (OSError, ValueError):
        return None


def _emit_result(
    result,
    *,
    exit_code: int,
    job_dir: str | None = None,
    node_id: str | None = None,
    requires_node: bool = False,
    stderr_tail: str = "",
    stderr_stream: TextIO | None = None,
) -> None:
    """Print the agent-facing envelope and exit.

    Every exit path of the CLI comes through here so the first keys, the
    ``dag``/``next`` blocks, the result file and the output mode are the same
    for successes, refusals and crashes.
    """
    payload = result
    if isinstance(result, dict):
        payload = dict(result)
        if _ARGV_NOTES:
            existing = list(payload.get("warnings") or [])
            payload["warnings"] = existing + [note for note in _ARGV_NOTES if note not in existing]
        context = dag_context(job_dir, node_id, _TOOLS) if job_dir else {}
        for key, value in context.items():
            payload.setdefault(key, value)
        # Use the same DAG snapshot for every continuation hint. In particular
        # a dry prep skips solv, and a pre-created child needs no sibling.
        if context.get("node_status") == "completed":
            step = payload.get("next") or {}
            handoff = payload.get("dag_handoff")
            if isinstance(handoff, dict):
                handoff.pop("default_forward_branch", None)
                if step.get("action") == "create" and step.get("create_command"):
                    handoff["default_forward_branch"] = {
                        "optional": True, "node_type": step["node_type"],
                        "create_command": step["create_command"],
                    }
            if payload.get("code") == "node_terminal":
                continuation = _next_command_text(payload)
                if continuation:
                    payload["next_action"] = continuation
        result_file = (_result_file_path(job_dir, node_id)
                       if requires_node and not _observes_existing_run(payload) else None)
        payload = order_envelope(
            payload,
            node_id=node_id,
            node_status=context.get("node_status"),
            result_file=result_file,
            include_node_keys=requires_node,
        )
        if result_file:
            result_file = _publish_stage_result(payload, job_dir, node_id)
            if not result_file:
                payload.pop("result_file", None)
        if _OUTPUT_MODE == "brief":
            payload = brief_result(payload, result_file=result_file)
        payload = with_status_line(payload)
    stream = stderr_stream or sys.stderr
    if stderr_tail.strip():
        # Agents often merge stderr into the JSON stream; give a parser that
        # sees both a line to split on.
        try:
            stream.write("--- mdclaw result follows on stdout ---\n")
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    try:
        if _OUTPUT_MODE == "id" and isinstance(payload, dict):
            if payload.get("success") is False:
                # ``NODE=$(mdclaw --output id ...)`` used to get an empty
                # string and no word of why (MDDataBench v5, ~36 attempts):
                # stdout stays empty so the capture is visibly empty, and the
                # reason goes to stderr as one JSON line.
                brief = {key: payload.get(key) for key in (
                    "success", "code", "message", "node_id", "next_action") if payload.get(key) is not None}
                stream.write("mdclaw error: " + json.dumps(brief, default=str) + "\n")
                stream.flush()
                exit_code = exit_code or 1
            else:
                print(payload.get("node_id") or payload.get("job_dir") or "")
        else:
            json.dump(payload, sys.stdout, indent=2, default=str)
            print()
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader went away (``| head``). The node's result.json is already
        # written; keep the interpreter from failing again at exit.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
        exit_code = exit_code or 0
    sys.exit(exit_code)


class _WarningDigest:
    """Show each Python warning site a few times, then only count it.

    OpenMM's PDB reader warns once per residue pair ("two consecutive
    residues with same number") on a lipid bilayer; MDDataBench v5 had 51 KB
    of it in seven attempts, burying the result for agents that merge stderr.
    A site is (category, file, line); after ``limit`` lines the rest is one
    summary line at the end.
    """

    def __init__(self, limit: int = 3):
        self._limit = limit
        self._counts: dict[tuple, int] = {}

    def show(self, message, category, filename, lineno, file=None, line=None):
        key = (getattr(category, "__name__", str(category)), filename, lineno)
        self._counts[key] = self._counts.get(key, 0) + 1
        if self._counts[key] > self._limit:
            return
        import warnings

        stream = file or sys.stderr
        try:
            stream.write(warnings.formatwarning(message, category, filename, lineno, line))
        except Exception:  # noqa: BLE001 - a warning must never break the tool
            pass

    def summary(self) -> list[str]:
        return [f"[mdclaw] {count - self._limit} more {name} warnings from {filename}:{lineno} "
                f"suppressed (first {self._limit} shown)"
                for (name, filename, lineno), count in self._counts.items() if count > self._limit]


def _flush_c_stdio() -> None:
    """Flush the C stdio buffers (what compiled libraries print through)."""
    try:
        import ctypes

        ctypes.CDLL(None).fflush(None)
    except Exception:  # noqa: BLE001 - best effort; a missing libc handle is not an error
        pass


class _NativeStdoutToStderr:
    """Send descriptor-level stdout to stderr while a tool runs.

    Compiled libraries print straight to file descriptor 1 (mdtraj's DCD
    reader announces every file it opens, OpenMM plugins log), past Python's
    ``sys.stdout``; buffered in the C stdio layer, that text surfaces at exit,
    after the JSON result, and breaks the agent's parser. For the duration of
    the tool, descriptor 1 is a copy of stderr; the C buffers are flushed and
    the original descriptor restored before the result is printed.
    """

    def __enter__(self):
        self._saved = None
        try:
            self._saved = os.dup(1)
            os.dup2(2, 1)
        except OSError:
            self._saved = None
        return self

    def __exit__(self, *exc):
        if self._saved is None:
            return False
        _flush_c_stdio()
        try:
            os.dup2(self._saved, 1)
        finally:
            os.close(self._saved)
        return False


class _TailCaptureStream:
    """Capture a bounded text tail while optionally teeing writes onward."""

    def __init__(self, wrapped: TextIO, *, limit: int = 65536, tee: bool = True):
        self._wrapped = wrapped
        self._limit = limit
        self._tail = ""
        self._tee = tee

    def write(self, text):
        text = str(text)
        written = self._wrapped.write(text) if self._tee else len(text)
        self._tail = (self._tail + text)[-self._limit:]
        return written

    def flush(self):
        return self._wrapped.flush()

    def get_tail(self) -> str:
        return self._tail

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def _swap_logging_stream(old_stream: TextIO, new_stream: TextIO) -> list[tuple[logging.StreamHandler, TextIO]]:
    """Point root stream handlers at ``new_stream`` while capturing output.

    mdclaw loggers propagate to the root logger (see ``_common.setup_logger``),
    so swapping the root handlers is sufficient to capture tool log output.
    """
    swaps: list[tuple[logging.StreamHandler, TextIO]] = []
    for handler in logging.getLogger().handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and getattr(handler, "stream", None) is old_stream
        ):
            handler.setStream(new_stream)
            swaps.append((handler, old_stream))
    return swaps


def _restore_logging_stream(swaps: list[tuple[logging.StreamHandler, TextIO]]) -> None:
    for handler, old_stream in reversed(swaps):
        try:
            handler.setStream(old_stream)
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Tool discovery
# ---------------------------------------------------------------------------

def _discover_tools() -> dict[str, dict]:
    """Import all servers and collect tool functions from TOOLS dicts.

    Returns:
        dict mapping tool_name -> {
            "fn": callable,
            "is_async": bool,
            "server": str,
            "description": str,
        }
    """
    import importlib

    tools: dict[str, dict] = {}
    for server_name, module_path in SERVER_REGISTRY.items():
        try:
            mod = importlib.import_module(module_path)
        except ImportError as e:
            print(f"Warning: cannot import {module_path}: {e}", file=sys.stderr)
            continue
        module_tools = getattr(mod, "TOOLS", {})
        for tool_name, fn in module_tools.items():
            if tool_name in tools:
                first_server = tools[tool_name]["server"]
                raise ValueError(
                    f"Duplicate tool name '{tool_name}' registered by "
                    f"servers '{first_server}' and '{server_name}'"
                )
            tools[tool_name] = {
                "fn": fn,
                "is_async": inspect.iscoroutinefunction(fn),
                "server": server_name,
                "description": inspect.getdoc(fn) or "",
                "requires_node": tool_requires_node(fn),
                "node_type": tool_node_type(fn),
                "job_dir_is_data": tool_job_dir_is_data(fn),
            }
            try:
                _tool_param_specs(fn, requires_node=tools[tool_name]["requires_node"])
            except TypeError as exc:
                # One tool's broken signature must not take the whole CLI down
                # with a traceback: the tool is listed as not callable and
                # answers with a structured error; every other tool keeps working.
                tools[tool_name]["contract_error"] = str(exc)
                print(f"Warning: tool '{tool_name}' has an invalid CLI contract and is "
                      f"not callable: {exc}", file=sys.stderr)
    return tools


def _tool_contract_error(tool_name: str, info: dict) -> dict:
    message = (f"Tool '{tool_name}' cannot be run: its CLI contract is invalid "
               f"({info.get('contract_error')}).")
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "tool_contract_invalid",
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": [
            "This is a defect in the tool's signature, not in your call; report it "
            "with the message above. Every other tool works: mdclaw --list.",
        ],
        "context": {"tool": tool_name, "contract_error": info.get("contract_error"),
                    "code": "tool_contract_invalid"},
        "recoverable": False,
    }


# ---------------------------------------------------------------------------
# Type helpers for argparse
# ---------------------------------------------------------------------------

def _unwrap_optional(hint):
    """If hint is Optional[X] (Union[X, None]), return (X, True). Else (hint, False)."""
    origin = get_origin(hint)
    if origin is Union or origin is types.UnionType:
        args = get_args(hint)
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == len(args):
            return hint, False
        if len(non_none) == 1:
            return non_none[0], True
        return hint, True  # complex Union — treat as optional
    return hint, False


def _is_list_of_str(hint) -> bool:
    """Check if hint is list[str] or List[str]."""
    return get_origin(hint) is list and get_args(hint) == (str,)


def _is_bare_list(hint) -> bool:
    """True for ``list`` / ``typing.List`` with no element type."""
    if hint is list:
        return True
    return get_origin(hint) is list and not get_args(hint)


def _is_dict_type(hint) -> bool:
    """Check if hint is dict or Dict[...]."""
    return get_origin(hint) is dict or hint is dict


def _is_list_of(hint, element) -> bool:
    """True when hint is a list whose element type is *element* (dict/list)."""
    if get_origin(hint) is not list:
        return False
    args = get_args(hint)
    return bool(args) and (get_origin(args[0]) is element or args[0] is element)


def _takes_json(hint) -> bool:
    """True when the argument expects a JSON string at the CLI boundary.

    Covers ``dict``, ``list[dict]``, and ``list[list[...]]`` (including under
    ``Optional[...]``) — none of these are expressible as a flat CLI list.
    ``list[str]`` stays on the plain ``nargs='+'`` path.
    """
    hint, _ = _unwrap_optional(hint)
    return _is_dict_type(hint) or _is_list_of(hint, dict) or _is_list_of(hint, list)


def _is_path_type(hint) -> bool:
    """True for pathlib.Path CLI parameters, including Optional[Path]."""
    inner, _ = _unwrap_optional(hint)
    return inner is Path


class _ParamSpec(NamedTuple):
    """One CLI-visible tool parameter from a single introspection pass.

    The argparse builder, the ``--list-json`` schema, and kwargs assembly in
    ``main()`` all consume this same view, so they cannot drift apart.
    """

    name: str
    cli_flag: str
    hint: object
    inner: object
    optional: bool
    required: bool
    default: object


def _tool_param_specs(fn, *, requires_node: bool = False) -> list[_ParamSpec]:
    """Compute the CLI parameter specs for a tool function."""
    sig = inspect.signature(fn)
    try:
        hints = {k: v for k, v in inspect.get_annotations(fn, eval_str=True).items()
                 if k != "return"}
    except Exception:
        hints = {}
    specs = []
    for pname, param in sig.parameters.items():
        # Underscore-prefixed kwargs are internal (used by Python callers for
        # dispatch plumbing). They never become CLI flags.
        if pname.startswith("_"):
            continue
        hint = hints.get(pname, param.annotation)
        if hint is inspect.Parameter.empty:
            hint = str  # fallback
        inner, is_optional = _unwrap_optional(hint)
        if _is_bare_list(inner):
            # A bare ``list`` is neither ``list[str]`` (nargs) nor a JSON
            # parameter, so argparse handed the raw string through and the
            # tool unpacked its characters. Refuse the contract instead of
            # guessing (modeller_from_alignment --disulfide-patches, 2026-09-10).
            raise TypeError(
                f"{getattr(fn, '__name__', fn)}.{pname}: bare list annotation; "
                "use list[str], list[dict], list[list[...]] or dict"
            )
        required = (
            param.default is inspect.Parameter.empty and not is_optional
        ) or (
            requires_node and pname in {"job_dir", "node_id"}
        )
        specs.append(_ParamSpec(
            name=pname,
            cli_flag="--" + pname.replace("_", "-"),
            hint=hint,
            inner=inner,
            optional=is_optional,
            required=required,
            default=param.default,
        ))
    return specs


def _coerce_value(value, hint):
    """Coerce a CLI value to the target type."""
    if hint is None or hint is inspect.Parameter.empty:
        return value

    inner, _ = _unwrap_optional(hint)

    if inner is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return _parse_cli_bool(value)
            except argparse.ArgumentTypeError as exc:
                raise ValueError(str(exc)) from exc
        raise ValueError("expected a boolean")
    if inner is int:
        return int(value)
    if inner is float:
        return float(value)
    if inner is str:
        return str(value)
    if inner is Path:
        if isinstance(value, Path):
            return value
        return Path(value)
    if _is_list_of_str(inner):
        # nargs='+' gives us a list already
        if isinstance(value, list):
            return value
        return [value]
    if _takes_json(inner):
        # JSON string -> dict / list[dict]
        if isinstance(value, str):
            return json.loads(value)
        return value
    return value


def _parse_cli_bool(value: str) -> bool:
    """Parse an explicit boolean value while keeping flag-only CLI support."""
    normalized = value.lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise argparse.ArgumentTypeError("expected 'true' or 'false'")


# ---------------------------------------------------------------------------
# argparse construction
# ---------------------------------------------------------------------------

class _CliUsageError(SystemExit):
    """An argparse usage error, raised instead of a usage dump on stderr.

    A ``SystemExit`` (code 2) so callers that parse a command line to vet it
    (``slurm.preflight``) keep catching it; ``str()`` is argparse's message,
    where a bare ``SystemExit(2)`` made those callers report "2".
    """

    def __init__(self, message: str):
        super().__init__(2)
        self.message = message

    def __str__(self) -> str:
        return self.message


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D102 - argparse hook
        raise _CliUsageError(message)


# A flag written without its unit or plural ending still means the one flag
# that adds only that ending (``--temperature`` for ``--temperature-kelvin``,
# ``--residue-range`` for ``--residue-ranges``); every other prefix is refused.
# argparse's own prefix matching read ``--output /tmp/x`` as ``--output-dir``
# and ``--forcefield ff14SB`` as build_openmm_system's ``--forcefield-xml``.
_FLAG_COMPLETIONS = frozenset({
    "s", "-kelvin", "-k", "-bar", "-atm", "-fs", "-ps", "-ns", "-us", "-nm", "-angstrom",
    "-molar", "-seconds", "-ns-per-day",
})


def _complete_flag(token: str, option_strings) -> str:
    """``token`` with a unit/plural-only abbreviation completed, else unchanged."""
    if not token.startswith("--") or token == "--":
        return token
    option, sep, value = token.partition("=")
    if option in option_strings:
        return token
    matches = [o for o in option_strings if o.startswith("--") and o.startswith(option)]
    if len(matches) == 1 and matches[0][len(option):] in _FLAG_COMPLETIONS:
        return matches[0] + (sep + value if sep else "")
    return token


class _ToolArgumentParser(_CliArgumentParser):
    """A tool's parser: exact flags only, plus unit/plural completions."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def parse_known_args(self, args=None, namespace=None):  # noqa: D102 - argparse hook
        supplied = set()
        if args is not None:
            completed = []
            for token in args:
                if token == "--":
                    break
                token = _complete_flag(token, self._option_string_actions)
                completed.append(token)
                action = self._option_string_actions.get(token.partition("=")[0])
                if action is not None:
                    supplied.add(action.dest)
            args = completed + list(args)[len(completed):]
        parsed, extras = super().parse_known_args(args, namespace)
        parsed._supplied_flags = supplied
        return parsed, extras


def _build_parser(tools: dict[str, dict]) -> argparse.ArgumentParser:
    """Build the top-level parser and one subparser per tool."""
    parser = _CliArgumentParser(
        prog="mdclaw",
        description=(
            "MDClaw CLI: MD workflow stages as one job DAG. Each stage is "
            "create_node -> (explain_node) -> stage tool with --job-dir/--node-id; "
            "inputs resolve from the parent node. Results are JSON on stdout."
        ),
        epilog=(
            "Stages and their tools: mdclaw --workflow | all tools: mdclaw --list | "
            "one tool's parameters: mdclaw --list-json <tool> | mdclaw <tool> --help | "
            "Molstar MCP service: mdclaw molstar-mcp"
        ),
    )
    parser.add_argument("--version", action="version", version=f"mdclaw {__version__}")
    parser.add_argument(
        "--list", action="store_true", dest="list_tools",
        help="List all tools: stage tools by DAG stage, then the rest by server.",
    )
    parser.add_argument(
        "--workflow", action="store_true", dest="show_workflow",
        help="Describe the job DAG: stage order, stage tools, the per-stage commands and rules.",
    )
    parser.add_argument(
        "--list-json", nargs="?", const="", default=None,
        dest="list_tools_json", metavar="TOOL",
        help=(
            "List available tools and CLI parameters as machine-readable JSON; "
            "optionally show one exact tool."
        ),
    )
    parser.add_argument(
        "--job-dir", type=str, default=None, dest="_global_job_dir", metavar="JOB_DIR",
        help="Job directory for node-based state tracking (schema v3).",
    )
    parser.add_argument(
        "--node-id", type=str, default=None, dest="_global_node_id", metavar="NODE_ID",
        help="Node ID for node-based state tracking (requires --job-dir).",
    )
    parser.add_argument(
        "--output", choices=list(OUTPUT_MODES), default=os.getenv("MDCLAW_OUTPUT", "brief"),
        dest="_output_mode",
        help=(
            "brief (default): envelope first, large values stubbed and kept in the node's "
            "result.json; full: everything inline; id: only the node id (create_node)."
        ),
    )
    parser.add_argument(
        "--log-file", type=str, default=None, dest="_log_file", metavar="PATH",
        help="Write INFO logs to this file; stderr then carries warnings only (MDCLAW_LOG_FILE).",
    )
    parser.add_argument(
        "--heartbeat-seconds", type=float, default=None, dest="_heartbeat_seconds", metavar="SECONDS",
        help="Progress line interval on stderr while a tool runs; 0 disables (MDCLAW_HEARTBEAT_SECONDS).",
    )

    # ``metavar`` and no per-parser ``help`` keep ``mdclaw --help`` to one
    # screen; the 80-tool index is ``--list`` and one tool's help is
    # ``mdclaw <tool> --help`` (both unchanged).
    subparsers = parser.add_subparsers(dest="tool_name", metavar="<tool>",
                                       parser_class=_ToolArgumentParser)

    for tool_name, info in sorted(tools.items()):
        if info.get("contract_error"):
            continue
        fn = info["fn"]
        desc_first_line = (info["description"].split("\n")[0].strip()
                          if info["description"] else "")
        if info.get("requires_node"):
            description = (
                f"{desc_first_line}\n\n"
                "CLI workflow contract: DAG-only. Pass --job-dir and --node-id "
                "after create_node and explain_node. Input artifacts are resolved "
                "from the DAG; file arguments cannot override DAG inputs. Use "
                f"'mdclaw --list-json {tool_name}' for the complete parameter schema."
            )
        else:
            description = info["description"]
        sub = subparsers.add_parser(
            tool_name,
            description=description,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        sub.add_argument(
            "--json-input", type=str, default=None,
            help="Pass all parameters as a JSON string.",
        )


        for spec in _tool_param_specs(fn, requires_node=bool(info.get("requires_node"))):
            default = spec.default if spec.default is not inspect.Parameter.empty else None
            if spec.inner is bool:
                default_val = spec.default if spec.default is not inspect.Parameter.empty else False
                sub.add_argument(
                    spec.cli_flag,
                    nargs="?",
                    const=True,
                    type=_parse_cli_bool,
                    default=default_val,
                    help=f"(bool: true/false, default: {default_val})",
                )
                sub.add_argument(
                    f"--no-{spec.name.replace('_', '-')}",
                    dest=spec.name,
                    action="store_false",
                    default=argparse.SUPPRESS,
                    help=f"(set {spec.name}=false)",
                )
            elif _is_list_of_str(spec.inner):
                sub.add_argument(
                    spec.cli_flag,
                    nargs="+",
                    action="extend",
                    default=default,
                    help="(list of str, required)" if spec.required else "(list of str)",
                )
            elif _takes_json(spec.inner):
                example = (
                    '\'{"key":"val"}\''
                    if _is_dict_type(spec.inner)
                    else '\'[{"key":"val"}, ...]\''
                )
                examples = tool_parameter_example_map(fn).get(spec.name)
                if examples:
                    # Use the same machine-readable example as --list-json.
                    literal = json.dumps(examples[0], ensure_ascii=False, separators=(",", ":"))
                    example = shlex.quote(literal).replace("%", "%%")
                sub.add_argument(
                    spec.cli_flag,
                    type=str,
                    default=default,
                    help=(
                        f"(JSON string, e.g. {example}, required)" if spec.required
                        else f"(JSON string, e.g. {example})"
                    ),
                )
            else:
                if spec.inner is int:
                    arg_type, label = int, "int"
                elif spec.inner is float:
                    arg_type, label = float, "float"
                elif _is_path_type(spec.inner):
                    arg_type, label = Path, "Path"
                else:
                    arg_type, label = str, "str"
                sub.add_argument(
                    spec.cli_flag,
                    type=arg_type,
                    default=default,
                    help=(
                        f"({label}, default: required)" if spec.required
                        else f"({label}, default: {default})"
                    ),
                )

    return parser


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------

def _run_tool(fn, is_async: bool, kwargs: dict):
    """Execute a tool function (sync or async) and return its result."""
    if is_async:
        return asyncio.run(fn(**kwargs))
    return fn(**kwargs)


def _build_recovery_hint(job_dir: str, node_id: str) -> dict | None:
    """Return a recovery suggestion when a tool fails on an unresolved parent.

    When a workflow tool fails with ``input_resolution_blocked`` because a parent
    node is stuck
    ``running``/``failed``/``pending``, surface a structured ``create_node``
    suggestion for the blocking parent's stage so a weak agent re-creates the
    stuck ancestor instead of re-running the same blocked node. Best-effort;
    any error is swallowed (the hint is not part of the tool contract).
    """
    try:
        from mdclaw._node import input_resolution_recovery

        return input_resolution_recovery(job_dir, node_id)
    except Exception:
        return None


def _fail_node_if_running(job_dir: str | None, node_id: str | None, errors: list[str]) -> bool:
    """Seal a node the tool began but never finished.

    A tool that calls ``begin_node`` and then raises leaves the node ``running``
    with no ``tool_failed`` event: the next attempt starts on a node that looks
    busy, and ``inspect_job`` reports a stage in progress that nothing is
    running. This is the CLI's last line: whatever the tool, a node that is
    still ``running`` when its process is about to exit with an error is
    failed here. Returns True when a status change was made.
    """
    if not job_dir or not node_id:
        return False
    try:
        from mdclaw._node import fail_node, read_node

        if read_node(job_dir, node_id).get("status") != "running":
            return False
        fail_node(job_dir, node_id, errors=list(errors))
        return True
    except Exception:  # noqa: BLE001 - never mask the failure being reported
        return False


def _record_cli_node_failure(
    *,
    job_dir: str | None,
    node_id: str | None,
    tool_name: str,
    result: dict,
    exit_code: int,
    stdout_tail: str | None = None,
    stderr_tail: str | None = None,
    traceback_text: str | None = None,
) -> None:
    """Best-effort CLI-level failure evidence persistence for DAG nodes."""
    if not job_dir or not node_id or _observes_existing_run(result):
        return
    try:
        from mdclaw._node import cli_argv, read_node, record_node_failure

        # A refusal before the tool started - a recoverable argument error, or
        # a tool result that says the node is still pending (the
        # ``fail_node_from_result`` path: prepare_complex refusing at the
        # split) - is a corrected invocation of the same pending node, not a
        # failed attempt. Recording it here without ``keep_pending`` would
        # seal the node the tool deliberately left open. A refusal that names
        # the node's status as queued or running left a node another run owns
        # untouched (an MD stage refused on the login node while its Slurm job
        # holds it): sealing it here would fail that job's node.
        status = read_node(job_dir, node_id).get("status")
        sealed_here = sealed_by_this_invocation(job_dir, node_id)
        if status in ("completed", "failed") and not sealed_here:
            return
        if status == "pending" and (
            result.get("node_status") == "pending"
            or (
                result.get("error_type") == "ValidationError"
                and result.get("recoverable") is True
            )
        ):
            return
        if status in ("queued", "running") and result.get("node_status") == status:
            return

        record_node_failure(
            job_dir,
            node_id,
            result,
            tool=tool_name,
            argv=cli_argv(),
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            traceback_text=traceback_text,
            # A worker may seal the node after our read. Only a seal we
            # made ourselves authorizes enriching its failure bundle.
            same_invocation=sealed_here,
        )
    except Exception:
        # Failure recording must never mask the tool failure that is already
        # being returned to the caller.
        return


def _json_stdout_tail(payload: dict) -> str:
    return json.dumps(payload, indent=2, default=str) + "\n"


def _report_confirmation_items_safely(result: object) -> None:
    """Keep optional human rendering from invalidating a completed tool result."""
    if not isinstance(result, dict) or not result.get("confirmation_needed"):
        return
    try:
        report_confirmation_items(result["confirmation_needed"])
    except Exception as exc:  # noqa: BLE001 - final JSON remains authoritative
        logging.getLogger(__name__).warning(
            "Could not render confirmation_needed summary; the structured result "
            "remains available: %s: %s",
            type(exc).__name__,
            exc,
        )


def _json_error_and_exit(
    error: dict,
    *,
    job_dir: str | None = None,
    node_id: str | None = None,
    requires_node: bool = False,
    exit_code: int = 1,
) -> None:
    _emit_result(finalize_error(error), exit_code=exit_code, job_dir=job_dir, node_id=node_id,
                 requires_node=requires_node)


def _node_type_preflight_error(
    *,
    tool_name: str,
    job_dir: str,
    node_id: str,
    expected_node_type: str,
) -> dict | None:
    """Return a structured error for a wrong-type or terminal workflow node."""
    actual_node_type = None
    actual_status = None
    node = None
    try:
        from mdclaw._node import read_node

        node = read_node(job_dir, node_id)
        actual_node_type = node.get("node_type")
        actual_status = node.get("status")
    except FileNotFoundError:
        code = "node_missing"
        message = f"Node '{node_id}' does not exist under {job_dir}"
    except (AttributeError, OSError, ValueError) as exc:
        code = "node_json_invalid"
        message = f"Cannot read node '{node_id}': {exc}"
    else:
        if actual_node_type != expected_node_type:
            code = "node_type_mismatch"
            message = (
                f"Tool '{tool_name}' requires a '{expected_node_type}' node, but "
                f"'{node_id}' has type '{actual_node_type}'"
            )
        elif actual_status in {"completed", "failed"}:
            code = "node_terminal"
            message = (
                f"Node '{node_id}' is terminal (status={actual_status!r}); "
                "create a new node instead"
            )
        else:
            nodes = None
            try:
                nodes, _params = _load_nodes_strict(job_dir)
            except ValueError as exc:
                # An unreadable index is not a missing parent: say so and
                # leave the node pending so the same command can be rerun.
                code = "progress_unreadable"
                message = (
                    f"progress.json of {job_dir} could not be read ({exc}); '{node_id}' "
                    "stays pending (not spent) — rerun the same command"
                )
            if nodes is not None:
                blocker = blocking_ancestor(node, nodes)
                if blocker is None:
                    return None
                # Refuse here, before the tool starts: a stage tool that resolves
                # its inputs itself seals the node as failed on a pending parent,
                # which spends a node the agent only ran too early (chains of
                # pending nodes are legitimate since parent auto-resolution
                # accepts open parents).
                code = "parent_not_completed"
                message = (
                    f"Parent '{blocker[0]}' of '{node_id}' is {blocker[1]}; '{node_id}' "
                    "cannot run yet and stays pending (not spent)"
                )

    error = create_validation_error(
        "node_id",
        message,
        code=code,
        actual=actual_node_type,
        expected=expected_node_type,
    )
    error["context"].update({
        "tool": tool_name,
        "job_dir": job_dir,
        "node_id": node_id,
        "expected_node_type": expected_node_type,
        "actual_node_type": actual_node_type,
        "actual_status": actual_status,
    })
    hints, next_action = _preflight_fix(
        code, tool_name=tool_name, job_dir=job_dir, node_id=node_id,
        expected_node_type=expected_node_type, actual_status=actual_status,
        node=node if code in {"node_terminal", "parent_not_completed"} else None,
    )
    if hints:
        error["hints"] = hints
    if next_action:
        error["next_action"] = next_action
    return error


def _argv_without_node_context() -> str | None:
    """This invocation with ``--job-dir`` / ``--node-id`` (and their values) removed."""
    if not _ARGV:
        return None
    kept, skip = [], False
    for tok in _ARGV:
        if skip:
            skip = False
            continue
        option = tok.split("=", 1)[0]
        if option in ("--job-dir", "--node-id"):
            skip = "=" not in tok
            continue
        kept.append(tok)
    return command_text(kept)


def _argv_command(node_id: str | None = None, *, fallback: str | None = None) -> str:
    """This invocation as a command line, optionally with another --node-id."""
    argv = list(_ARGV)
    if not argv and fallback:
        return fallback
    if node_id is not None:
        for i, tok in enumerate(argv):
            if tok == "--node-id" and i + 1 < len(argv):
                argv[i + 1] = node_id
                break
            if tok.startswith("--node-id="):
                argv[i] = f"--node-id={node_id}"
                break
    return command_text(argv)


def _preflight_fix(code, *, tool_name, job_dir, node_id, expected_node_type,
                   actual_status, node=None):
    """Hints and the next command for a preflight refusal.

    The refusal used to name the invariant only; agents then re-ran the same
    command or guessed ids (18 ``node_terminal`` and 12 ``node_missing``-class
    errors on 2026-09-10). Name the node to use or the command that creates it.
    """
    nodes, params = _load_nodes(job_dir)
    if code == "parent_not_completed":
        from mdclaw._envelope import _chain_command

        blocker_id, blocker_status = blocking_ancestor(node or {}, nodes) or (None, None)
        blocker_type = (nodes.get(blocker_id) or {}).get("type")
        rerun = _argv_command(fallback=f"mdclaw --job-dir {job_dir} --node-id {node_id} {tool_name}")
        hints = ["Parents run first; the CLI does not run them for you. This node is not "
                 "spent: rerun the same command once the parent is completed, or submit "
                 "it now behind the parent's Slurm job (submit_job --dependency afterok)."]
        if blocker_status == "failed":
            trace = f"mdclaw trace_failure --job-dir {job_dir} --node-id {blocker_id}"
            hints.append(f"'{blocker_id}' failed; re-running '{node_id}' cannot succeed.")
            return hints, (f"{trace}, then create a NEW {blocker_type} node and a NEW "
                           f"{expected_node_type} node from it")
        if blocker_status in {"running", "queued"}:
            chain = _chain_command(job_dir, node_id, node or {}, nodes, _TOOLS, params)
            if chain:
                hints.append(f"To not wait: {chain['chain_command']}")
            return hints, (f"mdclaw wait_node --job-dir {job_dir} --node-id {blocker_id}; "
                           f"then rerun: {rerun}")
        tools = stage_tools_for(blocker_type, _TOOLS, params)
        tool = tools[0] if tools else f"<{blocker_type} stage tool>"
        return hints, (f"Run the parent first: mdclaw --job-dir {job_dir} --node-id {blocker_id} {tool} "
                       f"(with its stage options); then rerun: {rerun}")
    if code == "node_missing":
        missing = node_missing_error(job_dir, node_id, expected_type=expected_node_type)
        return missing["hints"], missing["next_action"]
    if code == "node_type_mismatch":
        same = nodes_of_type(nodes, expected_node_type)
        open_same = [nid for nid in same if nodes[nid].get("status") in ("pending", "queued", "running")]
        hints = [
            f"{tool_name} runs on {expected_node_type} nodes; "
            + (f"existing: {describe_nodes(nodes, same)}" if same
               else f"this job has no {expected_node_type} node yet")
        ]
        if len(open_same) == 1:
            return hints, _argv_command(open_same[0], fallback=(
                f"mdclaw --job-dir {job_dir} --node-id {open_same[0]} {tool_name}"))
        actual_type = (nodes.get(node_id) or {}).get("type")
        if (CANONICAL_FORWARD_NODE_TYPE.get(actual_type) == expected_node_type
                and actual_status == "completed"):
            return hints, (f"mdclaw create_node --job-dir {job_dir} --node-type {expected_node_type} "
                           f"--parent-node-ids {node_id}, then run {tool_name} on the returned node_id")
        return hints, (f"mdclaw create_node --job-dir {job_dir} --node-type {expected_node_type} "
                       f"(parent auto-resolved), then run {tool_name} on the returned node_id")
    if code == "node_terminal":
        sealed = _terminal_node_sealed_response(node_id, actual_status, node=node, job_dir=job_dir)
        return sealed["hints"], sealed["next_action"]
    return [], None


def _unknown_parameter_error(tool_name, unknown, spec_by_name, *, requires_node,
                             job_dir=None, node_id=None) -> dict:
    """``unknown_parameter`` instead of the TypeError the tool would raise.

    Seen 21 times on 2026-09-10 as ``unhandled_exception`` ("got an unexpected
    keyword argument 'job_dir'"), mostly helpers called with node context.
    """
    import difflib

    accepted = sorted(spec_by_name)
    hints = []
    for name in unknown:
        close = difflib.get_close_matches(name, accepted, n=2, cutoff=0.6)
        if close:
            hints.append(f"'{name}': did you mean {' or '.join(repr(c) for c in close)}?")
    if {"job_dir", "node_id"} & set(unknown) and not requires_node:
        hints.append(helper_stage_hint(tool_name, job_dir, node_id) or (
            f"{tool_name} takes no node context (job_dir/node_id); it is a standalone helper."))
    if len(accepted) <= 30:
        hints.append(f"Accepted parameters: {', '.join(accepted)}")
    else:
        hints.append(f"Accepted parameters: mdclaw --list-json {tool_name}")
    message = f"{tool_name} does not accept: {', '.join(unknown)}"
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "unknown_parameter",
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "context": {"tool": tool_name, "unknown_parameters": unknown,
                    "accepted_parameters": accepted, "code": "unknown_parameter"},
        "recoverable": True,
    }


def _node_context_not_applicable_error(tool_name, *, job_dir=None, node_id=None) -> dict:
    """A helper was given ``--job-dir/--node-id``; it would silently ignore them."""
    stage_hint = helper_stage_hint(tool_name, job_dir, node_id)
    message = (
        f"{tool_name} is a standalone helper: --job-dir/--node-id do not apply and "
        "would be ignored (it reads and writes no node state)."
    )
    hints = [stage_hint] if stage_hint else [
        f"Run {tool_name} without --job-dir/--node-id; only stage tools "
        "(mdclaw --workflow) record node state."
    ]
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "node_context_not_applicable",
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "next_action": (stage_hint.split(": ", 2)[-1] if stage_hint
                        else _argv_without_node_context() or f"mdclaw {tool_name}"),
        "context": {"tool": tool_name, "job_dir": job_dir, "node_id": node_id,
                    "code": "node_context_not_applicable"},
        "recoverable": True,
    }


def _attach_receipt(result, *, tool_name: str, node_type, explicit: dict, node_mode: bool):
    """Add the ``applied`` receipt and use its summary as the success message."""
    if not isinstance(result, dict) or result.get("success") is False:
        return result
    try:
        from mdclaw._receipt import build_receipt

        receipt = build_receipt(tool_name=tool_name, node_type=node_type, result=result,
                                explicit=explicit, node_mode=node_mode)
    except Exception as exc:  # noqa: BLE001 - a receipt must never break a completed run
        logging.getLogger(__name__).warning("Could not build the applied receipt: %s: %s",
                                            type(exc).__name__, exc)
        return result
    result["applied"] = receipt
    if not result.get("message"):
        handoff = result.get("dag_handoff") if isinstance(result.get("dag_handoff"), dict) else {}
        prefix = " ".join(str(part) for part in (handoff.get("node_id"), handoff.get("status")) if part)
        result["message"] = f"{prefix}: {receipt['summary']}" if prefix else receipt["summary"]
    return result


class _CliValueError(ValueError):
    """Carry a structured refusal without printing, exiting, or touching a job."""

    def __init__(self, error: dict):
        super().__init__(error["message"])
        self.error = error


def _load_json_cli(value: str, field: str):
    try:
        return json.loads(value)
    except (ValueError, RecursionError) as exc:
        detail = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise _CliValueError(create_validation_error(
            field, f"Invalid JSON: {detail}", code="invalid_json_input", actual=value,
            expected="Valid JSON object or array as required by the argument",
        )) from exc


class _DecodedArguments(NamedTuple):
    kwargs: dict
    explicit: set[str]
    missing: list[str]
    job_dir: str | None
    node_id: str | None
    json_payload: dict | None


def _decode_tool_arguments(args: argparse.Namespace, spec_by_name: dict[str, _ParamSpec],
                           *, requires_node: bool, job_dir_is_data: bool) -> _DecodedArguments:
    """Resolve an already parsed CLI invocation without running any tool.

    A nonempty final --json-input replaces all tool flags. Keep its original
    representation for suggested repairs, and leave omitted Python defaults
    out of kwargs. Global context is separate from the tool flags.
    """
    specs = spec_by_name.values()
    global_job, global_node = args._global_job_dir, args._global_node_id
    payload = None
    kwargs = {}
    if args.json_input:
        payload = _load_json_cli(args.json_input, "--json-input")
        if not isinstance(payload, dict):
            raise _CliValueError(create_validation_error(
                "--json-input", "must be a JSON object of parameter names to values",
                code="invalid_json_input", actual=type(payload).__name__, expected="JSON object",
            ))
        unknown = sorted(payload.keys() - spec_by_name.keys())
        if unknown:
            raise _CliValueError(_unknown_parameter_error(
                args.tool_name, unknown, spec_by_name, requires_node=requires_node,
                job_dir=global_job or payload.get("job_dir"), node_id=global_node or payload.get("node_id"),
            ))
        explicit = set(payload)
        for name, value in payload.items():
            spec = spec_by_name[name]
            try:
                kwargs[name] = None if value is None else _coerce_value(value, spec.hint)
            except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                raise _CliValueError(create_validation_error(
                    spec.cli_flag, f"Invalid --json-input value for {name}: {exc}",
                    code="invalid_json_input", expected=_type_label(spec.hint), actual=str(value),
                )) from exc
    else:
        explicit = args._supplied_flags & spec_by_name.keys()
        for spec in specs:
            value = vars(args).get(spec.name)
            if value is None:
                continue
            if _takes_json(spec.hint) and isinstance(value, str):
                value = _load_json_cli(value, spec.cli_flag)
            kwargs[spec.name] = value

    # Job data keeps its spelling, even with a separate global --job-dir.
    for name, value in (("job_dir", global_job), ("node_id", global_node)):
        if value is not None and name in spec_by_name:
            explicit.add(name)
            if kwargs.get(name) is None:
                kwargs[name] = value
    job_dir = None if job_dir_is_data else global_job or kwargs.get("job_dir")
    node_id = global_node or kwargs.get("node_id")
    if job_dir and "job_dir" in spec_by_name:
        kwargs["job_dir"] = job_dir
    if node_id and "node_id" in spec_by_name:
        kwargs["node_id"] = node_id
    missing = [spec.cli_flag for spec in specs
               if kwargs.get(spec.name) is None and spec.default is inspect.Parameter.empty
               and not spec.optional]
    return _DecodedArguments(kwargs, explicit, missing, job_dir, node_id, payload)


# ---------------------------------------------------------------------------
# --list output
# ---------------------------------------------------------------------------

def _type_label(hint) -> str:
    """Return a compact, stable label for a CLI parameter type."""
    inner, is_optional = _unwrap_optional(hint)
    if inner is inspect.Parameter.empty:
        label = "str"
    elif inner in (bool, int, float, str):
        label = inner.__name__
    elif _is_path_type(inner):
        label = "Path"
    elif _is_list_of_str(inner):
        label = "list[str]"
    elif _is_dict_type(inner):
        label = "dict"
    elif _is_list_of(inner, dict):
        label = "list[dict]"
    elif _is_list_of(inner, list):
        label = "list[list]"
    else:
        label = getattr(inner, "__name__", str(inner))
    return f"Optional[{label}]" if is_optional else label


def _jsonable_default(value):
    """Normalize inspect defaults for JSON schema output."""
    if value is inspect.Parameter.empty:
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, dict)):
        return value
    return str(value)


def _docstring_parameter_descriptions(fn) -> dict[str, str]:
    """``{parameter: description}`` from a Google-style ``Args:`` block.

    An agent that introspects a tool with ``--list-json`` before calling it
    saw the parameter names and defaults but none of the meaning the docstring
    already carries; in the 2026-09 campaigns four attempts translated a
    request for standard ionisation states into ``--ph 7.0`` because nothing
    in the listing said what ``protonation_method`` chooses between. Each
    entry starts at a line ``name: text`` indented under ``Args:`` and runs
    through the more-indented continuation lines; blank lines end it.
    """
    doc = inspect.getdoc(fn) or ""
    lines = doc.split("\n")
    descriptions: dict[str, str] = {}
    in_args = False
    name = None
    indent = None
    for line in lines:
        stripped = line.strip()
        if not in_args:
            if stripped in ("Args:", "Arguments:", "Parameters:"):
                in_args = True
            continue
        if not stripped:
            name = None
            continue
        current_indent = len(line) - len(line.lstrip())
        if stripped.endswith(":") and " " not in stripped and current_indent <= (indent or 0):
            break  # the next section (Returns:, Raises:, ...)
        head, sep, rest = stripped.partition(":")
        is_new = (sep and head.replace("_", "").isalnum() and not head[0].isdigit()
                  and (indent is None or current_indent <= indent))
        if is_new:
            name = head.strip()
            indent = current_indent if indent is None else min(indent, current_indent)
            descriptions[name] = rest.strip()
        elif name is not None:
            descriptions[name] = (descriptions[name] + " " + stripped).strip()
    return {k: " ".join(v.split()) for k, v in descriptions.items() if v}


def _tool_parameter_schemas(tool_name: str, fn) -> list[dict]:
    parameter_examples = tool_parameter_example_map(fn)
    job_dir_is_data = tool_job_dir_is_data(fn)
    descriptions = _docstring_parameter_descriptions(fn)
    params = []
    for spec in _tool_param_specs(fn, requires_node=tool_requires_node(fn)):
        entry = {
            "name": spec.name,
            "cli_flag": spec.cli_flag,
            "type": _type_label(spec.hint),
            "required": spec.required,
            "has_default": (
                not spec.required and spec.default is not inspect.Parameter.empty
            ),
            "default": None if spec.required else _jsonable_default(spec.default),
        }
        if descriptions.get(spec.name):
            entry["description"] = descriptions[spec.name]
        if spec.inner is bool:
            entry["cli_action"] = "boolean_optional"
            entry["accepted_cli_forms"] = [
                spec.cli_flag,
                f"--no-{spec.name.replace('_', '-')}",
                f"{spec.cli_flag} true",
                f"{spec.cli_flag} false",
            ]
        elif _is_list_of_str(spec.inner):
            entry["nargs"] = "+"
        elif _takes_json(spec.inner):
            entry["expects_json"] = True
            if spec.name in parameter_examples:
                entry["json_examples"] = parameter_examples[spec.name]
        if job_dir_is_data and spec.name == "job_dir":
            entry["job_dir_role"] = "data"
        params.append(entry)
    return params


def _missing_tool_error(tool_name: str, tools: dict[str, dict], *,
                        argv: list[str] | None = None, sub: int | None = None) -> dict:
    """Explain a name the CLI cannot run, however the agent asked for it.

    A consolidated name yields the replacement command; anything else yields
    the generic 'no such tool' reply. Running the name and introspecting it
    with ``--list-json`` therefore give the same answer — an agent that checks
    before calling must not be told less than one that just calls.
    """
    replacement = _RENAMED_TOOLS.get(tool_name)
    if replacement is None:
        return _unknown_tool_error(tool_name, tools, argv=argv, sub=sub)
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "tool_renamed",
        "message": f"Tool '{tool_name}' was consolidated. Use: {replacement}.",
        "errors": [f"{tool_name} was renamed/merged into {replacement}"],
        "warnings": [],
        "hints": [
            f"Run 'mdclaw {replacement.split()[0]} --help' for the new interface.",
            "See `mdclaw --list-json` for the current tool surface.",
        ],
        "context": {
            "tool": tool_name,
            "replacement": replacement,
            "code": "tool_renamed",
        },
        "recoverable": True,
    }


def _unknown_tool_error(tool_name: str, tools: dict[str, dict], *,
                        argv: list[str] | None = None, sub: int | None = None) -> dict:
    """Structured 'no such tool' reply for any name the CLI does not have.

    Typos, invented names, and tools dropped in an earlier release all land
    here. The CLI must never answer an unknown name with an argparse dump on
    stderr: agents recover from a stable ``code`` on stdout, so a name they
    guessed wrong has to come back as JSON like every other failure. The reply
    always names the nearest tools, and the corrected command when the slip
    is recognisable (``_cli_names``).
    """
    from mdclaw._cli_names import first_tool_option

    argv = list(argv or [])
    key = tool_name.strip().lower().replace("-", "_")
    suggestions = nearest_tools(tool_name, tools)
    message = f"Unknown MDClaw tool '{tool_name}'"
    hints: list[str] = []
    next_action = None
    in_argv = bool(argv) and sub is not None and 0 <= sub < len(argv) and argv[sub] == tool_name
    if key in LIST_REQUESTS:
        message += "; the tool index is mdclaw --list"
        next_action = "mdclaw --list"
        hints.append("Stages and their tools: mdclaw --workflow; one tool: mdclaw --list-json <tool>")
    elif key in TOOL_ALIASES:
        target, extra, note = TOOL_ALIASES[key]
        message += f"; use {target}: {note}"
        if in_argv:
            next_action = command_text(argv[:sub] + [target] + argv[sub + 1:]
                                       + [arg for arg in extra if arg not in argv])
        else:
            next_action = f"mdclaw {target} --help"
    elif NODE_ID_SHAPE.match(tool_name) and in_argv:
        given = option_value(argv, "--node-id")
        later = next((j for j in range(sub + 1, len(argv)) if argv[j] in tools), None)
        message += f": '{tool_name}' is a node id, not a tool"
        fixed = None
        if given == tool_name:
            message += " (and --node-id already names it)"
            fixed = argv[:sub] + argv[sub + 1:]
        elif given:
            message += f" (and --node-id {given} is given as well)"
        else:
            message += "; a node id follows --node-id"
            fixed = argv[:sub] + ["--node-id", tool_name] + argv[sub + 1:]
        if fixed and later is not None:
            next_action = command_text(fixed)
        hints.append("Form: mdclaw --job-dir <job_dir> --node-id <node_id> <tool> [tool options]")
    elif in_argv and first_tool_option(argv, sub) is not None:
        flag = argv[sub - 1]
        message += (f": '{tool_name}' is the value of {flag}, and no tool name is given "
                    "(tool options go after the tool name)")
        takers = tools_taking({flag}, tools, _tool_flags)
        if len(takers) == 1:
            start = first_tool_option(argv, sub)
            next_action = command_text(argv[:start] + [takers[0]] + argv[start:])
        if takers:
            suggestions = takers[:5]
    elif in_argv and sub > 0 and argv[sub - 1].startswith("--") and "=" not in argv[sub - 1]:
        message += (f": '{tool_name}' follows {argv[sub - 1]}; put mdclaw's own options (--job-dir, "
                    "--node-id, --output) before the tool name and the tool's options after it")
    if suggestions:
        hints.insert(0, f"Did you mean: {', '.join(suggestions)}?")
    hints.append("Run 'mdclaw --list' (index) or 'mdclaw --list-json <tool>' (one tool's parameters).")
    error = {
        "success": False,
        "error_type": "ValidationError",
        "code": "tool_not_available",
        "message": message,
        "errors": [f"Tool '{tool_name}' is not present in CLI discovery"],
        "warnings": [],
        "hints": hints,
        "context": {
            "tool": tool_name,
            "code": "tool_not_available",
            "suggestions": suggestions,
        },
        "suggestions": suggestions,
        "recoverable": True,
    }
    if next_action:
        error["next_action"] = next_action
    return error


_TOOL_FLAG_CACHE: dict[str, frozenset] = {}


def _tool_flags(tool_name: str) -> frozenset:
    """Every flag a tool's parser accepts."""
    if tool_name in _TOOL_FLAG_CACHE:
        return _TOOL_FLAG_CACHE[tool_name]
    info = _TOOLS.get(tool_name) or {}
    flags = {"--json-input", "--help", "-h"}
    if info.get("fn") is not None and not info.get("contract_error"):
        for spec in _tool_param_specs(info["fn"], requires_node=bool(info.get("requires_node"))):
            flags.add(spec.cli_flag)
            if spec.inner is bool:
                flags.add(f"--no-{spec.name.replace('_', '-')}")
    _TOOL_FLAG_CACHE[tool_name] = frozenset(flags)
    return _TOOL_FLAG_CACHE[tool_name]


def _resolve_tool_token(argv: list[str], sub: int, tools: dict[str, dict]) -> list[str] | None:
    """The command line with an unambiguous tool-name slip corrected, or None.

    Spelling variants (``Build_Amber-System``, ``slurm_submit_job``), a
    server or stage word before the tool (``mdclaw slurm submit_job``) and
    tool options written before the tool name (``--node-type solv
    create_node``) are read as the tool; each reading is noted in the
    result's warnings.
    """
    token = argv[sub]
    if token in _RENAMED_TOOLS:
        return None
    # The value of a tool option written before the tool (``--node-type
    # source create_node``) is not a tool name, even when it is a stage word.
    moved = tool_option_rewrite(argv, sub, tools, _tool_flags)
    if moved:
        rewritten, tool = moved
        _ARGV_NOTES.append(f"options written before the tool name were moved after '{tool}'")
        return rewritten
    canonical = canonical_tool_name(token, tools)
    if canonical:
        _ARGV_NOTES.append(f"tool name '{token}' read as '{canonical}'")
        return argv[:sub] + [canonical] + argv[sub + 1:]
    if token.lower() in PREFIX_WORDS and sub + 1 < len(argv):
        following = canonical_tool_name(argv[sub + 1], tools)
        if following:
            _ARGV_NOTES.append(f"'{token} {argv[sub + 1]}' read as '{following}' "
                               "(tool names take no server or stage prefix)")
            return argv[:sub] + [following] + argv[sub + 2:]
    return None


_NODE_ID_PLACEHOLDER = "__MDCLAW_NODE_ID__"


def _node_id_value_error(problem: dict, argv: list[str], tools: dict[str, dict]) -> dict:
    """``--node-id`` with no usable value, usually an empty shell variable.

    Without this the tool name became the node id and the next value the
    "tool" (``tool_not_available`` for 'DPPC', 'A', 'tip3p' in MDDataBench v5),
    or the CLI printed its help and exited 0.
    """
    index, value = problem["index"], problem["value"]
    drop = 1 if problem["joined"] or value is None or value.startswith("-") or value in tools else 2
    rest = argv[:index] + argv[index + drop:]
    sub = subcommand_index(rest, GLOBAL_VALUE_OPTIONS)
    tool = rest[sub] if sub is not None and rest[sub] in tools else None
    job_dir = option_value(argv, "--job-dir")
    node_type = (tools.get(tool) or {}).get("node_type") if tool else None
    message = (f"--node-id has no value: {problem['reason']}. An empty or unset shell variable "
               "(--node-id $NODE_ID) does this; nothing was run.")
    hints = ["Capture the id first and check it: NODE_ID=$(mdclaw --output id create_node ...); "
             "an empty capture means create_node failed (its reason is on stderr)."]
    fixed = rest[:index] + ["--node-id", _NODE_ID_PLACEHOLDER] + rest[index:]
    next_action = None
    if job_dir and node_type:
        nodes, _params = _load_nodes(str(Path(job_dir).resolve()))
        open_ids = nodes_of_type(nodes, node_type, {"pending"})
        hints.append(f"pending {node_type} nodes in {job_dir}: "
                     + (describe_nodes(nodes, open_ids) if open_ids else "none"))
        if len(open_ids) == 1:
            next_action = command_text(fixed).replace(_NODE_ID_PLACEHOLDER, open_ids[0])
        elif not open_ids:
            create = (f"mdclaw --output id create_node --job-dir {shlex.quote(job_dir)} "
                      f"--node-type {node_type}")
            next_action = (f'NODE_ID=$({create}) && test -n "$NODE_ID" && '
                           + command_text(fixed).replace(_NODE_ID_PLACEHOLDER, '"$NODE_ID"'))
    if next_action is None:
        next_action = (command_text(fixed).replace(_NODE_ID_PLACEHOLDER, "<node_id>")
                       + "  (with the node id from create_node or inspect_job)")
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "node_id_value_missing",
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "next_action": next_action,
        "context": {"code": "node_id_value_missing", "tool": tool, "job_dir": job_dir,
                    "token_after_node_id": value},
        "recoverable": True,
    }


_PLACEHOLDER_VALUE = re.compile(r"^(\.\.\.|…|<[^>]*>|\[[^\]]*\])$")


def _unrecognized_error(extras: list[str], argv: list[str], tools: dict[str, dict]) -> dict:
    """``unknown_parameter`` for tokens the tool's parser did not take."""
    sub = subcommand_index(argv, GLOBAL_VALUE_OPTIONS)
    tool = argv[sub] if sub is not None and argv[sub] in tools else None
    flags = sorted(_tool_flags(tool)) if tool else sorted(GLOBAL_VALUE_OPTIONS | GLOBAL_FLAG_OPTIONS)
    unknown_flags = [tok.split("=", 1)[0] for tok in extras if tok.startswith("-")]
    values = [tok for tok in extras if not tok.startswith("-")]
    hints: list[str] = []
    # A near flag is named, never substituted: the closest spelling can mean
    # the opposite (--exclude-ligand-resnames is one letter group away from
    # --include-ligand-resnames) or something else (--output vs --output-dir).
    for flag in unknown_flags:
        prefixed = [f for f in flags if f.startswith(flag)]
        close = difflib.get_close_matches(flag, flags, n=3, cutoff=0.6)
        if prefixed:
            hints.append(f"{flag}: abbreviated flags are not accepted (only a missing unit or plural "
                         f"ending is completed); the flags starting so are {' or '.join(prefixed[:3])}")
        elif close:
            hints.append(f"{flag}: no such option; near: {' or '.join(close)} (check the meaning "
                         f"with mdclaw --list-json {tool})" if tool else f"{flag}: did you mean {' or '.join(close)}?")
        else:
            hints.append(f"{flag}: {tool or 'mdclaw'} has no such option")
    info = tools.get(tool) or {}
    if tool and {"--job-dir", "--node-id"} & set(unknown_flags) and not info.get("requires_node"):
        hints.append(helper_stage_hint(tool, option_value(argv, "--job-dir"), option_value(argv, "--node-id"))
                     or f"{tool} takes no --job-dir/--node-id; it reads and writes no node state.")
    placeholders = [v for v in values if _PLACEHOLDER_VALUE.match(v)]
    if values:
        hints.append(f"{', '.join(repr(v) for v in values)}: a value without a flag"
                     + (" (a placeholder from an example; remove it)" if placeholders else ""))
    if tool:
        hints.append(f"Accepted parameters: mdclaw --list-json {tool}")
    if not unknown_flags and placeholders and len(placeholders) == len(values):
        dropped = list(placeholders)
        fixed = []
        for tok in argv:
            if tok in dropped:
                dropped.remove(tok)
                continue
            fixed.append(tok)
        next_action = command_text(fixed)
    else:
        next_action = f"mdclaw --list-json {tool}" if tool else "mdclaw --help"
    message = f"{tool or 'mdclaw'} does not accept: {' '.join(extras)}"
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": "unknown_parameter",
        "message": message,
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "next_action": next_action,
        "context": {"tool": tool, "unknown_parameters": unknown_flags, "unexpected_values": values,
                    "code": "unknown_parameter"},
        "recoverable": True,
    }


def _usage_error(message: str, argv: list[str], tools: dict[str, dict]) -> dict:
    """Any other argparse refusal (a flag without its value, a bad value)."""
    sub = subcommand_index(argv, GLOBAL_VALUE_OPTIONS)
    tool = argv[sub] if sub is not None and argv[sub] in tools else None
    match = re.match(r"argument ([^\s:]+)(?:/[^\s:]+)?: (.*)", message)
    flag = match.group(1) if match else None
    detail = match.group(2) if match else message
    hints = []
    code = "invalid_parameter_value"
    if "expected one argument" in detail or "expected at least one argument" in detail:
        text = f"{flag} needs a value"
        hints.append("An empty or unset shell variable leaves a flag without its value "
                     "(--flag $VAR with VAR empty); a value starting with '-' needs --flag=VALUE.")
    elif message.startswith("ambiguous option"):
        code = "unknown_parameter"
        text = message
    else:
        text = f"{flag}: {detail}" if flag else detail
    if tool:
        hints.append(f"Parameters and types: mdclaw --list-json {tool}")
    return {
        "success": False,
        "error_type": "ValidationError",
        "code": code,
        "message": f"{tool or 'mdclaw'}: {text}",
        "errors": [message],
        "warnings": [],
        "hints": hints,
        "next_action": f"mdclaw --list-json {tool}" if tool else "mdclaw --help",
        "context": {"tool": tool, "parameter": flag, "argparse_message": message, "code": code},
        "recoverable": True,
    }


def _tool_list_json(
    tools: dict[str, dict],
    requested_tool: str | None = None,
) -> dict:
    """Build a machine-readable projection of all tools or one exact tool."""
    read_as = None
    if requested_tool is not None and requested_tool not in tools:
        canonical = None if requested_tool in _RENAMED_TOOLS else canonical_tool_name(requested_tool, tools)
        if canonical is None:
            return _missing_tool_error(requested_tool, tools)
        read_as, requested_tool = requested_tool, canonical

    selected_tools = (
        {requested_tool: tools[requested_tool]}
        if requested_tool is not None
        else tools
    )
    payload = {
        "success": True,
        "version": __version__,
        "total": len(selected_tools),
        "tools": [],
    }
    if read_as is not None:
        payload["warnings"] = [f"tool name '{read_as}' read as '{requested_tool}'"]
    if requested_tool is not None and tools[requested_tool].get("contract_error"):
        return _tool_contract_error(requested_tool, tools[requested_tool])
    for tool_name, info in sorted(selected_tools.items()):
        description = info["description"]
        summary = description.split("\n")[0].strip() if description else ""
        requires_node = info.get("requires_node", tool_requires_node(info["fn"]))
        node_type = info.get("node_type", tool_node_type(info["fn"]))
        tool_payload = {
            "name": tool_name,
            "server": info["server"],
            "summary": summary,
            "is_async": info["is_async"],
            "requires_node": requires_node,
            "node_type": node_type,
            "job_dir_is_data": info.get("job_dir_is_data", tool_job_dir_is_data(info["fn"])),
            "parameters": ([] if info.get("contract_error")
                           else _tool_parameter_schemas(tool_name, info["fn"])),
        }
        if info.get("contract_error"):
            tool_payload["contract_error"] = info["contract_error"]
            tool_payload["callable"] = False
        if requires_node:
            # Saying "job_dir and node_id are required" without saying where
            # they come from leaves an agent that introspects before calling —
            # which is what the skill tells it to do — holding a parameter list
            # and no route into the workflow. Name the route here.
            tool_payload["workflow_entry"] = [
                "mdclaw bootstrap_md_workflow --study-dir <study_dir> "
                "--question <question> --md-goal <goal>",
                f"mdclaw create_node --job-dir <job_dir> --node-type {node_type}",
                "mdclaw explain_node --job-dir <job_dir> --node-id <node_id>",
                f"mdclaw --job-dir <job_dir> --node-id <node_id> {tool_name} ...",
            ]
        if requested_tool is None:
            tool_payload["description"] = description
        payload["tools"].append(tool_payload)
    return payload


_STAGE_TOOL_NOTES = {
    "solvate_structure": "explicit water",
    "embed_in_membrane": "membrane regime",
    "build_amber_system": "Amber force fields; the default topology builder",
    "build_openmm_system": "OpenMM force fields",
    "prepare_complex": "the prep stage tool: split, clean, merge, ligands",
    "fetch_structure": "PDB / AlphaFold / local file into the source node",
    "register_local_structure": "an already-prepared local structure",
}
_STAGE_TOOL_PREFERENCE = ("prepare_complex", "solvate_structure", "build_amber_system",
                          "fetch_structure")


def _stage_tools_by_type(tools: dict[str, dict]) -> dict[str, list[str]]:
    """Stage tools grouped by node type, in workflow order, preferred tool first."""
    grouped: dict[str, list[str]] = {}
    for tool_name, info in tools.items():
        node_type = info.get("node_type")
        if node_type and not info.get("contract_error"):
            grouped.setdefault(node_type, []).append(tool_name)
    ordered: dict[str, list[str]] = {}
    for node_type in NODE_TYPE_ORDER:
        names = sorted(grouped.get(node_type, []))
        names.sort(key=lambda n: (n not in _STAGE_TOOL_PREFERENCE, n))
        ordered[node_type] = names
    for node_type in sorted(set(grouped) - set(NODE_TYPE_ORDER)):
        ordered[node_type] = sorted(grouped[node_type])
    return ordered


def _print_tool_list(tools: dict[str, dict]) -> None:
    """Print a compact tool-name index: stage tools by stage, the rest by server."""
    print("MDClaw tools. Stage tools run with --job-dir/--node-id and record node state;")
    print("everything else is a standalone helper or a DAG/cluster utility.")
    print("Workflow: mdclaw --workflow. One tool's parameters: mdclaw --list-json <tool>.")
    print("\nStage tools by DAG stage (" + STAGE_CHAIN_TEXT + "):")
    stage_names: set[str] = set()
    for node_type, names in _stage_tools_by_type(tools).items():
        if names:
            print(f"  {node_type:<8} " + "  ".join(names))
            stage_names.update(names)
    by_server: dict[str, list[str]] = {}
    invalid: dict[str, str] = {}
    for tool_name, info in tools.items():
        if info.get("contract_error"):
            invalid[tool_name] = info["contract_error"]
        elif tool_name not in stage_names:
            by_server.setdefault(info["server"], []).append(tool_name)
    print("\nOther tools by server (no node state unless the tool says otherwise):")
    for server_name in sorted(by_server):
        print(f"\n[{server_name}]")
        print("  " + "  ".join(sorted(by_server[server_name])))
    if invalid:
        print("\nNot callable (invalid CLI contract; a defect in the tool's signature):")
        for tool_name in sorted(invalid):
            print(f"  {tool_name}: {invalid[tool_name]}")
    print(f"\nTotal: {len(tools)} tools")


def _workflow_text(tools: dict[str, dict]) -> str:
    """The DAG contract in one screen: what ``--help`` cannot say per tool.

    Skill-less agents rebuilt this model from tool help, package source and
    trial and error (11 help reads and a source grep per attempt on
    2026-09-10). Everything here is structural; scientific choices stay with
    the skills.
    """
    lines = [
        "MDClaw job DAG (schema v3)",
        "",
        "Stages, in order:  " + STAGE_CHAIN_TEXT,
        "Stage tools (run with --job-dir/--node-id; inputs resolve from the parent node):",
    ]
    for node_type, names in _stage_tools_by_type(tools).items():
        if not names:
            continue
        described = []
        for name in names:
            note = _STAGE_TOOL_NOTES.get(name)
            described.append(f"{name} ({note})" if note else name)
        lines.append(f"  {node_type:<8} " + ", ".join(described))
    lines += [
        "",
        "Start a job (creates study/jobs/main and its source node):",
        "  mdclaw bootstrap_md_workflow --study-dir <dir> --question \"<request>\" "
        "[--pdb-id 1ABC]",
        "",
        "Every stage, in this order:",
        "  1. mdclaw create_node --job-dir <job_dir> --node-type <stage>"
        "        # parent auto-resolved; returns node_id (or use --output id)",
        "  2. mdclaw explain_node --job-dir <job_dir> --node-id <node_id>"
        "        # optional: ready_to_run, resolved inputs, blocking codes",
        "  3. mdclaw --job-dir <job_dir> --node-id <node_id> <stage tool> [options]"
        "  # runs the stage and records the node",
        "  Each result carries 'dag' (frontier and statuses) and 'next' "
        "(the next command); 'inspect_job --job-dir <job_dir>' shows the whole DAG.",
        "",
        "Rules the CLI enforces:",
        "  - Nodes run once. completed/failed nodes are sealed; to redo a stage, "
        "create a new node with the same parents (--parent-node-ids) and run it there.",
        "  - A parent must be completed before its child runs (pending chains may be "
        "created ahead and submitted with Slurm dependencies).",
        "  - Never pass artifact paths between nodes; stage tools resolve them.",
        "  - Standalone helpers (clean_protein, split_molecules, merge_structures, ...) "
        "read and write no node state; inside a job use the stage tool.",
        "  - Node status becomes completed only through the stage tool, never via "
        "update_workflow_state.",
        "",
        "Batch execution (min/eq/prod on a cluster): each result's next block has the filled-in",
        "  batch_command, and chain_command submits the next stage behind a queued parent:",
        "  mdclaw submit_job --job-dir <job_dir> --node-id <node_id> "
        "--script 'mdclaw --job-dir <job_dir> --node-id <node_id> run_minimization' "
        "--gpus 1 --dependency afterok:<parent slurm_job_id>  (omit --dependency when the parent is completed)",
        "  Replicates of small systems (<~100k atoms) share one GPU under NVIDIA MPS: "
        "mdclaw submit_mps_job --tasks '[{\"job_dir\":..,\"node_id\":..,"
        "\"command\":\"mdclaw ... --platform CUDA\"}, ...]' (one call per stage; "
        "every packed node gets the same slurm_job_id).",
        "",
        "Output: JSON on stdout; stderr carries warnings and a heartbeat only "
        "(--log-file <path> for INFO logs).",
        "  --output brief (default): envelope first, large values stubbed, full result "
        "in <job_dir>/nodes/<node_id>/result.json; --output full; --output id (create_node).",
        "  On failure: code, message, hints, next_action; "
        "mdclaw trace_failure --job-dir <job_dir> --node-id <node_id> for a sealed node.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------



@track_node_seals()
def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # A persistent protocol transport, not a scientific tool invocation.
    # Bypass discovery, JSON result envelopes and stdout capture entirely.
    if raw_argv[:1] == ["molstar-mcp"]:
        from mdclaw.visualization.molstar_mcp_prototype import main as mcp_main
        mcp_main(raw_argv[1:])
        return
    _configure_logging()

    global _OUTPUT_MODE, _TOOLS
    tools = _discover_tools()
    _TOOLS = tools
    _TOOL_FLAG_CACHE.clear()
    _ARGV_NOTES.clear()
    _ARGV[:] = raw_argv
    # Errors before the output mode is parsed still honour --output id.
    _OUTPUT_MODE = option_value(raw_argv, "--output") if option_value(raw_argv, "--output") in OUTPUT_MODES \
        else os.getenv("MDCLAW_OUTPUT", "brief")

    # ``--node-id`` that lost its value to an empty shell variable swallows
    # the tool name; say so before the next token is taken for the tool.
    problem = node_id_value_problem(raw_argv, tools)
    if problem:
        _json_error_and_exit(_node_id_value_error(problem, raw_argv, tools), exit_code=2)

    # Catch any name the CLI does not have before argparse sees it, so the
    # agent gets a structured code on stdout instead of an "invalid choice"
    # dump on stderr; read unambiguous slips as the tool they name.
    sub = subcommand_index(raw_argv, GLOBAL_VALUE_OPTIONS)
    if sub is not None and raw_argv[sub] not in tools:
        resolved = _resolve_tool_token(raw_argv, sub, tools)
        if resolved is None:
            _json_error_and_exit(_missing_tool_error(raw_argv[sub], tools, argv=raw_argv, sub=sub))
        raw_argv = resolved
    subcommand = _detect_subcommand(raw_argv)
    if subcommand is not None and tools[subcommand].get("contract_error"):
        _json_error_and_exit(_tool_contract_error(subcommand, tools[subcommand]))
    if subcommand is not None:
        hoisted = _hoist_global_options(raw_argv, set(_tool_flags(subcommand)))
        if hoisted is not raw_argv:
            raw_argv = hoisted
    _ARGV[:] = raw_argv

    parser = _build_parser(tools)
    try:
        args, extras = parser.parse_known_args(raw_argv)
    except _CliUsageError as exc:
        _json_error_and_exit(_usage_error(exc.message, raw_argv, tools), exit_code=2)
    if extras:
        _json_error_and_exit(_unrecognized_error(extras, raw_argv, tools), exit_code=2)
    _OUTPUT_MODE = args._output_mode
    if args._log_file:
        _configure_logging(args._log_file)
    heartbeat_seconds = (
        args._heartbeat_seconds if args._heartbeat_seconds is not None
        else float(os.getenv("MDCLAW_HEARTBEAT_SECONDS", _HEARTBEAT_DEFAULT_SECONDS))
    )

    # --list
    if args.list_tools:
        _print_tool_list(tools)
        sys.exit(0)

    # --workflow
    if args.show_workflow:
        print(_workflow_text(tools))
        sys.exit(0)

    # --list-json
    if args.list_tools_json is not None:
        requested_tool = args.list_tools_json or None
        payload = _tool_list_json(tools, requested_tool)
        if requested_tool is None:
            json.dump(payload, sys.stdout, indent=2, default=str)
        else:
            if not payload.get("success"):
                payload = finalize_error(payload)
            json.dump(payload, sys.stdout, separators=(",", ":"), default=str)
        print()
        sys.exit(0 if payload.get("success") else 1)

    # No subcommand
    if not args.tool_name:
        parser.print_help()
        sys.exit(0)

    tool_name = args.tool_name
    info = tools[tool_name]
    fn = info["fn"]
    is_async = info["is_async"]
    requires_node = info.get("requires_node", tool_requires_node(fn))

    # Resolve node-mode flags (global --job-dir/--node-id or per-tool kwargs)
    _global_job_dir = getattr(args, "_global_job_dir", None)
    _global_node_id = getattr(args, "_global_node_id", None)

    specs = _tool_param_specs(fn, requires_node=requires_node)
    spec_by_name = {spec.name: spec for spec in specs}
    try:
        decoded = _decode_tool_arguments(
            args, spec_by_name, requires_node=requires_node,
            job_dir_is_data=info.get("job_dir_is_data", tool_job_dir_is_data(fn)),
        )
    except _CliValueError as exc:
        _json_error_and_exit(exc.error)
    kwargs, missing = decoded.kwargs, decoded.missing
    explicit_kwargs = {name: kwargs.get(name) for name in decoded.explicit}
    effective_job_dir, effective_node_id = decoded.job_dir, decoded.node_id
    # Use one canonical path for preflight, failure recording, and execution.
    if effective_job_dir:
        effective_job_dir = str(Path(effective_job_dir).resolve())

    if (
        (_global_job_dir is not None or _global_node_id is not None)
        and not requires_node
        and "job_dir" not in spec_by_name
        and "node_id" not in spec_by_name
    ):
        _json_error_and_exit(_node_context_not_applicable_error(
            tool_name, job_dir=_global_job_dir, node_id=_global_node_id,
        ), job_dir=_global_job_dir, node_id=_global_node_id)

    expected_node_type = info.get("node_type", tool_node_type(fn))
    if expected_node_type and effective_job_dir and effective_node_id:
        preflight_error = _node_type_preflight_error(
            tool_name=tool_name,
            job_dir=effective_job_dir,
            node_id=effective_node_id,
            expected_node_type=expected_node_type,
        )
        if preflight_error:
            _json_error_and_exit(preflight_error, job_dir=effective_job_dir,
                                 node_id=effective_node_id, requires_node=True)

    if missing:
        error = {
            "success": False,
            "error_type": "ValidationError",
            "code": "missing_required_arguments",
            "message": (
                f"{tool_name} is missing required arguments: "
                f"{', '.join(missing)}"
            ),
            "errors": [f"missing required argument: {m}" for m in missing],
            "warnings": [],
            "hints": [
                f"Run 'mdclaw --list-json {tool_name}' to see the exact "
                "required parameters and defaults.",
                *([helper_hint] if (helper_hint := helper_stage_hint(
                    tool_name, effective_job_dir, effective_node_id)) else []),
            ],
            "context": {"tool": tool_name, "missing": missing,
                        "code": "missing_required_arguments"},
            "recoverable": True,
        }
        if requires_node:
            _record_cli_node_failure(
                job_dir=effective_job_dir,
                node_id=effective_node_id,
                tool_name=tool_name,
                result=error,
                exit_code=1,
                stdout_tail=_json_stdout_tail(error),
            )
        _json_error_and_exit(error, job_dir=effective_job_dir, node_id=effective_node_id,
                             requires_node=requires_node)

    if effective_node_id and not effective_job_dir:
        _json_error_and_exit({
            "success": False,
            "error_type": "ValidationError",
            "code": "node_id_requires_job_dir",
            "message": "--node-id requires --job-dir",
            "errors": ["--node-id was provided without --job-dir"],
            "warnings": [],
            "hints": ["Pass both --job-dir and --node-id together."],
            "context": {"tool": tool_name, "code": "node_id_requires_job_dir"},
            "recoverable": True,
        })
    if requires_node and effective_job_dir and not effective_node_id and expected_node_type:
        # ``--job-dir`` without ``--node-id`` on a stage tool: name the node.
        nodes, _params = _load_nodes(effective_job_dir)
        pending = nodes_of_type(nodes, expected_node_type, {"pending"})
        capture = (f"NODE_ID=$(mdclaw --output id create_node --job-dir {shlex.quote(effective_job_dir)} "
                   f"--node-type {expected_node_type}) && test -n \"$NODE_ID\" && ")
        with_id = command_text(["--node-id", _NODE_ID_PLACEHOLDER] + _ARGV) if _ARGV else None
        next_action = None
        if with_id and len(pending) == 1:
            next_action = with_id.replace(_NODE_ID_PLACEHOLDER, pending[0])
        elif with_id and not pending:
            next_action = capture + with_id.replace(_NODE_ID_PLACEHOLDER, '"$NODE_ID"')
        message = (f"{tool_name} requires --node-id: pending {expected_node_type} nodes in this job: "
                   + (describe_nodes(nodes, pending) if pending else "none"))
        _json_error_and_exit({
            "success": False, "error_type": "ValidationError", "code": "node_context_required",
            "message": message, "errors": [message], "warnings": [],
            "hints": ["A stage tool runs on one node: pass its id with --node-id (create_node returns it)."],
            **({"next_action": next_action} if next_action else {}),
            "candidate_node_ids": pending,
            "context": {"tool": tool_name, "job_dir": effective_job_dir, "node_id": None,
                        "code": "node_context_required"},
            "recoverable": True,
        }, job_dir=effective_job_dir)
    if requires_node and (not effective_job_dir or not effective_node_id):
        _json_error_and_exit({
            "success": False,
            "error_type": "ValidationError",
            "code": "node_context_required",
            "message": (
                f"{tool_name} requires both --job-dir and --node-id in "
                "schema v3 mode"
            ),
            "errors": [
                f"{tool_name} is a workflow tool and must run with node context"
            ],
            "warnings": [],
            "hints": [
                "Create the node first: mdclaw create_node --job-dir <job_dir> "
                "--node-type <type> [--parent-node-ids ...]",
                "Then run the tool: mdclaw --job-dir <job_dir> --node-id "
                f"<node_id> {tool_name} ...",
                "Use 'mdclaw inspect_job --job-dir <job_dir>' to inspect the "
                "DAG, then 'mdclaw explain_node --job-dir <job_dir> "
                "--node-id <node_id>' before running an existing node.",
            ],
            "context": {
                "tool": tool_name,
                "job_dir": effective_job_dir,
                "node_id": effective_node_id,
                "code": "node_context_required",
            },
            "recoverable": True,
        })

    # Pass the same canonical path used during node preflight.
    if effective_job_dir and "job_dir" in spec_by_name:
        kwargs["job_dir"] = effective_job_dir

    # Execute
    started_at = time.monotonic()
    tool_stdout_tail = ""
    tool_stderr_tail = ""
    raw_stderr_tail = ""
    try:
        stdout_capture = _TailCaptureStream(sys.stdout, tee=False)
        stderr_capture = _TailCaptureStream(sys.stderr)
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        logging_swaps: list[tuple[logging.StreamHandler, TextIO]] = []
        heartbeat = None
        try:
            sys.stdout = stdout_capture
            sys.stderr = stderr_capture
            logging_swaps = _swap_logging_stream(old_stderr, stderr_capture)
            _LOG_TAIL.reset()
            if heartbeat_seconds and heartbeat_seconds > 0:
                heartbeat = _Heartbeat(tool_name, stderr_capture, heartbeat_seconds).start()
            old_stdout.flush()
            import warnings

            digest = _WarningDigest()
            with _NativeStdoutToStderr(), warnings.catch_warnings():
                warnings.showwarning = digest.show
                try:
                    result = _run_tool(fn, is_async, kwargs)
                finally:
                    for line in digest.summary():
                        sys.stderr.write(line + "\n")
        finally:
            if heartbeat is not None:
                heartbeat.stop()
            tool_stdout_tail = stdout_capture.get_tail()
            # Raw stderr (tool prints, warnings) plus the INFO log trail that
            # no longer reaches stderr by default.
            raw_stderr_tail = stderr_capture.get_tail()
            log_tail = _LOG_TAIL.get_tail()
            tool_stderr_tail = (log_tail + raw_stderr_tail) if log_tail and log_tail not in raw_stderr_tail else raw_stderr_tail
            _restore_logging_stream(logging_swaps)
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        # Determine exit code
        exit_code = 0
        if isinstance(result, dict) and result.get("success") is False:
            exit_code = 1
            # Normalize every failure to the single error contract so weak
            # agents always see a stable code, a next_action, and a non-empty
            # hint list, regardless of which tool produced the failure.
            result = finalize_error(
                result,
                job_dir=effective_job_dir,
                node_id=effective_node_id,
            )
        # Failure counterpart: when a workflow tool is blocked by a non-completed
        # parent, tell the agent to create a new node of the blocking parent's
        # stage rather than re-running this same blocked node.
        if (
            isinstance(result, dict)
            and result.get("code") == "input_resolution_blocked"
            and effective_job_dir
            and effective_node_id
            and "recovery_hint" not in result
        ):
            recovery = _build_recovery_hint(effective_job_dir, effective_node_id)
            if recovery:
                result["recovery_hint"] = recovery
        if isinstance(result, dict) and exit_code and requires_node:
            _record_cli_node_failure(
                job_dir=effective_job_dir,
                node_id=effective_node_id,
                tool_name=tool_name,
                result=result,
                exit_code=exit_code,
                stdout_tail=(
                    f"{tool_stdout_tail}\n--- mdclaw final JSON ---\n"
                    f"{_json_stdout_tail(result)}"
                    if tool_stdout_tail
                    else _json_stdout_tail(result)
                ),
                stderr_tail=tool_stderr_tail or None,
            )
        if not exit_code and requires_node:
            result = _attach_dag_handoff(
                result,
                effective_job_dir,
                effective_node_id,
            )
            result = _attach_receipt(
                result, tool_name=tool_name, node_type=expected_node_type,
                explicit=explicit_kwargs,
                node_mode=bool(effective_job_dir and effective_node_id),
            )
        _write_benchmark_harness_record(
            tool_name=tool_name,
            exit_code=exit_code,
            started_at=started_at,
        )
        _report_confirmation_items_safely(result)
        _emit_result(
            result,
            exit_code=exit_code,
            job_dir=effective_job_dir or (result.get("job_dir") if isinstance(result, dict) else None),
            node_id=effective_node_id or (result.get("node_id") if isinstance(result, dict) else None),
            requires_node=requires_node,
            stderr_tail=raw_stderr_tail,
            stderr_stream=old_stderr,
        )
    except SystemExit:
        raise
    except Exception as e:
        _write_benchmark_harness_record(
            tool_name=tool_name,
            exit_code=1,
            started_at=started_at,
        )
        from mdclaw.node.lifecycle import NodeAlreadyRunningError, NodeSealedError

        if isinstance(e, NodeSealedError):
            # A competing worker can finish between preflight and begin_node.
            from mdclaw._envelope import _read_node

            current = (_read_node(effective_job_dir, effective_node_id)
                       if effective_job_dir and effective_node_id else None)
            error_payload = _terminal_node_sealed_response(
                effective_node_id, (current or {}).get("status"), node=current, job_dir=effective_job_dir)
            error_payload["error_type"] = type(e).__name__
        elif isinstance(e, NodeAlreadyRunningError):
            # Another live process owns the node (a duplicate Slurm job):
            # this run did nothing and must not fail the node under it.
            error_payload = {
                "message": f"{tool_name}: {e}",
                "error_type": type(e).__name__,
                "code": "node_already_running",
                "errors": [str(e)],
                "hints": [
                    "Wait for the run that owns the node; cancel a duplicate Slurm job of "
                    "this node instead of resubmitting it.",
                    "A dead owner's record goes stale within 5 minutes (at once when its "
                    "Slurm job has ended), after which the node can be run again.",
                ],
                "next_action": (
                    f"mdclaw wait_node --job-dir {effective_job_dir} --node-id {effective_node_id}"
                ),
            }
        else:
            error_payload = {
                "message": f"{tool_name} raised {type(e).__name__}: {e}",
                "error_type": type(e).__name__,
                "code": "unhandled_exception",
                "errors": [str(e)],
            }
        error_out = finalize_error(
            error_payload,
            job_dir=effective_job_dir,
            node_id=effective_node_id,
        )
        stdout_tail = (
            f"{tool_stdout_tail}\n--- mdclaw final JSON ---\n"
            f"{_json_stdout_tail(error_out)}"
            if tool_stdout_tail
            else _json_stdout_tail(error_out)
        )
        # Whatever the tool's node contract, a node this invocation began and
        # abandoned is failed before the process exits — unless another live
        # run owns it, in which case this invocation never began it.
        sealed_here = (
            False if isinstance(e, NodeAlreadyRunningError)
            else _fail_node_if_running(
                effective_job_dir, effective_node_id, error_out.get("errors") or [str(e)]
            )
        )
        if sealed_here:
            error_out.setdefault("context", {})["node_failed_by_cli"] = True
        # Recording a failure on a node another live run owns would seal it
        # under that run (the owner is still integrating); this run did nothing.
        if (requires_node or sealed_here) and not isinstance(e, NodeAlreadyRunningError):
            _record_cli_node_failure(
                job_dir=effective_job_dir,
                node_id=effective_node_id,
                tool_name=tool_name,
                result=error_out,
                exit_code=1,
                stdout_tail=stdout_tail,
                stderr_tail=tool_stderr_tail or None,
                traceback_text=traceback.format_exc(),
            )
        _emit_result(
            error_out,
            exit_code=1,
            job_dir=effective_job_dir,
            node_id=effective_node_id,
            requires_node=requires_node,
            stderr_tail=tool_stderr_tail,
        )


if __name__ == "__main__":
    main()
