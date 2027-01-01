"""Admit fixed manual invocations. No evaluation, mutable state or control-flow prediction."""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

_REDIRECT = re.compile(r"&>>?|<<<|<<-?|>>|[<>]&|<>|>\||[<>]")
_FUNCTION = re.compile(r"(?:function\s+(?P<long>[\w.-]+)(?:\s*\(\s*\))?|(?P<short>[\w.-]+)\s*\(\s*\))\s*")
_GROUP = re.compile(r"\(|\{(?=\s|[;&|])")
_TIME = re.compile(r"time\s+(?:-p\s+)?(?:--\s+)?")
_COPROC = re.compile(r"coproc\s+(?:[\w.-]+\s+(?=[{(]))?")


@dataclass(frozen=True)
class _Launcher:
    """Grammar up to the child executable, never its positional arguments."""

    values: tuple[str, ...] = ()    # options consuming the next word
    switches: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    operands: int = 0              # e.g. timeout duration or container image


_LAUNCHERS = {
    "pixi": _Launcher(("-e", "--environment", "--manifest-path"),
                      ("--frozen", "--locked", "--no-install", "--clean-env"), ("run",)),
    "conda": _Launcher(("-n", "--name", "-p", "--prefix", "--cwd"),
                       ("--no-capture-output", "--live-stream", "--debug-wrapper-scripts", "-v"), ("run",)),
    "uv": _Launcher(("--project", "--directory", "--python", "--with", "--group", "--extra"),
                    ("--frozen", "--locked", "--no-sync", "--no-project", "--active", "--offline"), ("run",)),
    "taskset": _Launcher(switches=("-c", "--cpu-list"), operands=1),
    "numactl": _Launcher(("-C", "--physcpubind", "-N", "--cpunodebind", "-m", "--membind",
                          "-i", "--interleave", "-p", "--preferred"), ("-l", "--localalloc", "--all", "-a")),
    "env": _Launcher(("-u", "--unset", "-C", "--chdir"), ("-i", "--ignore-environment", "-0")),
    "timeout": _Launcher(("-s", "--signal", "-k", "--kill-after"),
                         ("--preserve-status", "--foreground", "-v", "--verbose"), operands=1),
    "stdbuf": _Launcher(("-i", "--input", "-o", "--output", "-e", "--error")),
    "nice": _Launcher(("-n", "--adjustment")),
    "command": _Launcher(switches=("-p",)),
    "nohup": _Launcher(),
    "sudo": _Launcher(switches=("-n",)),
    "exec": _Launcher(("-a",), ("-c", "-l")),
    "time": _Launcher(("-f", "--format", "-o", "--output"), ("-p", "-v")),
    "srun": _Launcher(
        ("-n", "--ntasks", "-N", "--nodes", "-w", "--nodelist", "-c", "--cpus-per-task", "-G", "--gpus", "--gres", "--mpi",
         "--cpu-bind", "--gpu-bind", "--gpus-per-task", "--ntasks-per-node", "--gpus-per-node",
         "-p", "--partition", "--mem", "--mem-per-cpu",
         "--mem-per-gpu", "--hint", "--chdir", "-D", "-o", "--output", "-e", "--error", "--job-name", "-J", "-t",
         "--time", "--account", "-A", "--export", "--constraint", "-C"),
        ("--version", "--exclusive", "--overlap", "--exact", "--unbuffered", "-u", "--pty", "--label", "-l",
         "--kill-on-bad-exit", "--export=ALL", "--verbose", "-v", "--quiet", "-Q")),
    # -nv is diagnosed by the container guard, which can explicitly allow it.
    "singularity": _Launcher(
        ("-B", "--bind", "--pwd", "--env", "--env-file", "--home", "--overlay"),
        ("-nv", "--nv", "--rocm", "--cleanenv", "--contain", "--containall", "--no-home", "-e", "-C"),
        ("exec", "run"), operands=1),
}
_LAUNCHERS["apptainer"] = _LAUNCHERS["singularity"]
_LAUNCHERS["mamba"] = _LAUNCHERS["micromamba"] = _LAUNCHERS["conda"]
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_SCALAR = re.compile(r"\$(?:[A-Za-z_]\w*|\d|\{(?:[A-Za-z_]\w*|\d+)\})")


