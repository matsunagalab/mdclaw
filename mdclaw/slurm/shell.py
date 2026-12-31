"""Project executable shell words without evaluating the user's script.

Keep command boundaries, substitution scopes and deferred function bodies.
A control-flow branch contributes possible commands, never execution rights.
"""
from __future__ import annotations

import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

_REDIRECT = re.compile(r"&>>?|<<<|<<-?|>>|[<>]&|<>|>\||[<>]")
_PREFIX = {"if", "then", "elif", "else", "while", "until", "do", "!"}
_FUNCTION = re.compile(r"(?:function\s+(?P<long>[\w.-]+)(?:\s*\(\s*\))?|(?P<short>[\w.-]+)\s*\(\s*\))\s*")
_GROUP = re.compile(r"\(|\{(?=\s|[;&|])")
_CONTROL = re.compile(r"(?:if|fi|while|until|for|done|case|esac)(?=\s|[;&|]|$)")
_TIME = re.compile(r"time\s+(?:-p\s+)?(?:--\s+)?")
_ELEMENT_ASSIGNMENT = re.compile(r"\[([0-9]+)\]\+?=")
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
    "env": _Launcher(("-u", "--unset", "-C", "--chdir"), ("-i", "--ignore-environment")),
    "timeout": _Launcher(("-s", "--signal", "-k", "--kill-after"),
                         ("--preserve-status", "--foreground", "-v", "--verbose"), operands=1),
    "stdbuf": _Launcher(("-i", "--input", "-o", "--output", "-e", "--error")),
    "nice": _Launcher(("-n", "--adjustment")),
    "command": _Launcher(switches=("-p",)),
    "nohup": _Launcher(),
    "exec": _Launcher(("-a",), ("-c", "-l")),
    "time": _Launcher(("-f", "--format", "-o", "--output"), ("-p", "-v")),
    "srun": _Launcher(
        ("-n", "--ntasks", "-N", "--nodes", "-c", "--cpus-per-task", "-G", "--gpus", "--gres", "--mpi",
         "--cpu-bind", "--gpu-bind", "--gpus-per-task", "-p", "--partition", "--mem", "--mem-per-cpu",
         "--mem-per-gpu", "--chdir", "-D", "-o", "--output", "-e", "--error", "--job-name", "-J", "-t",
         "--time", "--account", "-A", "--export", "--constraint", "-C"),
        ("--exclusive", "--overlap", "--exact", "--unbuffered", "-u", "--pty", "--label", "-l",
         "--kill-on-bad-exit", "--export=ALL", "--verbose", "-v", "--quiet", "-Q")),
    # -nv is diagnosed by the container guard, which can explicitly allow it.
    "singularity": _Launcher(
        ("-B", "--bind", "--pwd", "--env", "--env-file", "--home", "--overlay"),
        ("-nv", "--nv", "--rocm", "--cleanenv", "--contain", "--containall", "--no-home", "-e", "-C"),
        ("exec", "run"), operands=1),
}
_LAUNCHERS["apptainer"] = _LAUNCHERS["singularity"]
_LAUNCHERS["mamba"] = _LAUNCHERS["micromamba"] = _LAUNCHERS["conda"]
# Only these wrappers can invoke a builtin in the calling shell.
_BUILTIN_PREFIXES = {"command": _LAUNCHERS["command"], "builtin": _Launcher()}
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")


def executable(words: list[str], *, launchers=_LAUNCHERS) -> int:
    """Locate the executable in an assignment or launcher chain."""
    i = 0
    while i < len(words):
        if _ASSIGNMENT.match(words[i]):
            i += 1
            continue
        head = Path(words[i]).name
        spec = launchers.get(head)
        if spec is None:
            return i
        i += 1
        if spec.commands:
            if i == len(words) or words[i] not in spec.commands:
                if i < len(words) and words[i].startswith("-"):
                    raise ValueError("Cannot locate the launcher subcommand")
                return i - 1
            i += 1
        while i < len(words) and words[i].startswith("-"):
            flag = words[i]
            if head == "command" and flag in {"-v", "-V"}:
                return len(words)
            # Never guess a following word is a command when it might be
            # an option value. Attached values do not affect the boundary.
            takes_value = flag in spec.values
            if not (takes_value or flag == "--" or "=" in flag or flag in spec.switches
                    or (flag[:2] in spec.values and len(flag) > 2)):
                raise ValueError("Unknown launcher option arity")
            i += 1 + takes_value
            if flag == "--":
                break
        i += spec.operands
    return len(words)


