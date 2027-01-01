"""Paths a Slurm job reads or binds, checked on the submission host.

A compute node sees the cluster's shared filesystems, not this host's
``/tmp`` or a filesystem held in its memory. MDDataBench v5 lost 11 first
jobs to such paths: an ``--output-dir`` under ``/tmp``, a container bind of a
directory that existed only on the login side, and job directories with a
typo (``/data1/$USER`` for ``/data1/$PROJECT/$USER``) that existed only
because the agent's sandbox root was a tmpfs it could write to. The
container then failed to start (``FATAL: container creation failed: mount
hook function failure``) seconds into the job. Each is refused here.

``MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS=1`` lifts the host-local check for a
single-machine Slurm, where the "compute node" is this host.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from pathlib import Path
from typing import Iterable, Optional

ALLOW_LOCAL_ENV = "MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS"
LOCAL_PREFIXES = ("/tmp", "/var/tmp", "/dev/shm", "/run/user", "/private/tmp", "/private/var/tmp")
_MEMORY_FILESYSTEMS = {"tmpfs", "ramfs", "devtmpfs"}
_PATH_FLAG = re.compile(r"^--[\w-]*(?:file|dir)$")
_NOT_PATH_FLAGS = {"--profile"}
_UNEXPANDED = re.compile(r"[$`*?]")


def _unescape_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mount_table(path: str = "/proc/self/mounts") -> list[tuple[str, str]]:
    """``(mount point, fstype)`` of this process's mount namespace."""
    try:
        with open(path) as handle:
            text = handle.read()
    except OSError:
        return []
    table = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            table.append((_unescape_mount(parts[1]), parts[2]))
    return table


def _mount_of(path: str, table: list[tuple[str, str]]) -> Optional[tuple[str, str]]:
    best = None
    for point, fstype in table:
        root = point.rstrip("/") or "/"
        if root == "/" or path == root or path.startswith(root + "/"):
            if best is None or len(root) >= len(best[0]):
                best = (root, fstype)
    return best


def nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def local_paths_allowed() -> bool:
    return os.environ.get(ALLOW_LOCAL_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def unshared_reason(path, *, table: Optional[list[tuple[str, str]]] = None) -> Optional[str]:
    """Why a compute node cannot see ``path`` (None when it can, as far as
    this host can tell): under a host-local temporary directory, or on a
    filesystem held in this host's memory."""
    if local_paths_allowed():
        return None
    resolved = Path(os.path.realpath(os.path.expanduser(str(path))))
    text = str(resolved)
    for prefix in LOCAL_PREFIXES:
        if text == prefix or text.startswith(prefix + "/"):
            return f"{text} is under {prefix}, a directory local to this host"
    existing = str(nearest_existing(resolved))
    mount = _mount_of(existing, mount_table() if table is None else table)
    if mount and mount[1] in _MEMORY_FILESYSTEMS:
        where = "" if existing == text else f" (its nearest existing directory {existing} is)"
        return (f"{text} is on a {mount[1]} filesystem mounted at {mount[0]}{where}, which lives in "
                "this host's memory")
    return None


def execution_source(source, commands):
    """Keep effective CLI paths paired with the original validated payload."""
    from mdclaw.slurm.execution import Execution, PayloadKind
    from mdclaw.slurm.script_check import ManualScript

    paths = {}
    kind = PayloadKind.STRUCTURED
    if isinstance(source, ManualScript):
        kind = source.kind
        # Check wrapper files separately from the CLI's effective options.
        for tokens in [*source.external, *(prefix for _, prefix, _ in source.calls)]:
            for flag, value in path_options(tokens):
                if value and not _UNEXPANDED.search(value):
                    paths[flag, os.path.expanduser(value)] = None
        source = source.text
    for check in commands:
        if check.log_file:
            paths["--log-file", check.log_file] = None
        for key, value in check.values.items():
            flag = "--" + key.replace("_", "-")
            if _PATH_FLAG.fullmatch(flag) and flag not in _NOT_PATH_FLAGS and isinstance(value, (str, Path)) and value:
                paths[flag, str(value)] = None
    return Execution(source, tuple(paths), kind)


def command_path_arguments(command) -> list[tuple[str, str | Path]]:
    """``(flag, value)`` of every ``--*-dir`` / ``--*-file`` argument in a
    command or script, quotes removed (``--job-dir '/data1/x'`` is the path
    ``/data1/x``, not ``'/data1/x'``)."""
    from mdclaw.slurm.execution import Execution

    if isinstance(command, Execution):
        return [(flag, Path(value)) for flag, value in command.paths]
    found: list[tuple[str, str]] = []
    for raw in (command or "").replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            tokens = [t.strip("'\"") for t in line.split()]
        found.extend(path_options(tokens))
    return found


def path_options(tokens):
    for i, token in enumerate(tokens):
        head, eq, value = token.partition("=")
        if eq and _PATH_FLAG.match(head) and head not in _NOT_PATH_FLAGS:
            yield head, value
        elif (_PATH_FLAG.match(token) and token not in _NOT_PATH_FLAGS and i + 1 < len(tokens)
              and not tokens[i + 1].startswith("-")):
            yield token, tokens[i + 1]


def legacy_external_paths(argv: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """Compatibility only. A standalone -- ends the old path option prefix."""
    prefix = argv[:argv.index("--")] if "--" in argv else argv
    return tuple((flag, path) for flag, path in path_options(prefix) if path)


def declared_external_paths(paths) -> tuple[str, ...]:
    """Freeze existing shared inputs at their literal location for same-path binds."""
    if not isinstance(paths, list):
        raise ValueError("Supply paths as a list of existing files and directories.")
    result = {}
    for i, name in enumerate(paths):
        field = f"paths[{i}]"
        if not isinstance(name, str) or not name or "\0" in name:
            raise ValueError(f"Use a nonempty path string without NUL bytes for {field}.")
        try:
            name.encode("utf-8")
            mode = os.stat(name).st_mode
            path = os.path.abspath(name)
            resolved = os.path.realpath(name, strict=True)
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Check {field} on the submission host ({exc}).") from exc
        if path != resolved or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ValueError(f"Use the real path of a regular file or directory for {field} and in argv.")
        if path in result:
            raise ValueError(f"Remove the duplicate declaration at {field}.")
        result[path] = None
    return tuple(result)


def literal_path(value: str) -> Optional[Path]:
    """The absolute path a value names, or None when the shell decides it."""
    if isinstance(value, Path):
        return value.absolute()
    if not value or _UNEXPANDED.search(value):
        return None
    return Path(os.path.abspath(os.path.expanduser(value)))


def bind_path_of(flag: str, value: str) -> Optional[str]:
    """What a container must bind for one path argument: the directory, or
    a file's parent directory."""
    path = literal_path(value)
    if path is None:
        return None
    path = Path(os.path.realpath(path))
    return str(path.parent if flag.endswith("file") else path)


def bind_source(entry: str) -> str:
    """The host side of a ``src[:dst[:opts]]`` bind entry."""
    return str(entry).split(":", 1)[0]


def check_paths(items: Iterable[tuple[str, str, bool]], *, on_error=None) -> Optional[dict]:
    """The ``submission_path_not_shared`` refusal for the first path a compute
    node cannot see. ``items``: ``(role, path, must_exist)``."""
    from mdclaw._common import create_validation_error

    table = None if local_paths_allowed() else mount_table()
    for item in items:
        role, raw, must_exist = item
        if raw is None:
            continue
        if "\0" in str(raw):
            error = create_validation_error(role, "Remove the NUL byte from this path.", code="script_arguments_invalid")
            return on_error(item, error) if on_error else error
        path = Path(os.path.abspath(os.path.expanduser(str(raw))))
        try:
            if must_exist and not path.exists():
                reason = f"{path} does not exist on this host"
            else:
                reason = unshared_reason(path, table=table)
        except OSError as exc:
            reason = f"Cannot inspect the path on this host ({exc})"
        if reason is None:
            continue
        fix = _path_fix(role, path)
        error = create_validation_error(
            role, f"the job's {role} {path} is not visible from a compute node: {reason}",
            expected="a path on the cluster's shared filesystem",
            actual=str(path),
            hints=[f"{ALLOW_LOCAL_ENV}=1 lifts this check on a single-machine Slurm, where jobs run on "
                   "this host."],
            code="submission_path_not_shared",
            context_extra={"path": str(path), "role": role, "reason": reason},
        )
        error["next_action"] = fix
        return on_error(item, error) if on_error else error
    return None


def _path_fix(role: str, path: Path) -> str:
    if role == "output_dir":
        return "Resubmit with --output-dir set to a directory on shared storage (the job directory works)"
    if role == "working directory":
        return ("cd to the study directory (on shared storage) and retry the submission from there; "
                ".mdclaw_cluster.json is read from the working directory")
    if role == "job_dir":
        return ("The job directory itself must live on shared storage: check the path for a typo; if the "
                "DAG really lives on this host's local or memory filesystem, rebuild it under the shared "
                "study directory")
    return f"Change {role} in the submitted command to a path on shared storage."
