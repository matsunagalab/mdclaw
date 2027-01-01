"""Compile a task's static Singularity mounts before any Slurm reservation."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shlex

from mdclaw._common import create_validation_error
from mdclaw.slurm.execution import Execution, PayloadKind
from mdclaw.slurm.paths import check_paths, command_path_arguments, literal_path


@dataclass(frozen=True)
class Mount:
    source: Path
    destination: Path
    origin: str
    mode: str = ""
    # A required subtree or individual file that must keep its host identity.
    required: Path | None = None
    create: bool = False

    def spec(self):
        # The runtime trims each CSV field before splitting on colons.
        if self.mode == "ro" or str(self.destination)[-1].isspace():
            return f"{self.source}:{self.destination}:{self.mode or 'rw'}"
        if self.source == self.destination:
            return str(self.source)
        return f"{self.source}:{self.destination}"


class MountError(ValueError):
    def __init__(self, error, *, task=False):
        super().__init__(error["message"])
        self.error = error
        self.task = task


def _invalid(reason, origins, dest=None, *, task=False):
    error = create_validation_error(
        "container.bind_paths", reason, code="invalid_parameter_value",
        context_extra={"destination": str(dest) if dest else None, "origins": origins})
    error["next_action"] = (
        f"Correct container.bind_paths ({', '.join(origins)}). {reason} "
        "Use one compatible source and mode per destination, preserving required paths.")
    raise MountError(error, task=task)


def _source(raw):
    # Resolve links before '..'. Destination names are lexical paths in the image.
    return Path(os.path.realpath(raw))


def _configured(entries):
    if not isinstance(entries, list):
        _invalid("Supply a list of src[:/dest[:ro|rw]] entries.", ["bind_paths"])
    by_dest = {}
    for i, entry in enumerate(entries):
        role = f"bind_paths[{i}]"
        parts = entry.split(":") if isinstance(entry, str) else []
        if (not parts or not parts[0] or len(parts) > 3 or "," in entry or "\0" in entry
                or len(parts) > 1 and not parts[1].startswith("/")
                or len(parts) == 3 and parts[2] not in {"ro", "rw"}):
            _invalid("Use src[:/absolute/dest[:ro|rw]] without commas.", [role])
        try:
            entry.encode("utf-8")
        except UnicodeError:
            _invalid("Supply UTF-8 bind paths.", [role])
        source = _source(parts[0])
        name = parts[1] if len(parts) > 1 else os.path.abspath(parts[0])
        dest = Path(os.path.normpath("/" + name.lstrip("/")))
        mode = parts[2] if len(parts) == 3 else "rw"
        mount = Mount(source, dest, role, mode)
        old = by_dest.setdefault(dest, mount)
        if (old.source, old.mode) != (source, mode):
            _invalid(f"Conflicting mounts at {dest}: {old.spec()} and {mount.spec()}.",
                     [old.origin, role], dest)
    return sorted(by_dest.values(), key=lambda m: m.destination)


def _inputs(command):
    external = isinstance(command, Execution) and command.external_argv
    if external and command.declared_paths is not None:
        for i, raw in enumerate(command.declared_paths):
            path = Path(raw)
            yield Mount(path, path, f"external.paths[{i}]", required=path)
        return
    for flag, value in command_path_arguments(command):
        literal = literal_path(value)
        if literal is None:
            continue
        path = _source(literal)
        bound = path.parent if flag.endswith("file") else path
        # The worker walks the original argument. An intermediate name/..
        # could traverse a redirected mount even when the last path matches.
        parts = Path(value).parts
        backtrack = any(b == ".." and a != ".." for a, b in zip(parts, parts[1:]))
        if backtrack or path != Path(os.path.abspath(literal)):
            _invalid(f"Use the real path {path} for {flag} in the container command.",
                     [flag, "container path"], literal, task=True)
        tool = isinstance(command, Execution) and command.kind != PayloadKind.EXTERNAL
        writes = tool and flag in {"--job-dir", "--output-dir", "--log-file", "--output-file"}
        create = not external and flag.endswith("dir") and flag not in {"--job-dir", "--study-dir"}
        yield Mount(bound, bound, flag, "rw" if writes else "", path, create)


def _extract_bind_paths(command):
    """Preview the command's own bind sources, without creating directories."""
    return sorted({str(m.source) for m in _inputs(command)})


def _requirements(command, container, primary, job_dir):
    for role, raw in [("working directory", Path.cwd()), ("output_dir", primary)]:
        path = _source(raw)
        yield Mount(path, path, role)
    if job_dir:
        path = _source(job_dir)
        yield Mount(path, path, "job_dir", "rw", path)
    if container.get("source_mode") == "overlay" and container.get("source_root"):
        path = _source(container["source_root"])
        yield Mount(path, path, "source_root", required=path)
    yield from _inputs(command)


