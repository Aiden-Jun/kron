"""kron - turn shell command chains into reusable shortcuts."""

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

__version__ = "0.1.0"

USAGE = """\
Usage: kron <shortcut> [args...]

Options:
  -l, --list     list available shortcuts
  --init         create config files you can edit
  -h, --help     show this help
  --version      show the version

Config directory: {config_dir}"""

# Used for any config file that does not exist. `kron --init` writes them out.
DEFAULTS = {
    "shortcuts.json": {
        "commit-msg": ['echo "%g0(%o(git diff --cached))"'],
        "fullpush": [
            "git add .",
            'git commit -m "%g0(%o(git diff --cached))"',
            "git push origin HEAD",
        ],
        "push": ["git add .", 'git commit -m "%0"', "git push origin HEAD"],
    },
    "mcalls.json": {
        "0": "Only output the message, nothing else. "
        "Suggest a one line concise git commit message for: %0",
    },
    "settings.json": {"model": "qwen3.5:2b", "double_check_ai_output": True},
}


class KronError(Exception):
    """Stops the shortcut. `code` becomes kron's exit code."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


# --- Config ---------------------------------------------------------------


def config_dir() -> Path:
    if os.environ.get("KRON_HOME"):
        return Path(os.environ["KRON_HOME"]).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "kron"


def load(name: str) -> dict:
    path = config_dir() / name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DEFAULTS[name]
    except (OSError, ValueError) as e:
        raise KronError(f"Cannot read {path}: {e}")
    if not isinstance(data, dict):
        raise KronError(f"{path} must contain a JSON object")
    return data


def load_shortcuts() -> dict[str, list[str]]:
    shortcuts = load("shortcuts.json")
    for name, commands in shortcuts.items():
        if not isinstance(commands, list) or not all(isinstance(c, str) for c in commands):
            raise KronError(f"shortcuts.json: '{name}' must be a list of command strings")
    return shortcuts


def load_mcalls() -> dict[str, str]:
    mcalls = load("mcalls.json")
    for key, prompt in mcalls.items():
        if not isinstance(prompt, str):
            raise KronError(f"mcalls.json: '{key}' must be a string")
    return mcalls


def init_config():
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in DEFAULTS.items():
        path = directory / name
        if path.exists():
            print(f"Kept    {path}")
        else:
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            print(f"Created {path}")


# --- Parsing --------------------------------------------------------------
#
# A command is parsed once into a list of parts: plain strings, Arg, Shell and
# AI. Values are filled in afterwards and never parsed again, so kron syntax
# inside an argument, command output or AI reply is just text.


@dataclass
class Arg:
    index: int


@dataclass
class Shell:
    parts: list


@dataclass
class AI:
    key: str
    args: list[list]


TOKEN = re.compile(
    r"%(?P<escaped>%(?:\d|o\(|g\d+\())"
    r"|%(?P<arg>0|[1-9]\d*)(?!\d)"
    r"|%(?P<shell>o)\("
    r"|%g(?P<ai>\d+)\("
)


def parse(text: str) -> list:
    parts = []
    pos = 0
    while match := TOKEN.search(text, pos):
        parts.append(text[pos:match.start()])
        pos = match.end()
        if match["escaped"]:
            parts.append(match["escaped"])
        elif match["arg"]:
            parts.append(Arg(int(match["arg"])))
        else:
            pieces, pos = split_call(text, pos)
            if match["shell"]:
                parts.append(Shell(parse(",".join(pieces))))
            else:
                args = [] if pieces == [""] else [parse(unquote(p)) for p in pieces]
                parts.append(AI(match["ai"], args))
    parts.append(text[pos:])
    return parts


def quote_state(text: str, quote: str = "") -> str:
    """Return the quote character still open after `text`, or ""."""
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
    return quote


def split_call(text: str, start: int) -> tuple[list[str], int]:
    """Read up to the closing parenthesis, splitting on top-level commas.

    Returns the pieces and the position after the parenthesis.
    """
    pieces = []
    depth = 0
    quote = ""
    piece_start = pos = start
    while pos < len(text):
        ch = text[pos]
        if ch == "\\" and quote != "'":
            pos += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif ch == ")" or (ch == "," and not depth):
            pieces.append(text[piece_start:pos])
            piece_start = pos + 1
            if ch == ")":
                return pieces, pos + 1
        pos += 1
    raise KronError(f"Missing closing parenthesis or quote in: {text}")


def unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def check(parts: list, arg_count: int, mcalls: dict[str, str], where: str):
    """Raise if the parts need an argument or mcall that does not exist."""
    for part in parts:
        if isinstance(part, Arg) and part.index >= arg_count:
            raise KronError(
                f"{where} needs argument %{part.index}, but got {arg_count} argument(s). "
                f"Write %%{part.index} for a literal %{part.index}."
            )
        elif isinstance(part, Shell):
            check(part.parts, arg_count, mcalls, where)
        elif isinstance(part, AI):
            if part.key not in mcalls:
                raise KronError(f"{where} uses %g{part.key}, but mcalls.json has no '{part.key}'")
            for arg in part.args:
                check(arg, arg_count, mcalls, where)
            prompt = [p for p in TOKEN.finditer(mcalls[part.key]) if p["arg"]]
            check([Arg(int(p["arg"])) for p in prompt], len(part.args), mcalls, f"mcall '{part.key}'")


# --- Running --------------------------------------------------------------


class Runner:
    def __init__(self, args: list[str], mcalls: dict[str, str], settings: dict):
        self.args = args
        self.mcalls = mcalls
        self.settings = settings

    def value(self, part) -> str:
        if isinstance(part, Arg):
            return self.args[part.index]
        if isinstance(part, Shell):
            return self.shell(part.parts, capture=True)
        if isinstance(part, AI):
            return self.ai(part)
        return part

    def shell(self, parts: list, capture: bool = False) -> str:
        # Values reach the shell as environment variables, so it never
        # interprets their contents as code.
        env = dict(os.environ)
        command = shown = quote = ""
        for part in parts:
            value = self.value(part)
            if isinstance(part, str):
                command += value
                shown += value
                quote = quote_state(value, quote)
                continue
            name = f"KRON_VALUE_{len(env)}"
            env[name] = value.replace("\0", "")
            ref = "${%s}" % name
            if quote == "'":
                ref = f"'\"{ref}\"'"
            elif not quote and isinstance(part, Arg):
                ref = f'"{ref}"'  # an argument stays one word, like "$1"
            command += ref
            shown += shlex.quote(value) if not quote and isinstance(part, Arg) else value

        if not command.strip():
            return ""
        print(f"[RUN] {shown}", flush=True)
        try:
            result = subprocess.run(
                command, shell=True, env=env, encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE if capture else None,
            )
        except OSError as e:
            raise KronError(f"Could not run command: {e}")
        if result.returncode:
            code = result.returncode
            raise KronError(f"Command failed with exit code {code}: {shown}",
                            code if code > 0 else 128 - code)
        return result.stdout.strip() if capture else ""

    def ai(self, call: AI) -> str:
        args = ["".join(self.value(p) for p in arg) for arg in call.args]
        for i, arg in enumerate(args):
            if not arg.strip():
                raise KronError(f"Argument {i} of %g{call.key} is empty, so the AI was not called")

        prompt = TOKEN.sub(
            lambda m: args[int(m["arg"])] if m["arg"] else m["escaped"] or m[0],
            self.mcalls[call.key],
        )
        model = self.settings["model"]
        try:
            # Imported here so shortcuts without AI start fast and work without it.
            from clean_ollama import Client, Message, Role

            _, reply, _ = Client(model).generate([Message(Role.USER, prompt)])
        except Exception as e:
            raise KronError(f"AI call to '{model}' failed: {e}")
        reply = " ".join(reply.split())
        if not reply:
            raise KronError(f"'{model}' returned an empty reply")
        print(f"[AI] {reply}", flush=True)
        if self.settings["double_check_ai_output"]:
            approve()
        return reply


def approve():
    while True:
        try:
            answer = input("[Double check] Approve AI output? [y/n]: ").strip().lower()
        except EOFError:
            answer = "n"
        if answer == "y":
            return
        if answer == "n":
            raise KronError("AI output rejected")


def run_shortcut(name: str, args: list[str]):
    shortcuts = load_shortcuts()
    if name not in shortcuts:
        raise KronError(f"No shortcut named '{name}'. Run 'kron --list' to see them all.")
    mcalls = load_mcalls()
    settings = {**DEFAULTS["settings.json"], **load("settings.json")}

    # Check every command first, so a typo never leaves a chain half-finished.
    commands = [parse(c) for c in shortcuts[name]]
    for parts in commands:
        check(parts, len(args), mcalls, f"'{name}'")

    runner = Runner(args, mcalls, settings)
    for parts in commands:
        runner.shell(parts)


def list_shortcuts():
    for name, commands in load_shortcuts().items():
        print(name)
        for command in commands:
            print(f"    {command}")


def main():
    if os.name == "nt":
        sys.exit("kron needs a POSIX shell. On Windows, run it inside WSL.")
    args = sys.argv[1:]
    try:
        if not args or args[0] in ("-h", "--help"):
            print(USAGE.format(config_dir=config_dir()))
            sys.exit(0 if args else 1)
        elif args[0] in ("-l", "--list"):
            list_shortcuts()
        elif args[0] == "--init":
            init_config()
        elif args[0] == "--version":
            print(f"kron {__version__}")
        else:
            run_shortcut(args[0], args[1:])
    except KronError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(e.code)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
