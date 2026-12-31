"""Shared utilities for tool modules.

Provides: logging, directory management, external tool wrappers, error helpers.
"""

import contextlib
import hashlib
import locale
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional, Union

from mdclaw.guardrail_codes import guardrail_action

logger = logging.getLogger(__name__)

# Library etiquette, attached once: the package logger swallows records when the
# application configured no handlers, and never emits on its behalf. The CLI
# installs the real stderr handler on the root logger in _cli._configure_logging.
logging.getLogger("mdclaw").addHandler(logging.NullHandler())


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_noisy_loggers_quieted = False


def _quiet_noisy_loggers():
    """Suppress noisy third-party loggers."""
    global _noisy_loggers_quieted
    if _noisy_loggers_quieted:
        return
    _noisy_loggers_quieted = True

    for name in (
        "httpx", "httpcore", "urllib3", "asyncio", "openai", "anthropic",
    ):
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_logger(name: str, level: int | None = None) -> logging.Logger:
    """Setup logger with environment-based configuration."""
    _quiet_noisy_loggers()

    if level is None:
        env_level = os.getenv("MDCLAW_LOG_LEVEL", "").upper()
        if env_level:
            level = getattr(logging, env_level, logging.INFO)
        elif name.startswith((
            "mdclaw.", "__main__", "structure_server", "amber_server",
            "solvation_server", "genesis_server", "md_simulation_server",
        )):
            level = logging.INFO
        else:
            level = logging.WARNING

    log = logging.getLogger(name)
    log.setLevel(level)

    # Handlers are not attached here: records propagate to whatever the
    # application configured (see the package NullHandler above).
    return log


# ---------------------------------------------------------------------------
# File / directory utilities
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def preserve_locale():
    """Restore the process locale around code that lets a GPU driver load.

    Creating an OpenMM ``Context`` loads the platform's driver, and some of them
    reset the locale as part of their own initialisation — Apple's OpenCL sets
    ``LC_ALL=C``. That is process-global and permanent, so every later text read
    or write that does not name an encoding silently becomes ASCII: writing a
    report containing an em dash then raises UnicodeEncodeError somewhere far
    from the platform that caused it, and the same run reads its own UTF-8 files
    as ASCII. Restoring what we had keeps that blast radius at zero.
    """
    saved = locale.setlocale(locale.LC_ALL)
    try:
        yield
    finally:
        if locale.setlocale(locale.LC_ALL) != saved:
            try:
                locale.setlocale(locale.LC_ALL, saved)
            except locale.Error:
                logger.warning(
                    "A platform driver changed the locale to %s and %s could not "
                    "be restored; text without an explicit encoding may now be "
                    "read and written as ASCII.",
                    locale.setlocale(locale.LC_ALL),
                    saved,
                )


def new_simulation(*args, **kwargs):
    """Construct an ``openmm.app.Simulation`` without losing the locale.

    Every MDClaw code path that builds a Simulation goes through here; see
    ``preserve_locale`` for what the platform drivers do otherwise.
    """
    from openmm.app import Simulation

    with preserve_locale():
        return Simulation(*args, **kwargs)