def executable(words: list[str], source, i: int) -> int:
    """Locate the executable in an assignment or launcher chain."""
    while i < len(words):
        if _ASSIGNMENT.match(words[i]):
            i += 1
            continue
        if isinstance(words[i], Expansion):
            raise ValueError("Dynamic executable or wrapper")
        head = Path(words[i]).name
        if head in {"apptainer", "singularity", "docker"}:
            action = next((w for w in words[i + 1:] if not w.startswith("-")), "")
            if action == "run" or (head != "docker" and action in {"exec", "shell"}):
                source.containers.append((f"{head} {action}", head != "docker" and "-nv" in words[i + 1:]))
        spec = _LAUNCHERS.get(head)
        if spec is None:
            return i
        i += 1
        if spec.commands:
            if i < len(words) and isinstance(words[i], Expansion):
                raise ValueError("Dynamic launcher subcommand")
            if i == len(words) or words[i] not in spec.commands:
                if i < len(words) and words[i].startswith("-"):
                    raise ValueError("Cannot locate the launcher subcommand")
                return i - 1
            i += 1
        while i < len(words) and words[i].startswith("-"):
            flag = words[i]
            option = flag.partition("=")[0] if flag.startswith("--") else flag[:2]
            if option in {"--chdir", "--cwd", "--directory", "--pwd", "-D"} or (head == "env" and option == "-C"):
                raise ValueError("Wrapper may change target directory")
            if (head, option) in {("env", "-i"), ("env", "--ignore-environment"), ("exec", "-c")}:
                source.changes_identity = True
            if head == "env" and option in {"-u", "--unset"}:
                key = flag[len(option):].lstrip("=") or next(iter(words[i+1:i+2]), "")
                _check_variable(key)
            if head == "command" and flag in {"-v", "-V"}:
                return len(words)
            # Never guess a following word is a command when it might be
            # an option value. Attached values do not affect the boundary.
            takes_value = flag in spec.values
            if not (takes_value or flag == "--" or flag.partition("=")[0] in spec.values + spec.switches
                    or (flag[:2] in spec.values and len(flag) > 2)):
                raise ValueError(f"Unknown option width for {head} {option}")
            i += 1 + takes_value
            if flag == "--":
                break
        i += spec.operands
    return len(words)


# Reserve versioned Python names, including alphabetic ABI tags on builds.
_PYTHON = re.compile(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*[a-z]*)?(?:-dbg)?")
# Short flags may be combined. The first option taking a value consumes
# the rest of its word, or one following word if nothing is attached.
_PYTHON_OPTIONS = re.compile(r"-[bBdEiIOPqRsStuvx]*(?:([mcWXhV?])(.*))?")


class Expansion(str):
    """A quoted scalar is one word but its value is unknown."""


class _SplitWord(Expansion):
    """A word that cannot be proven to occupy a single argv position."""


def variable_width(words):
    return any(isinstance(w, _SplitWord) for w in words)


def literal_prefix(words):
    """Only literal argv can be reconstructed with shlex.join.

    Variable expansion and leading shell assignments must retain their
    original spelling, even when the stage arguments can be corrected.
    """
    return not (words and _ASSIGNMENT.match(words[0])) and not any(isinstance(w, Expansion) for w in words)


def _literal_output(code):
    """A constant print is data even when its message names an executable."""
    import ast

    try:
        expr = ast.parse(code, mode="eval").body
    except (ValueError, SyntaxError, RecursionError):
        return False
    return (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "print"
            and not expr.keywords and all(isinstance(arg, ast.Constant) for arg in expr.args))


