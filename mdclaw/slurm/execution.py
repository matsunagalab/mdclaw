"""Execution values crossing the Slurm boundary. No shell parsing here."""
from __future__ import annotations

import shlex
from pathlib import Path
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mdclaw.slurm.mounts import Mount


class PayloadKind(Enum):
    STRUCTURED = auto()
    MDCLAW = auto()
    EXTERNAL = auto()
    MIXED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class MdclawCommand:
    """Internal CLI request. The executable is argv[0], never a second script."""

    argv: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "argv", tuple(self.argv))


@dataclass(frozen=True)
class Execution:
    """A checked CLI payload and its effective path arguments for the writer.

    The source is the very same value that supplied the CLI arguments. File
    visibility and bind checks need the resolved paths, not another parse.
    """

    source: MdclawCommand | str | tuple[str, ...]
    paths: tuple[tuple[str, str], ...]
    kind: PayloadKind = PayloadKind.STRUCTURED
    # An empty declaration is meaningful. None retains legacy option inference.
    declared_paths: tuple[str, ...] | None = None
    mounts: tuple[Mount, ...] | None = None

    @property
    def external_argv(self):
        return isinstance(self.source, tuple)

    def record(self, script=None):
        if self.external_argv:
            payload = {"executable": self.source[0], "argv": list(self.source[1:])}
            if self.declared_paths is not None:
                payload["paths"] = list(self.declared_paths)
            return {"external": payload}
        return {"script": script if isinstance(script, str) else render_command(self)}


def external_execution(value) -> Execution:
    """The only conversion from a public external object to a literal argv."""
    from mdclaw.slurm.paths import declared_external_paths, legacy_external_paths
    from mdclaw.slurm.shell import needs_launcher, program_selector

    if (not isinstance(value, dict) or set(value) - {"executable", "argv", "paths"}
            or "executable" not in value or not isinstance(value.get("argv"), list)):
        raise ValueError("Provide executable, argv (a list of strings) and optionally paths.")
    words = (value["executable"], *value["argv"])
    if any(not isinstance(w, str) or "\0" in w for w in words):
        raise ValueError("Use strings without NUL bytes for executable and every argument.")
    if not words[0].strip() or words[0].startswith("-"):
        raise ValueError("Supply one nonempty executable name or path.")
    for w in words:
        w.encode("utf-8")
    path = Path(words[0])
    if needs_launcher(path.name):
        raise ValueError("Use the application executable directly, without a shell or launcher wrapper.")
    target = program_selector(words)
    if path.parts[-2:] == ("mdclaw", "_cli.py") or (target and target[:2] in {("m", "mdclaw"), ("m", "mdclaw._cli")}):
        raise ValueError("Use a direct MDClaw stage with its node context.")
    if target and target[0] == "c":
        raise ValueError("Use a fixed external Python file or module instead of inline code.")
    if "paths" in value:
        return Execution(words, (), PayloadKind.EXTERNAL, declared_external_paths(value["paths"]))
    operands = words[target[2] if target else 1:]
    return Execution(words, legacy_external_paths(operands), PayloadKind.EXTERNAL)


def render_command(command: Execution | MdclawCommand | str) -> str:
    """Render only at script or display boundaries."""
    if isinstance(command, Execution):
        if command.external_argv:
            return "exec -- " + shlex.join(command.source)
        command = command.source
    return shlex.join(command.argv) if isinstance(command, MdclawCommand) else command