def ensure_directory(path: Union[str, Path]) -> Path:
    """Ensure directory exists, create if not."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_text_group(items: list[tuple[Union[str, Path], str]]) -> None:
    """Write multiple text files, rolling back final paths on commit failure."""
    tmp_paths: list[Path] = []
    backups: list[tuple[Path, Path]] = []
    committed: set[Path] = set()
    token = f"{os.getpid()}.{uuid.uuid4().hex}"
    try:
        prepared: list[tuple[Path, Path]] = []
        for path_like, text in items:
            path = Path(path_like)
            tmp = path.with_name(f".{path.name}.tmp.{token}")
            tmp.write_text(text, encoding="utf-8")
            tmp_paths.append(tmp)
            prepared.append((tmp, path))
        for _tmp, path in prepared:
            if path.exists():
                backup = path.with_name(f".{path.name}.backup.{token}")
                os.replace(str(path), str(backup))
                backups.append((path, backup))
        for tmp, path in prepared:
            os.replace(str(tmp), str(path))
            committed.add(path)
    except Exception:
        for path in committed:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        # Restore each backup over its final path. A backup that cannot be
        # restored is deliberately left on disk as recovery material.
        for path, backup in reversed(backups):
            try:
                if backup.exists():
                    os.replace(str(backup), str(path))
            except OSError:
                pass
        for tmp in tmp_paths:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    else:
        for _path, backup in backups:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass


def create_unique_subdir(base_dir: Union[str, Path], name: str) -> Path:
    """Create a uniquely-named subdirectory (appends _2, _3, ... if exists)."""
    base_path = Path(base_dir).resolve()
    ensure_directory(base_path)

    target_dir = base_path / name
    if not target_dir.exists():
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir

    suffix = 2
    while suffix <= 1000:
        target_dir = base_path / f"{name}_{suffix}"
        if not target_dir.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            return target_dir
        suffix += 1

    fallback_name = f"{name}_{generate_job_id(4)}"
    target_dir = base_path / fallback_name
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir


def generate_job_id(length: int = 8, prefix: str = "") -> str:
    """Generate unique job identifier using UUID."""
    return f"{prefix}{uuid.uuid4().hex[:length]}"


def count_atoms_in_pdb(pdb_path: Union[str, Path]) -> int:
    """Count ATOM/HETATM lines in a PDB file."""
    count = 0
    with open(pdb_path) as f:
        for line in f:
            if line.startswith(("ATOM", "HETATM")):
                count += 1
    return count


def sha256_file(path: Union[str, Path], chunk_size: int = 1024 * 1024) -> str:
    """Return the SHA-256 digest for a file."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def installed_version(distribution: str) -> Optional[str]:
    """Version of an installed Python distribution, or None when it is not installed.

    Recorded on a node next to the name of the software a stage ran, so a report
    can cite it (``mdclaw/evidence/citations.py``)."""
    from importlib import metadata

    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


def guess_pdb_element(atom_name: str, element_field: str = "") -> str:
    """Best-effort element parsing for PDB/MOL2 round-trip checks."""
    element = (element_field or "").strip()
    if element:
        return element.upper()
    cleaned = re.sub(r"[^A-Za-z]", "", atom_name or "")
    if not cleaned:
        return ""
    two = cleaned[:2].upper()
    common_two = {"CL", "BR", "NA", "MG", "ZN", "FE", "MN", "CA", "CU", "CO", "NI"}
    return two if two in common_two else cleaned[0].upper()


# ---------------------------------------------------------------------------
# External tool execution
# ---------------------------------------------------------------------------


def check_external_tool(tool_name: str) -> bool:
    """Check if external tool is available in PATH."""
    try:
        result = subprocess.run(["which", tool_name], capture_output=True, text=True)
        return result.returncode == 0
    except Exception:
        return False


def get_module_loads() -> list[str]:
    """Get module names from MDCLAW_MODULE_LOADS environment variable."""
    s = os.getenv("MDCLAW_MODULE_LOADS", "").strip()
    return s.split() if s else []



def run_command(
    cmd: list[str],
    cwd: Optional[Union[str, Path]] = None,
    timeout: Optional[int] = None,
    capture_output: bool = True,
    env: Optional[dict] = None,
    use_modules: bool = False,
) -> subprocess.CompletedProcess:
    """Run external command with error handling.

    Args:
        cmd: Command and arguments.
        cwd: Working directory.
        timeout: Timeout in seconds.
        capture_output: Capture stdout/stderr.
        env: Extra environment variables merged into os.environ.
        use_modules: If True, prepend ``module load`` commands from
            MDCLAW_MODULE_LOADS before running *cmd* (requires shell=True).
    """
    run_env = None
    if env:
        run_env = {**os.environ, **env}

    if use_modules:
        modules = get_module_loads()
        if modules:
            module_init = os.getenv("MDCLAW_MODULE_INIT", "/etc/profile.d/modules.sh")
            load_cmds = " && ".join(f"module load {m}" for m in modules)
            shell_cmd = f"source {module_init} && {load_cmds} && {' '.join(cmd)}"
            logger.debug(f"Running with modules: {shell_cmd}")
            try:
                result = subprocess.run(
                    shell_cmd, shell=True, cwd=cwd,
                    capture_output=capture_output, text=True,
                    timeout=timeout, check=True,
                    env=run_env or None,
                )
                return result
            except subprocess.CalledProcessError as e:
                logger.error(f"Command failed: {e.stderr}")
                raise
            except subprocess.TimeoutExpired:
                logger.error(f"Command timed out after {timeout}s")
                raise

    logger.debug(f"Running command: {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=capture_output,
            text=True, timeout=timeout, check=True,
            env=run_env or None,
        )
        return result
    except subprocess.CalledProcessError as e:
        logger.error(f"Command failed: {e.stderr}")
        raise
    except subprocess.TimeoutExpired:
        logger.error(f"Command timed out after {timeout}s")
        raise