def _python_target(words, start, standalone):
    """Consume only the words that select the program, including option values."""
    prefix = enumerate(words[start:], start)
    for index, word in prefix:
        if isinstance(word, Expansion) and word.startswith("-"):
            raise ValueError("Dynamic Python option")
        # Once a non-option prefix is fixed, expansion in a script path
        # cannot change how Python treats the following application data.
        if word == "--version" or word.startswith("--help"):
            return None
        if not word.startswith("-") or word in {"-", "--"}:
            if word == "--":
                index, word = next(prefix, (index, ""))
            # Historical file-only calls allow a variable suffix. This
            # cannot justify a following argv or a redirected program.
            if (standalone and index == len(words) - 1 and isinstance(word, Expansion)
                    and re.match(r"[./a-zA-Z0-9_]", word) and not any(c in word for c in "*?[")):
                return None
            if not _script_file(word):
                raise ValueError("Use a fixed Python script or a direct module invocation")
            return "file", word, index + 1
        if word == "--check-hash-based-pycs":
            mode, value = word, None
        else:
            match = _PYTHON_OPTIONS.fullmatch(word)
            if not match:
                raise ValueError("Unknown Python option arity")
            mode, value = match.groups()
            if mode is None:
                continue
            if mode in {"h", "V", "?"}:
                return None
        operand = word
        if not value:
            index, operand = next(prefix, (index, ""))
            value = operand
        if isinstance(operand, _SplitWord):
            raise ValueError("Dynamic Python argument vector")
        if mode in {"c", "m"}:
            if isinstance(operand, Expansion) or not value:
                raise ValueError("Dynamic Python program")
            return mode, value, index + 1
    raise ValueError("Use an explicit Python program instead of reading code from standard input")


def program_selector(words, start=0, *, standalone=False):
    """Inspect only the executable and interpreter prefix of a literal vector."""
    path = Path(words[start])
    if path.name == "mdclaw":
        return "m", "mdclaw._cli", start + 1
    if _PYTHON.fullmatch(path.name):
        return _python_target(words, start + 1, standalone)
    return None


def needs_launcher(head):
    return head in _LAUNCHERS or head in _SHELLS or head in _INTERPRETERS or head == "docker"


@dataclass
class Invocation:
    words: list[str]
    line: str | None  # Only a complete, direct line can identify a packed batch.


@dataclass
class _Group:
    body: list
    name: str | None = None


_CONDITIONAL = object()


# This is an admission grammar, not a model of Bash state changes. Data
# commands may mention an executable without invoking it. A program using
# functions admits only fixed calls and these independent setup statements.
_DATA = {"echo", "printf", "test", "[", ":", "true", "false", "wait", "pwd", "tee", "cat",
         "export", "module", "mkdir", "date", "hostname", "sleep", "which", "type",
         "nvidia-smi", "grep", "head", "tail", "wc", "sort", "uniq"}