_PYTHON = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*)?")
# Short flags may be combined. The first option taking a value consumes
# the rest of its word, or one following word if nothing is attached.
_PYTHON_OPTIONS = re.compile(r"-[bBdEiIOPqRsStuvx]*(?:([mcWXhV?])(.*))?")


class _SplitWord(str):
    """An unquoted expansion can supply extra arguments after word splitting."""


def _python_module(words: list[str], start: int, dynamic: int | None) -> int | None:
    """Consume only the words that select the program, including option values."""
    prefix = enumerate(words[start:], start)
    for index, word in prefix:
        # Once a non-option prefix is fixed, expansion in a script path
        # cannot change how Python treats the following application data.
        if not word.startswith(("-", "$")) or word in {"-", "--", "--version"} or word.startswith("--help"):
            return None
        if word == "--check-hash-based-pycs":
            mode, value = word, None
        else:
            match = _PYTHON_OPTIONS.fullmatch(word)
            if not match:
                raise ValueError("Unknown Python option arity")
            mode, value = match.groups()
            if mode is None:
                continue
            if mode in {"c", "h", "V", "?"}:
                return None
        operand = word
        if not value:
            index, operand = next(prefix, (index, ""))
            value = operand
        if isinstance(operand, _SplitWord) or (dynamic is not None and dynamic <= index):
            raise ValueError("Dynamic Python argument vector")
        if mode == "m":
            if "$" in value:
                raise ValueError("Dynamic Python module")
            return index + 1 if value == "mdclaw._cli" else None
    return None


def mdclaw_argv(words: list[str]) -> tuple[list[str], list[str]] | None:
    """Separate a launcher prefix from MDClaw arguments before checking the CLI."""
    start = executable(words)
    if start == len(words):
        return None
    dynamic = next((i for i, w in enumerate(words) if "[@]" in w or "[*]" in w), None)
    if dynamic is not None and dynamic <= start:
        raise ValueError("Dynamic launcher")
    head = Path(words[start]).name
    if head == "mdclaw":
        end = start + 1
    elif _PYTHON.fullmatch(head):
        end = _python_module(words, start + 1, dynamic)
        if end is None:
            return None
    else:
        return None
    if dynamic is not None:
        raise ValueError("Dynamic MDClaw arguments")
    return words[:end], words[end:]


@dataclass
class Invocation:
    words: list[str]
    line: str | None  # Only an entire top-level line can be a literal CLI.
    conditional: bool = False
    indirect: bool = False
    setup_can_fail: bool = False


@dataclass
class _Block:
    body: list
    name: str | None = None
    isolated: bool = True
    background: bool = False
    conditional: bool = False
    pipeline_tail: bool = False


@dataclass
class _Scope:
    """Possible function bindings and the shell options affecting their lifetime."""

    functions: dict[str, tuple[_Block | None, ...]] = field(default_factory=dict)
    protected: dict[str, bool] = field(default_factory=dict)  # name -> definitely read-only
    lastpipe: bool = False

    def fork(self):
        return _Scope(self.functions.copy(), self.protected.copy(), self.lastpipe)

    def bind(self, name, body, uncertain):
        """Both a definition and a removal can leave a previous binding live."""
        if self.protected.get(name):
            return
        old = self.functions.get(name, (None,)) if uncertain or name in self.protected else ()
        self.functions[name] = old if body is None and None in old else (*old, body)

    def update(self, head, args, definite) -> bool:
        """Apply binding effects and report a known successful builtin."""
        if head == "shopt" and "lastpipe" in args:
            if "-s" in args:
                self.lastpipe = True
            elif definite and "-u" in args:
                self.lastpipe = False
        elif head == "readonly" and "-f" in args:
            for name in self.functions.keys() & set(args):
                self.protected[name] = self.protected.get(name, False) or (
                    definite and None not in self.functions[name]
                )
        elif head == "unset" and "-v" not in args:
            # Plain unset removes a function only if no variable shadows it.
            certain = definite and "-f" in args
            for name in self.functions.keys() & set(args):
                self.bind(name, None, not certain)
            return certain and self.protected.keys().isdisjoint(args)
        return False