_MISSING_TOOLS_WARNED: set = set()


class BaseToolWrapper:
    """Wrapper for external CLI tools such as pdb4amber and cpptraj."""

    def __init__(
        self,
        tool_name: str,
        conda_env: Optional[str] = None,
        warn_missing: bool = True,
    ):
        self.tool_name = tool_name
        self.conda_env = conda_env
        self.executable = self._find_executable()
        # Several modules instantiate a wrapper for the same tool at import
        # time; the CLI imports them all, so on a host without AmberTools
        # (the login node running the Slurm tools) this said "cpptraj not
        # found" eight times and "pdb2pqr not found" thirteen. Once per tool.
        if warn_missing and not self.executable and tool_name not in _MISSING_TOOLS_WARNED:
            _MISSING_TOOLS_WARNED.add(tool_name)
            logger.warning(f"{tool_name} not found in PATH")

    def _find_executable(self) -> Optional[str]:
        if check_external_tool(self.tool_name):
            return self.tool_name
        if self.conda_env:
            try:
                result = subprocess.run(
                    ["conda", "run", "-n", self.conda_env, "which", self.tool_name],
                    capture_output=True, text=True, check=True,
                )
                exe_path = result.stdout.strip()
                if exe_path:
                    return exe_path
            except (subprocess.CalledProcessError, FileNotFoundError):
                pass
        return None

    def is_available(self) -> bool:
        return self.executable is not None

    def run(
        self, args: list[str],
        cwd: Optional[Union[str, Path]] = None,
        timeout: Optional[int] = None,
        env_vars: Optional[dict] = None,
    ) -> subprocess.CompletedProcess:
        if not self.is_available():
            raise RuntimeError(f"{self.tool_name} is not available")
        if self.conda_env:
            cmd = ["conda", "run", "-n", self.conda_env, self.executable] + args
        else:
            cmd = [self.executable] + args
        logger.debug(f"Running: {' '.join(cmd)}")
        return run_command(cmd, cwd=cwd, timeout=timeout, env=env_vars)


# ---------------------------------------------------------------------------
# Timeout configuration
# ---------------------------------------------------------------------------

_TIMEOUT_DEFAULTS = {
    "default": 300,
    "research": 300,
    "structure": 600,
    "genesis": 300,
    "solvation": 7200,
    "membrane": 7200,
    # ``amber`` is the wall-time budget for build_amber_system's
    # openmmforcefields build path. 3600 s (60 min) covers solvated
    # nanobody–scaffold fusions (megabody-style, ~450 residues /
    # 400k atoms) observed in the 2422-row SabDab batch where the
    # earlier 900 s default timed out on 48 entries. For even larger
    # systems, override via MDCLAW_AMBER_TIMEOUT=<seconds>.
    "amber": 3600,
    "md_simulation": 3600,
    # MM/PBSA is frame-count and method dependent. PB calculations can be
    # substantially slower than GB, so keep a generous local/HPC subprocess
    # budget while still allowing MDCLAW_MMPBSA_TIMEOUT to override it.
    "mmpbsa": 86400,
    "visualization": 300,
    "slurm": 120,
}


def get_timeout(timeout_type: str) -> int:
    """Get timeout value. Override via MDCLAW_<TYPE>_TIMEOUT env var."""
    env_key = f"MDCLAW_{timeout_type.upper()}_TIMEOUT"
    env_val = os.getenv(env_key)
    if env_val is not None:
        try:
            timeout = int(env_val)
            if timeout <= 0:
                raise ValueError("timeout must be positive")
            return timeout
        except (TypeError, ValueError):
            fallback = _TIMEOUT_DEFAULTS.get(timeout_type, _TIMEOUT_DEFAULTS["default"])
            logger.warning(
                "Ignoring invalid %s=%r; using default timeout %s seconds",
                env_key,
                env_val,
                fallback,
            )
            return fallback
    return _TIMEOUT_DEFAULTS.get(timeout_type, _TIMEOUT_DEFAULTS["default"])


# ---------------------------------------------------------------------------
# Guardrail helpers
# ---------------------------------------------------------------------------