def _writes_at(need, dest):
    if need.mode != "rw":
        return False
    if need.origin not in {"--job-dir", "job_dir"} or not dest.is_relative_to(need.destination):
        return True
    from mdclaw.node.round_registry import REGISTRY_NAME

    # A DAG maintains its indexes, event stream and nodes. A sibling reference
    # directory can stay read-only without disabling those writes.
    relative = dest.relative_to(need.destination)
    return not relative.parts or relative.parts[0] in {
        "nodes", "events", "progress.json", "progress.lock", REGISTRY_NAME,
    }


def _covered(need, configured):
    """A parent may supply an input. A redirect inside an input changes it."""
    # Only an explicit child can override the access mode of its parent.
    covering = max((m for m in configured if need.destination.is_relative_to(m.destination)),
                   key=lambda m: len(m.destination.parts), default=None)
    for entry in configured:
        dest = entry.destination
        parent = need.destination.is_relative_to(dest)
        if not parent and not (need.required and dest.is_relative_to(need.required)):
            continue
        origins = [entry.origin, need.origin]
        if entry.source != dest:
            _invalid(f"{entry.spec()} would replace {need.origin} at {dest}.", origins, dest, task=True)
        if not _writes_at(need, dest) or (parent and entry != covering):
            continue
        if entry.mode == "ro":
            _invalid(f"{need.origin} needs write access at {dest}.", origins, dest, task=True)
        if need.origin in {"job_dir", "--job-dir"} and entry.source.is_file():
            _invalid(f"Bind the DAG directory instead of {dest} to allow atomic file replacement.",
                     origins, dest, task=True)
    return covering is not None


def _validate_sources(mounts, configured, emitted, warnings):
    # Check even sources covered by a configured ancestor. Delay mkdir until
    # conflicts and visibility have been checked for the whole task.
    for m in emitted:
        if any(c in str(p) for p in (m.source, m.destination) for c in ',:\r'):
            _invalid("Use paths without commas, colons or carriage returns for --bind.",
                     [m.origin], m.destination, task=m not in configured)
    error = check_paths(((m.origin, m.source, False) for m in mounts))
    if error:
        role = error["context"]["role"]
        shared = role.startswith("bind_paths[")
        if shared:
            error["next_action"] = f"Set container.{role} to a source on shared storage."
        raise MountError(error, task=not shared)
    create = {m.source for m in mounts if m.create}
    for m in sorted(mounts, key=lambda m: m.source):
        if os.path.exists(m.source):
            continue
        if m.source in create and os.path.isdir(m.source.parent):
            try:
                m.source.mkdir(exist_ok=True)
            except OSError:
                pass
            else:
                warnings.append(f"Created {m.source} ({m.origin}) so the container can bind it.")
                continue
        error = create_validation_error(
            m.origin, f"Cannot mount {m.source} at {m.destination}. The source is missing or inaccessible.",
            code="container_bind_missing", context_extra={"bind_source": str(m.source),
                                                         "destination": str(m.destination)})
        if m in configured:
            kept = [x.spec() for x in configured if os.path.exists(x.source)]
            error["next_action"] = (
                "mdclaw configure_container --bind-paths " + shlex.join(kept) if kept else
                """mdclaw configure_container --json-input '{"bind_paths": []}'""")
        else:
            error["next_action"] = f"Check {m.origin} and create {m.source} on shared storage before submitting."
        raise MountError(error, task=m not in configured)


def _check_nested(parent, item):
    # Only a mounted ancestor tells us what is present in the container.
    # A host symlink elsewhere at the same spelling has no bearing on it.
    target = parent.source
    reason = None
    for step in item.destination.relative_to(parent.destination).parts:
        if not target.is_dir():
            reason = "Cannot mount below a file"
            break
        target = target / step
        if target.is_symlink():
            reason = "Use a destination without symlinks in the parent mount"
            break
        if not target.exists():
            return
    if not reason and target.is_dir() != item.source.is_dir():
        reason = "File and directory types differ"
    if reason:
        dest = parent.destination if not parent.source.is_dir() else item.destination
        _invalid(f"{reason} at {dest} under {parent.spec()}.", [parent.origin, item.origin], dest)


def mount_plan(command, container, primary, *, job_dir=None, warnings=None, preview=False):
    """Freeze the exact --bind entries, with no worker-side path inference."""
    configured = _configured(container.get("bind_paths", []))
    needs = list(_requirements(command, container, primary, job_dir))
    entries = {m.destination: m for m in configured}
    for need in needs:
        if not _covered(need, configured):
            entries.setdefault(need.destination, need)
    if not preview:
        _validate_sources(configured + needs, configured, entries.values(),
                          warnings if warnings is not None else [])
    # A later parent hides an earlier child in Singularity. Preserve the
    # established order of unrelated entries, inserting ancestors first.
    ordered = {}
    for item in sorted(entries.values(), key=Mount.spec):
        parents = [entries[p] for p in item.destination.parents if p in entries]
        if parents and not preview:
            _check_nested(parents[0], item)
        for mount in [*reversed(parents), item]:
            ordered[mount.destination] = mount
    return tuple(ordered.values())