_CONTROL = {"if", "then", "else", "elif", "fi", "for", "do", "done", "while", "until", "case", "select", "!", "[[", "function"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_INTERPRETERS = {"xargs", "eval", "trap", "alias", "builtin", "unset", "declare", "typeset", "readonly",
                 "mapfile", "readarray", "compgen", "complete", "source", "."}
_LOCATION = {"cd", "pushd", "popd"}


_RESERVED = {"SLURM_JOB_ID", "SLURM_ARRAY_TASK_ID", "SLURM_ARRAY_JOB_ID", "MDCLAW_MPS_SLOT"}


def _clause_body(words):
    """Expose the same command boundary after a keyword as after a newline."""
    head, *args = words
    if head == "for" and args[1:2] == ["in"]:
        _check_variable(args[0])
        return []
    if head in {"if", "then", "else", "elif", "do", "fi", "done"}:
        return args
    if head == "trap" and len(args) == 2 and all(c not in args[0] for c in ";&|<>$`\\()\n"):
        data = args[0].split()
        if not data or data[0] in _DATA:
            return data
    raise ValueError("Unsupported control syntax")


def _literal_document(text):
    header, _, body = text.partition("\n")
    head, _, tag = header.partition("<<")
    tag = tag.strip().strip("'")
    lines = body.splitlines()
    return (head.strip() in _DATA and tag.isidentifier() and lines.count(tag) == 1
            and lines[-1] == tag and not any(x in text for x in ("$", "`", ";", "mdclaw", "\\")))


def _identity_operand(word):
    # Bare variable destinations and launcher key=value operands are
    # reserved. Reading the value with $VAR is not an assignment.
    return any(key.rstrip("+") in _RESERVED for key in re.split("[=,]", word))


def _check_variable(word):
    """The assigned value may vary. Its destination must be a fixed user name."""
    key = word.partition("=")[0]
    if key in _RESERVED or not key.isidentifier():
        raise ValueError("Use a literal variable name and keep scheduler identity unchanged")


def _check_assignments(words):
    for word in words:
        if _ASSIGNMENT.match(word):
            _check_variable(word)


def _setup(words):
    head, *args = words
    if head == "export":
        for item in args:
            if item.startswith("-"):
                raise ValueError("Only export NAME or export NAME=value is supported")
            _check_variable(item)
        return True
    return (head in {":", "module"}
            or (head in {"source", "."} and len(args) == 1 and args[0].endswith("/activate"))
            or (head in {"conda", "mamba", "micromamba"} and args[:1] == ["activate"]))


def validate_environment(text):
    """Environment setup and payloads have distinct, non-overlapping roles."""
    program = []
    _scan(text.strip(), 0, "", program, 0)
    for item in program:
        if not isinstance(item, Invocation) or item.line is None or None in item.words:
            raise ValueError("Use one environment setup statement per line")
        words = item.words
        _check_assignments(words)
        if all(_ASSIGNMENT.match(w) for w in words) or _setup(words):
            continue
        raise ValueError("Only environment setup is allowed")


# Only for opaque operands. An executable name has word boundaries.
# A Python module may be attached to its interpreter option (-umMODULE).
_ENTRY_POINT = re.compile(r"(?<![\w.-])mdclaw(?![\w.-])|mdclaw\._cli(?![\w.])")


def _guard_operands(args, functions=(), *, module=None):
    """Refuse evidence of forwarding. Never reconstruct or authorize a child."""
    for i, word in enumerate(args):
        key, sep, value = word.partition("=")
        if module:
            option = _PYTHON_OPTIONS.fullmatch(word)
            if key == "--module" or (option and option[1] == "m"):
                selected = (value if key == "--module" else option[2]) or next(iter(args[i+1:i+2]), "")
                if selected == "mdclaw._cli" or isinstance(selected, Expansion) or isinstance(word, Expansion):
                    raise ValueError("Unresolved module selector")
        if word in functions:
            raise ValueError("Possible function dispatch")
        if not _ENTRY_POINT.search(word):
            continue
        target = value if sep and key.startswith("-") else word
        if module:
            path = Path(target)
            if (path.parts[-2:] != ("mdclaw", "_cli.py")
                    and not any(w.startswith("-") for w in target.split()[1:])
                    and not (path.name in {"mdclaw", "mdclaw._cli"} and module.possible_cli(path.name, args[i+1:]))):
                continue
        elif target.startswith(("/", "./", "../")) and shlex.quote(target) == target and _script_file(target):
            continue
        raise ValueError("Expose the nested invocation as a direct command")


def _check_external(words, index, target, names, source, opaque):
    """Only a single terminal call can be a transparent forwarding function."""
    if target and target[0] != "file":
        mode, value, end = target
        if mode == "c" and "mdclaw" in value and not _literal_output(value):
            raise ValueError("Expose the inline invocation as a direct command")
        _guard_operands(words[end:], module=source)
        return
    # Preserve the dot builtin even though Path(".").name is empty.
    name = os.path.basename(words[index])
    if _setup(words[index:]) or name in _DATA or _PYTHON.fullmatch(name):
        return
    operands = words[index+1:]
    if name in _SHELLS:
        if not operands or not _script_file(operands[0]):
            raise ValueError("Use a fixed external script file")
    elif opaque or name in _INTERPRETERS | _LOCATION:
        raise ValueError(f"Cannot establish a fixed call through {name}")
    if name not in _LAUNCHERS:
        _guard_operands(operands, names)


def _script_file(path):
    """An external filename must not select an option or descriptor alias."""
    if not path or isinstance(path, Expansion) or path.startswith(("-", "+")):
        return False
    resolved = Path(os.path.abspath(path))
    return (resolved.name != "mdclaw" and resolved.parts[-2:] != ("mdclaw", "_cli.py")
            and resolved.parts[1:2] not in {("dev",), ("proc",)})


def _cli_hint(words):
    """Positive evidence for optional recovery advice, never for authorization."""
    if words[0] in _CONTROL:
        words = words[1:]
    if not words or not words[0]:
        return False
    try:
        target = program_selector([w if w is not None else _SplitWord("$@") for w in words])
    except ValueError:
        return False
    return bool(target and target[:2] == ("m", "mdclaw._cli"))


def shell_commands(source) -> list[tuple[str | None, list[str], list[str]]]:
    """Expand only simple, single-definition macros with known call sites."""
    program = []
    if "<<" in source.text and _literal_document(source.text):
        return []
    _scan(source.text, 0, "", program, 0, source)
    result = []
    remaining = 50_000
    names = set()
    moves = False
    conditional = False
    has_functions = any(isinstance(item, _Group) and item.name for item in program)

    def visit(body, functions, args, depth, definitions):
        nonlocal remaining, moves, conditional
        if depth > 32:
            raise ValueError("Recursive function")
        for item in body:
            if item is _CONDITIONAL:
                conditional = True
                continue
            remaining -= 1
            if remaining < 0:
                raise ValueError("Too many expansions")
            if isinstance(item, _Group):
                if item.name:
                    if (not definitions or item.name in names or item.name in _LAUNCHERS
                            or item.name in _DATA | _INTERPRETERS | _SHELLS | _CONTROL | {"mdclaw"}
                            or _PYTHON.fullmatch(item.name)):
                        raise ValueError("Mutable or ambiguous function binding")
                    names.add(item.name)
                    functions[item.name] = item.body
                else:
                    visit(item.body, functions.copy(), args, depth + 1, False)
                continue
            words = []
            for w in item.words:
                extra = args if w is None else (w,)
                remaining -= len(extra)
                if remaining < 0:
                    raise ValueError("Too many arguments")
                words.extend(extra)
            if words and (words[0] in _CONTROL or words[0] == "trap"):
                conditional = True
                words = _clause_body(words)
            first = next((i for i, w in enumerate(words) if not _ASSIGNMENT.match(w)), len(words))
            if any(_identity_operand(w) for w in words):
                source.changes_identity = True
            _check_assignments(words[:first])
            if first == len(words):
                continue
            head = words[first]
            if isinstance(head, Expansion):
                raise ValueError("Dynamic command")
            if head in _CONTROL:
                raise ValueError("Nested control syntax")
            if head in functions:
                visit(functions[head], functions.copy(), words[first + 1:], depth + 1, True)
                continue
            if head in names:
                raise ValueError("Function used outside its static definition scope")
            if head in _LOCATION:
                moves = True
                continue
            if head == "set" and re.fullmatch(r"-(?:[eux]+|[eux]*o pipefail)", " ".join(words[first + 1:])):
                continue
            index = executable(words, source, first)
            _check_assignments(words[first:index])
            if variable_width(words[first:index]):
                raise ValueError("Dynamic executable or wrapper")
            if index == len(words):
                continue
            if "mdclaw" in words[index] and any(c.isspace() for c in words[index]):
                raise ValueError("Launcher command strings need separate arguments")
            target = program_selector(words, index, standalone=item.line is not None and index == 0)
            if not target or target[:2] != ("m", "mdclaw._cli"):
                source.external.append(words[first:])
                _check_external(words, index, target, names, source,
                                has_functions and not (depth and definitions and len(body) == 1))
                continue
            end = target[2]
            prefix, argv = words[:end], words[end:]
            source.cli_context = True
            if any(isinstance(word, Expansion) for word in argv):
                raise ValueError("Use literal CLI arguments and simple redirections")
            result.append((item.line, prefix, argv))

    # Unbound arguments have unknown width, just like any other vector.
    # Only the consumer knows whether they can change program selection.
    visit(program, {}, (_SplitWord("$@"),), 0, True)
    if conditional and (result or names):
        raise ValueError("Conditional invocation or function binding")
    if moves and result:
        raise ValueError("A directory change can alter a relative MDClaw target")
    return result


def _scan(text, start, end, program, depth, source=None):
    """Read only words, redirections and nested command boundaries.

    Retain substitutions as independent groups. Never expand variables,
    evaluate array indices, predict exit status or schedule trap handlers.
    """
    if depth > 32:
        raise ValueError("Shell nesting too deep")
    argv = []
    word = quote = ""
    kind = str
    redirect = redirected = compound = pipeline = False
    first = i = start

    def finish_word():
        nonlocal word, kind, redirect
        if not word:
            return
        if not redirect:
            value, = shlex.split(word)
            argv.append(None if word in {'"$@"', '"${@}"'} else kind(value))
        redirect = False
        word, kind = "", str

    def finish(op):
        nonlocal redirected, compound
        finish_word()
        if redirect:
            raise ValueError("Missing redirection operand")
        if argv:
            if source is not None and not source.cli_context:
                source.cli_context = _cli_hint(argv)
            direct = not (depth or compound or redirected) and op in ("", "\n")
            program.append(Invocation(argv.copy(), text[first:i].strip() if direct else None))
            argv.clear()
        compound = op not in ("", "\n")
        redirected = False

    def group(pos, marker, name=None):
        child = _Group([], name)
        program.append(child)
        return _scan(text, pos, marker, child.body, depth + 1, source)

    while i < len(text):
        c = text[i]
        if not quote and c == end and (c != "}" or not (word or argv)):
            finish(c)
            return i + 1
        if c == "\\" and quote != "'":
            if quote and text[i+1:i+2] in {"$", "`"}:
                kind = _SplitWord  # not a substitution, but shlex preserves the backslash
            if text[i:i+2] != "\\\n":
                word += text[i:i+2]
            i += 2
            continue
        if c in {"'", '"'} and quote in {"", c}:
            quote = "" if quote else c
        elif quote != "'" and (text.startswith("$(", i) or c == "`"
                               or (not quote and text.startswith(("<(", ">("), i))):
            i = group(i + (1 if c == "`" else 2), "`" if c == "`" else ")")
            word += "$SUBSTITUTION"
            kind = _SplitWord
            continue
        elif quote != "'" and c == "$":
            if text[i+1:i+2] in {"'", '"'}:
                raise ValueError("Translated or ANSI-C word")
            # Quoting alone does not establish width. Require every
            # expansion in the word to be a quoted scalar reference.
            if kind is not _SplitWord:
                kind = Expansion if quote and _SCALAR.match(text, i) else _SplitWord
        elif not quote:
            if c == "#" and not word:
                i = text.find("\n", i)
                if i < 0:
                    i = len(text)
                continue
            if c in " \t":
                finish_word()
                i += 1
                continue
            if not (argv or word or redirect):
                if match := _TIME.match(text, i):
                    i = match.end()
                    compound = True
                    continue
                fn = _FUNCTION.match(text, i)
                coproc = _COPROC.match(text, i)
                if fn and pipeline:
                    raise ValueError("Pipeline binding")
                if fn or coproc:
                    i = (fn or coproc).end()
                if match := _GROUP.match(text, i):
                    name = (fn["long"] or fn["short"]) if fn else None
                    i = group(match.end(), ")" if text[i] == "(" else "}", name)
                    compound = True
                    continue
                if fn:
                    raise ValueError("Expected a grouped function")
                if coproc:
                    compound = True
                    continue
            if c == "(" and _ASSIGNMENT.fullmatch(word):
                # Only a flat literal setup array is data. Never interpret its contents.
                data = re.match(r"\([^()$`\\]*\)", text[i:])
                if not data:
                    raise ValueError("Nonliteral array")
                i += data.end()
                continue
            if match := _REDIRECT.match(text, i):
                if match[0] in {"<<", "<<-"}:
                    raise ValueError("Here-document")
                if word.isdecimal() and c in "<>":
                    word = ""
                finish_word()
                redirect = redirected = True
                i = match.end()
                continue
            if c in ";&|\n":
                if text.startswith(("&&", "||"), i):
                    finish(c)
                    program.append(_CONDITIONAL)
                    i += 2
                    first = i
                    continue
                if c in "&|" and not (word or argv) and program and isinstance(program[-1], _Group) and program[-1].name:
                    raise ValueError("Concurrent binding")
                if c != "\n" or word or argv:
                    pipeline = c == "|"
                finish(c)
                i += 2 if text.startswith("|&", i) else 1
                first = i
                continue
            if c in "()":
                raise ValueError("Unexpected group")
            # A lone opening bracket is a literal word (the test builtin).
            if c in "*?{" or (c == "[" and (word or text[i+1:i+2].strip())) or (not word and c == "~"):
                kind = _SplitWord
        word += c
        i += 1
    if quote or end:
        raise ValueError("Unclosed expression")
    finish("")
    return i