def normalize_choice(value: Optional[str], aliases: dict[str, str]) -> Optional[str]:
    """Normalize a user-provided string through a case-insensitive alias map.

    Exact (case-folded) aliases win; otherwise hyphens, underscores and spaces
    are ignored on both sides, so ``ff99SB-ILDN`` finds ``ff99SBildn`` (the
    spelling the literature uses; 039_ligand_3ikd cli_sif r2 lost a topo node
    to it while the hint listed the unhyphenated key).
    """
    if value is None:
        return None
    key = str(value).strip().lower()
    if key in aliases:
        return aliases[key]
    loose = re.sub(r"[-_\s]", "", key)
    if not loose:
        return None
    for alias, canonical in aliases.items():
        if re.sub(r"[-_\s]", "", alias) == loose:
            return canonical
    return None


def create_guardrail_result(
    field: str,
    message: str,
    severity: str = "error",
    *,
    actual: Optional[str] = None,
    expected: Optional[str] = None,
    suggested_fix: Optional[str] = None,
    code: Optional[str] = None,
) -> dict[str, Any]:
    """Create a normalized rule-evaluation result for validation guardrails."""
    return {
        "field": field,
        "message": message,
        "severity": severity,
        "actual": actual,
        "expected": expected,
        "suggested_fix": suggested_fix,
        "code": code,
    }