_INTERPRETERS = {"trap", "eval", "bash", "sh", "zsh"}


def _indirect_body(words):
    """Separate shell source from data and assign deferred actions to signals."""
    if not any(w.rsplit("/", 1)[-1] in _INTERPRETERS for w in words):
        return None
    command = words[executable(words):]
    if command[:1] == ["builtin"]:
        command = command[1:]
    if len(command) < 2:
        return None
    program, *args = command
    if program == "trap":
        if args[0] == "--":
            args = args[1:]
        if len(args) > 1:
            return args[0], args[1:]
    if program == "eval":
        return " ".join(args), []
    if Path(program).name in {"bash", "sh", "zsh"}:
        # The child may execute its positional arguments as well as -c.
        if any("mdclaw" in arg for arg in args):
            raise ValueError("Dynamic interpreter")
        i = 0
        while i + 1 < len(args) and args[i].startswith("-"):
            flag = args[i]
            if not flag.startswith("--") and "c" in flag:
                return args[i + 1], []
            i += 2 if flag in {"-o", "-O", "--rcfile", "--init-file"} else 1
    return None


def shell_commands(script: str) -> list[Invocation]:
    """Resolve functions at their call sites, in order, with bounded expansion."""
    program = []
    _scan(script, 0, "", program, 0)
    calls = []
    remaining = 100_000

    def visit(block, scope, depth, args, conditional=False, inherited=None):
        nonlocal remaining
        # Functions and brace groups share their shell's traps. Only that
        # shell resolves a surviving exit handler at end of input.
        deferred = {} if inherited is None else inherited

        may_fail = may_return = False

        def indirect(body):
            # A second shell evaluation cannot prove literal MDClaw argv.
            # Resolve function references in command position only, with
            # the same scanner and the same depth and expansion budget.
            nested = []
            _scan(body, 0, "", nested, depth + 1, indirect=True)
            failed, _ = visit(nested, scope.fork(), depth + 1, [], True)
            return failed

        def observe(*, exiting):
            # ERR, DEBUG and signals can run with any binding seen while
            # their handler is live. Sample each interval before closing it.
            for signal, actions in deferred.items():
                if exiting == (signal == "EXIT"):
                    for body in actions:
                        indirect(body)

        def failure_point():
            nonlocal may_fail
            may_fail = True
            observe(exiting=True)

        def enter(group, parameters, uncertain):
            # Scope controls binding changes. Only foreground commands
            # return a status to the caller. Shared groups already observe
            # this shell's traps at the point of failure.
            nonlocal may_fail, may_return
            # With lastpipe, the final foreground stage may share this
            # shell. Keep both possible bindings if job control is unknown.
            shared_tail = group.pipeline_tail and scope.lastpipe
            if group.isolated:
                failed, _ = visit(group.body, scope.fork(), depth + 1, parameters, uncertain)
                if failed and not group.background:
                    failure_point()
            if not group.isolated or shared_tail:
                failed, returned = visit(group.body, scope, depth + 1, parameters, uncertain or shared_tail, deferred)
                may_fail |= failed
                # A return leaves the current function, crossing brace groups
                # but never the call boundary or an isolated child shell.
                may_return |= returned and group.name is None

        for item in block:
            conditional |= may_return
            remaining -= (1 if isinstance(item, _Block) else
                          1 + len(item.words) + item.words.count(None) * len(args))
            if depth > 64 or remaining < 0:
                raise ValueError("Unbounded shell expansion")
            if isinstance(item, _Block):
                if item.name:
                    observe(exiting=False)
                    scope.bind(item.name, item, conditional or item.conditional)
                else:
                    enter(item, args, conditional or item.conditional)
                continue
            if item.setup_can_fail:
                failure_point()  # expansion and redirection precede side effects
            words = [value for word in item.words for value in (args if word is None else [word])]
            index = next((i for i, w in enumerate(words) if not _ASSIGNMENT.match(w)), len(words))
            if index == len(words):
                continue
            head = words[index]
            # None preserves the external executable when a definition
            # can be absent. Such a call cannot grant literal stage rights.
            bindings = scope.functions.get(head, (None,))
            # The statement can run unconditionally even when not written on
            # its own line. Only the latter matters for literal stage rights.
            definite = len(bindings) == 1
            certain = definite and not (conditional or item.conditional or item.setup_can_fail)
            for fn in bindings:
                if fn is not None:
                    enter(fn, words[index + 1:], not certain)
            if None not in bindings:
                continue
            if "$" in Path(head).name:
                raise ValueError("Dynamic command name")
            elif dispatch := _indirect_body(words):
                body, signals = dispatch
                if signals:
                    observe(exiting=False)
                elif indirect(body):
                    failure_point()
                for signal in signals:
                    key = "EXIT" if signal == "0" else signal
                    if definite and not (conditional or item.conditional):
                        deferred.pop(key, None)
                    if body not in ("-", ""):
                        deferred.setdefault(key, []).append(body)
            else:
                if head in _BUILTIN_PREFIXES:
                    index = executable(words, launchers=_BUILTIN_PREFIXES)
                    if index < len(words):
                        head = words[index]
                may_return |= head == "return"
                if head == "unset":
                    observe(exiting=False)
                if scope.update(head, words[index + 1:], certain):
                    continue
                # With errexit, any failed command can end this shell.
                # A later trap reset cannot rule out an earlier invocation.
                if head not in {":", "true"} and not item.setup_can_fail:
                    failure_point()
                calls.append(Invocation(words, item.line if definite else None,
                                        item.conditional or not definite, item.indirect))
        if inherited is None:
            observe(exiting=False)
            observe(exiting=True)
        return may_fail, may_return

    visit(program, _Scope(), 0, [])
    return calls