def split_guardrail_results(results: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split guardrail results into blocking errors and non-blocking warnings."""
    blocking = [result for result in results if result.get("severity") == "error"]
    warnings = [result for result in results if result.get("severity") == "warning"]
    return blocking, warnings


def guardrail_messages(results: list[dict[str, Any]]) -> list[str]:
    """Extract human-readable messages from guardrail results."""
    return [result["message"] for result in results if result.get("message")]


def _dedupe_strings(items: list[str]) -> list[str]:
    seen = set()
    unique_items = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            unique_items.append(item)
    return unique_items


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------

# Context-window budget for failure envelopes. Long output belongs in on-disk
# failure artifacts, never in the JSON an agent reads on stdout.
ERROR_TAIL_CHARS = 1500
MAX_HINTS = 8
MAX_ERRORS = 5


def tail_for_agent(
    text: Any,
    *,
    limit: int = ERROR_TAIL_CHARS,
    log_path: Optional[str] = None,
) -> str:
    """Return the trailing ``limit`` characters of ``text`` for agent output.

    Keeps the end of the text (where actionable errors usually live) and, when
    truncated, prefixes a marker that points at the full on-disk log so the
    agent knows where to look without the bytes entering its context window.
    """
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    marker = "...[truncated"
    if log_path:
        marker += f", full log at {log_path}"
    marker += "]"
    return f"{marker}\n{text[-limit:]}"


def _node_status_on_disk(job_dir: str, node_id: str) -> Optional[str]:
    """``node.json`` status, or ``None`` when the node cannot be read."""
    import json

    try:
        data = json.loads((Path(job_dir) / "nodes" / node_id / "node.json").read_text())
    except (OSError, ValueError):
        return None
    return data.get("status") if isinstance(data, dict) else None


def finalize_error(
    result: Any,
    *,
    job_dir: Optional[str] = None,
    node_id: Optional[str] = None,
) -> dict:
    """Normalize any failure into the single MDClaw error contract.

    Idempotent and safe to call on already-structured envelopes. Guarantees a
    uniform, weak-LLM-friendly shape across every CLI tool:

    - ``success`` is ``False``
    - ``code`` is present (defaults to ``unhandled_error``)
    - ``message`` is a one-line human summary
    - ``hints`` is non-empty and its first entry is ``guardrail_action(code)``
    - ``next_action`` is one concrete command/step to try next
    - ``errors`` / ``warnings`` are bounded lists (tail-truncated)
    - ``recoverable`` is a bool

    ``job_dir`` / ``node_id`` (when known) drive a ``trace_failure`` next step.
    """
    if not isinstance(result, dict):
        text = str(result)
        result = {"message": text, "errors": [text]}

    result["success"] = False

    code = result.get("code") or "unhandled_error"
    result["code"] = code
    result.setdefault("error_type", "Error")

    action = guardrail_action(code)

    message = result.get("message")
    if not message:
        errors = result.get("errors") or []
        message = str(errors[0]) if errors else action
    result["message"] = message

    existing_hints = [h for h in (result.get("hints") or []) if h]
    hints = _dedupe_strings([action, *existing_hints])
    result["hints"] = hints[:MAX_HINTS]

    errors = [e for e in (result.get("errors") or []) if e]
    if not errors:
        errors = [message]
    result["errors"] = [tail_for_agent(str(e)) for e in errors[:MAX_ERRORS]]

    result.setdefault("warnings", [])
    result.setdefault("recoverable", True)

    if not result.get("next_action"):
        # trace_failure reads a failed node's evidence; a refusal that left the
        # node pending has none, so the guardrail's own fix is the next step.
        if job_dir and node_id and _node_status_on_disk(job_dir, node_id) in (None, "failed"):
            result["next_action"] = (
                f"Run: mdclaw trace_failure --job-dir {job_dir} "
                f"--node-id {node_id}"
            )
        else:
            result["next_action"] = action

    return result


def create_choice_error(
    field: str, value: Any, choices, *, hints: Optional[list[str]] = None,
) -> dict:
    """Validation error for a parameter whose value is not one of ``choices``.

    Tools used to ``raise ValueError`` for these, which the CLI could only
    report as ``unhandled_exception``; the agent then saw a traceback instead
    of the accepted values.
    """
    accepted = [str(c) for c in choices]
    return create_validation_error(
        field,
        f"unsupported value {value!r}; accepted: {', '.join(accepted)}",
        expected=f"one of: {', '.join(accepted)}",
        actual=repr(value),
        hints=hints,
        context_extra={"accepted_values": accepted},
        code="invalid_parameter_value",
    )


def create_validation_error(
    field: str, message: str,
    expected: Optional[str] = None, actual: Optional[str] = None,
    hints: Optional[list[str]] = None,
    context_extra: Optional[dict[str, Any]] = None,
    warnings: Optional[list[str]] = None,
    code: Optional[str] = None,
) -> dict:
    """Standardized validation error dict."""
    error_hints = [f"Check the '{field}' parameter"]
    if expected:
        error_hints.append(f"Expected: {expected}")
    if actual:
        error_hints.append(f"Received: {actual}")
    if hints:
        error_hints.extend(hints)
    context = {"field": field, "expected": expected, "actual": actual}
    if code:
        context["code"] = code
    if context_extra:
        context.update(context_extra)
    error = {
        "success": False, "error_type": "ValidationError",
        "message": f"Validation failed for '{field}': {message}",
        "hints": _dedupe_strings(error_hints),
        "context": context,
        "recoverable": True,
        "errors": [f"{field}: {message}"],
        "warnings": warnings or [],
    }
    if code:
        error["code"] = code
    return finalize_error(error)


def create_validation_error_from_guardrails(
    field: str,
    results: list[dict[str, Any]],
    *,
    summary: Optional[str] = None,
    expected: Optional[str] = None,
    actual: Optional[str] = None,
) -> dict:
    """Convert structured guardrail results into a standardized validation error."""
    blocking, warnings = split_guardrail_results(results)
    if not blocking:
        raise ValueError("create_validation_error_from_guardrails requires at least one blocking result")

    error_messages = guardrail_messages(blocking)
    hint_items = []
    for result in results:
        suggested_fix = result.get("suggested_fix")
        if suggested_fix:
            hint_items.append(suggested_fix)
        result_expected = result.get("expected")
        if result_expected:
            hint_items.append(f"Expected: {result_expected}")
        if result.get("severity") == "error" and result.get("actual"):
            hint_items.append(f"Received: {result['actual']}")

    return create_validation_error(
        field,
        summary or "; ".join(error_messages),
        expected=expected,
        actual=actual,
        hints=_dedupe_strings(hint_items),
        context_extra={"guardrail_results": results},
        warnings=guardrail_messages(warnings),
        code=blocking[0].get("code"),
    )


def create_file_not_found_error(file_path: str, file_type: str = "file") -> dict:
    """Standardized file-not-found error dict."""
    error_msg = f"{file_type} not found: {file_path}"
    return finalize_error({
        "success": False, "error_type": "FileNotFoundError",
        "code": "file_not_found",
        "message": error_msg,
        "hints": [f"Verify the {file_type} path is correct", "Check that the file exists"],
        "context": {
            "file_path": file_path,
            "file_type": file_type,
            "code": "file_not_found",
        },
        "recoverable": True, "errors": [error_msg], "warnings": [],
    })


def create_tool_not_available_error(
    tool_name: str, install_hint: Optional[str] = None,
) -> dict:
    """Standardized tool-not-available error dict."""
    hints = [f"Tool '{tool_name}' is not available in PATH"]
    hints.append(install_hint or "Ensure AmberTools is installed and conda environment is activated")
    return finalize_error({
        "success": False, "error_type": "ToolNotAvailableError",
        "code": "tool_not_available",
        "message": f"Required tool '{tool_name}' not found",
        "hints": hints, "context": {"tool_name": tool_name, "code": "tool_not_available"},
        "recoverable": False, "errors": [f"Tool not found: {tool_name}"], "warnings": [],
    })