def _valid_index(digits: str) -> bool:
    """Bash evaluates a numeric subscript as a signed shell integer."""
    base = 8 if digits.startswith("0") else 10
    try:
        return int(digits, base) <= sys.maxsize
    except ValueError:
        return False


def _scan(text, start, end, program, depth, *, indirect=False):
    if depth > 64:
        raise ValueError("Shell nesting too deep")
    argv = []
    redirect = setup_can_fail = split = False
    quote = word = ""
    array_assignment = ""
    first = start
    command_start = list_start = 0
    piped = False
    conditional = 0
    case_depth = 0
    continued = False

    def expands_filenames():
        # Assignment values undergo parameter expansion only. In argument
        # position, unquoted parameters can themselves supply patterns.
        if quote:
            return False
        if array_assignment:
            return not _ELEMENT_ASSIGNMENT.match(word)
        return not (_ASSIGNMENT.match(word) and all(w and _ASSIGNMENT.match(w) for w in argv))

    def finish_word():
        nonlocal word, redirect, setup_can_fail, split
        if word:
            setup_can_fail |= redirect
            value, = shlex.split(word)
            if split:
                value = _SplitWord(value)
                split = False
            if redirect:
                redirect = False
            elif argv or word not in _PREFIX:
                # Only quoted "$@" forwards complete argument boundaries.
                argv.append(None if word in {'"$@"', '"${@}"'} else value)
            word = ""

    def finish_command(op=""):
        nonlocal command_start, list_start, piped, continued, setup_can_fail
        finish_word()
        if redirect:
            raise ValueError("Missing redirect operand")
        if argv or setup_can_fail:
            whole = (not (depth or conditional or case_depth or continued)
                     and (not first or text[first - 1] == "\n") and text[i:i+1] in ("", "\n"))
            program.append(Invocation(argv.copy(), text[first:i].strip() if whole else None,
                                      bool(conditional or case_depth or continued), indirect, setup_can_fail))
            setup_can_fail = False
            argv.clear()
        if op == "\n" and continued and command_start == len(program):
            return
        # The final pipeline member has distinct scope rules. & backgrounds
        # the complete AND/OR list, even if its last command is a builtin.
        pipe = op in ("|", "|&")
        if (pipe or piped) and command_start < len(program):
            program[command_start:] = [_Block(program[command_start:], pipeline_tail=not pipe)]
        if op == "&" and list_start < len(program):
            program[list_start:] = [_Block(program[list_start:], background=True)]
        command_start = len(program)
        piped = pipe
        continued = piped or op in ("&&", "||")
        if not continued:
            list_start = command_start

    def group(pos, marker, name=None, isolated=True, background=False):
        child = _Block([], name, isolated, background, bool(conditional or case_depth or continued))
        program.append(child)
        return _scan(text, pos, marker, child.body, depth + 1, indirect=indirect)

    i = start
    while i < len(text):
        char = text[i]
        if not quote and not array_assignment and char == end and (end != "}" or (not word and not argv)):
            finish_command()
            return i + 1
        if char == "\\" and quote != "'":
            word += text[i:i + 2]
            i += 2
            continue
        if char in {"'", '"'} and quote in {"", char}:
            quote = "" if quote else char
        elif quote != "'" and (text.startswith("$(", i) or char == "`"
                               or (not quote and text.startswith(("<(", ">("), i))):
            if array_assignment:
                raise ValueError("Dynamic array initializer")
            split |= not quote and char in "$`"
            marker = "`" if char == "`" else ")"
            i = group(i + (1 if char == "`" else 2), marker, background=char in "<>")
            word += "$SUBSTITUTION"
            continue
        elif quote != "'" and char == "$" and text[i + 1:i + 2]:
            split |= not (quote or array_assignment)
            # Parameter expansion precedes the command, including a trap
            # reset. With nounset even an unbraced variable can abort it.
            if text[i + 1] in "?*@":
                setup_can_fail |= text[i + 1] != "?" and expands_filenames()
                word += text[i:i + 2]
                i += 2
                continue
            setup_can_fail |= text[i + 1].isalnum() or text[i + 1] in "_{!"
        elif not quote:
            if char == "#" and not word:
                i = text.find("\n", i)
                if i < 0:
                    i = len(text)
                continue
            # Filename expansion applies to argument words, not assignment
            # values. A lone opening bracket is a literal.
            if char in "*?" or (char == "]" and "[" in word):
                setup_can_fail |= expands_filenames()
            # Array elements share quoting and expansion, never command
            # syntax. Consume the complete assignment prefix before testing
            # for patterns so a numeric subscript cannot become a glob.
            if array_assignment:
                if char == ")":
                    word, array_assignment = array_assignment, ""
                elif char.isspace():
                    word = ""
                elif char == "(":
                    raise ValueError("Dynamic array initializer")
                elif not word and (prefix := _ELEMENT_ASSIGNMENT.match(text, i)):
                    setup_can_fail |= not _valid_index(prefix[1])
                    word = prefix[0]
                    i = prefix.end()
                    continue
                else:
                    word += char
                i += 1
                continue
            if char.isspace() and char != "\n":
                finish_word()
                i += 1
                continue
            if not (argv or word or redirect):
                # Retain all possible invocations in control flow. Definitions
                # inside a branch cannot establish a unique function binding.
                if keyword := _CONTROL.match(text, i):
                    op = keyword[0]
                    if op == "esac":
                        case_depth -= 1
                    elif op == "case":
                        case_depth += 1
                    else:
                        conditional += -1 if op in {"fi", "done"} else 1
                if match := _TIME.match(text, i):
                    i = match.end()
                    continue
                fn = _FUNCTION.match(text, i)
                if fn and indirect:
                    raise ValueError("An indirect definition can change the caller's function bindings")
                coproc = _COPROC.match(text, i)
                if fn or coproc:
                    i = (fn or coproc).end()
                if match := _GROUP.match(text, i):
                    name = (fn["long"] or fn["short"]) if fn else None
                    subshell = text[i] == "("
                    i = group(match.end(), ")" if subshell else "}", name, subshell or bool(coproc), background=bool(coproc))
                    continue
                if fn:
                    raise ValueError("Expected a grouped function body")
                if coproc:
                    continue
            if char == "(" and _ASSIGNMENT.fullmatch(word):
                array_assignment, word = word, ""
                i += 1
                continue
            if match := _REDIRECT.match(text, i):
                if match[0] in {"<<", "<<-"}:
                    raise ValueError("Cannot distinguish here-document data from shell input")
                if word.isdecimal() and char in "<>":
                    word = ""
                finish_word()
                redirect = True
                i = match.end()
                continue
            if char == ")" and case_depth:
                # The case selector and the arm pattern preceding ')' are data.
                word = ""
                argv.clear()
                i += 1
                first = i
                continue
            if char in ";&|\n":
                op = text[i:i+2] if text.startswith(("||", "&&", "|&"), i) else char
                finish_command(op)
                i += len(op)
                first = i
                continue
            if char in "()":
                raise ValueError("Unmatched parenthesis")
        word += char
        i += 1
    if quote or end or array_assignment:
        raise ValueError("Unclosed shell expression")
    finish_command()
    return i
