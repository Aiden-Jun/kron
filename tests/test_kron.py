"""End-to-end tests: run kron.py as a real process against a temporary config.

The only fake is the clean_ollama module, so no model or Ollama server is needed.
Run with: python3 -m unittest discover tests
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KRON = Path(__file__).resolve().parent.parent / "kron.py"

# Records the prompt it was given and replies with $FAKE_REPLY.
FAKE_CLEAN_OLLAMA = '''
import os
from enum import Enum

class Role(Enum):
    USER = "user"

class Message:
    def __init__(self, role, content):
        self.content = content

class Client:
    def __init__(self, model):
        self.model = model

    def generate(self, messages, tools=None, think=False):
        if "FAKE_ERROR" in os.environ:
            raise RuntimeError(os.environ["FAKE_ERROR"])
        with open(os.environ["FAKE_LOG"], "a") as f:
            f.write(self.model + "|" + messages[0].content)
        return "", os.environ.get("FAKE_REPLY", "reply"), []
'''


class KronTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "config"
        self.home.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        lib = self.root / "lib"
        lib.mkdir()
        (lib / "clean_ollama.py").write_text(FAKE_CLEAN_OLLAMA)
        self.log = self.root / "prompts.log"
        self.env = {
            **os.environ,
            "KRON_HOME": str(self.home),
            "PYTHONPATH": str(lib),
            "FAKE_LOG": str(self.log),
        }

    def config(self, shortcuts=None, mcalls=None, settings=None):
        files = {
            "shortcuts.json": shortcuts,
            "mcalls.json": mcalls,
            "settings.json": settings or {"double_check_ai_output": False},
        }
        for name, data in files.items():
            if data is not None:
                (self.home / name).write_text(json.dumps(data))

    def kron(self, *args, stdin="", **env):
        return subprocess.run(
            [sys.executable, str(KRON), *args],
            input=stdin, capture_output=True, text=True, timeout=15,
            cwd=self.work, env={**self.env, **env},
        )

    def lines(self, result):
        """Command output, without kron's own [RUN]/[AI] lines."""
        return [l for l in result.stdout.splitlines() if not l.startswith("[")]


class ArgumentTests(KronTest):
    def test_substitutes_positional_arguments(self):
        self.config({"greet": ["echo Hello %0 and %1"]})
        self.assertEqual(self.lines(self.kron("greet", "Ann", "Bob")), ["Hello Ann and Bob"])

    def test_two_digit_arguments(self):
        self.config({"s": ["echo %10 %1"]})
        self.assertEqual(self.lines(self.kron("s", *"abcdefghijk")), ["k b"])

    def test_arguments_are_data_not_shell_code(self):
        nasty = "it's \"$(touch pwned)\" `touch pwned`; touch pwned  #"
        self.config({"s": ["echo %0", "echo \"%0\"", "echo '%0'"]})
        result = self.kron("s", nasty)
        self.assertEqual(self.lines(result), [nasty] * 3)
        self.assertFalse((self.work / "pwned").exists())

    def test_kron_syntax_inside_an_argument_is_literal(self):
        self.config({"s": ["echo \"%0\" %1"]})
        result = self.kron("s", "%1 %o(touch pwned)", "x")
        self.assertEqual(self.lines(result), ["%1 %o(touch pwned) x"])

    def test_missing_argument_aborts_before_running_anything(self):
        self.config({"s": ["touch ran", "echo %0"]})
        result = self.kron("s")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("%0", result.stderr)
        self.assertFalse((self.work / "ran").exists())

    def test_double_percent_escapes_kron_syntax(self):
        self.config({"s": ["echo %%0 100%%"]})
        self.assertEqual(self.lines(self.kron("s")), ["%0 100%%"])

    def test_zero_padded_printf_format_is_left_alone(self):
        self.config({"s": ["printf '%03d\\n' 7"]})
        result = self.kron("s")
        self.assertEqual(self.lines(result), ["007"])
        self.assertEqual(result.stderr, "")


class ShellTests(KronTest):
    def test_inline_output_is_substituted(self):
        self.config({"s": ["echo [%o(echo hi)]", "echo got %o(echo \"a)b\")"]})
        self.assertIn("got a)b", self.lines(self.kron("s")))

    def test_inline_commands_nest_and_take_arguments(self):
        self.config({"s": ["echo got %o(echo %o(echo %0))"]})
        self.assertEqual(self.lines(self.kron("s", "a)b"))[-1], "got a)b")

    def test_inline_output_is_data_not_shell_code(self):
        (self.work / "f").write_text('"; touch pwned; echo "$(touch pwned) %o(touch pwned)')
        self.config({"s": ['echo "%o(cat f)"']})
        self.kron("s")
        self.assertFalse((self.work / "pwned").exists())

    def test_unquoted_inline_output_splits_into_words(self):
        self.config({"s": ["printf '<%s>\\n' %o(echo a b)"]})
        self.assertEqual(self.lines(self.kron("s"))[-2:], ["<a>", "<b>"])

    def test_failure_stops_the_chain_and_sets_exit_code(self):
        self.config({"s": ["exit 3", "touch ran"]})
        self.assertEqual(self.kron("s").returncode, 3)
        self.assertFalse((self.work / "ran").exists())

    def test_inline_failure_stops_the_chain(self):
        self.config({"s": ["touch ran%o(exit 4)"]})
        self.assertEqual(self.kron("s").returncode, 4)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_large_stderr_does_not_hang(self):
        self.config({"s": ["head -c 300000 /dev/zero | tr '\\0' x >&2; echo done"]})
        self.assertIn("done", self.lines(self.kron("s")))

    def test_unclosed_call_is_an_error(self):
        self.config({"s": ["touch ran", "echo %o(pwd"]})
        result = self.kron("s")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.work / "ran").exists())


class AITests(KronTest):
    def test_prompt_arguments_and_model(self):
        self.config({"s": ["echo %g0(%0, \"x, y\", %o(echo z))"]}, {"0": "P %0|%1|%2"},
                    {"model": "m", "double_check_ai_output": False})
        result = self.kron("s", "a, b) 'c %1")
        self.assertEqual(self.log.read_text(), "m|P a, b) 'c %1|x, y|z")
        self.assertEqual(self.lines(result)[-1], "reply")

    def test_reply_is_data_not_shell_code(self):
        reply = 'Fix "x" `touch pwned` $(touch pwned) %o(touch pwned)'
        self.config({"s": ['echo "%g0(a)"']}, {"0": "%0"})
        self.assertEqual(self.lines(self.kron("s", FAKE_REPLY=reply))[-1], reply)
        self.assertFalse((self.work / "pwned").exists())

    def test_multiline_reply_becomes_one_line(self):
        self.config({"s": ['echo "%g0(a)"']}, {"0": "%0"})
        self.assertEqual(self.lines(self.kron("s", FAKE_REPLY="a\n\nb\n"))[-1], "a b")

    def test_ai_failure_and_empty_reply_stop_the_chain(self):
        self.config({"s": ["touch ran%g0(a)"]}, {"0": "%0"})
        for env in ({"FAKE_ERROR": "model not found"}, {"FAKE_REPLY": " "}):
            result = self.kron("s", **env)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(list(self.work.iterdir()), [])

    def test_empty_prompt_argument_stops_before_calling_ai(self):
        self.config({"s": ["echo %g0(%o(true))"]}, {"0": "%0"})
        self.assertEqual(self.kron("s").returncode, 1)
        self.assertFalse(self.log.exists())

    def test_unknown_mcall_is_an_error(self):
        self.config({"s": ["touch ran%g7(a)"]}, {"0": "%0"})
        result = self.kron("s")
        self.assertEqual(result.returncode, 1)
        self.assertIn("7", result.stderr)

    def test_approval(self):
        self.config({"s": ["touch %g0(a)"]}, {"0": "%0"}, {"double_check_ai_output": True})
        for answer in ("n\n", ""):  # "" is end-of-input
            self.assertEqual(self.kron("s", stdin=answer).returncode, 1)
            self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(self.kron("s", stdin="huh\ny\n").returncode, 0)
        self.assertTrue((self.work / "reply").exists())


class CliTests(KronTest):
    def test_unknown_shortcut_fails(self):
        self.config({"s": ["true"]})
        result = self.kron("nope")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nope", result.stderr)

    def test_list(self):
        self.config({"hello": ["echo hi"]})
        result = self.kron("--list")
        self.assertEqual(result.returncode, 0)
        self.assertIn("hello", result.stdout)
        self.assertIn("echo hi", result.stdout)

    def test_init_creates_config_and_keeps_existing_files(self):
        self.config({"mine": ["echo hi"]})
        self.assertEqual(self.kron("--init").returncode, 0)
        self.assertEqual(json.loads((self.home / "shortcuts.json").read_text()), {"mine": ["echo hi"]})
        self.assertIn("0", json.loads((self.home / "mcalls.json").read_text()))

    def test_broken_config_is_a_clean_error(self):
        for content in ("{oops", "[]", '{"s": 5}'):
            (self.home / "shortcuts.json").write_text(content)
            result = self.kron("s")
            self.assertEqual(result.returncode, 1)
            self.assertIn("shortcuts.json", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_shortcut_options_are_passed_through(self):
        self.config({"s": ["echo %0"]})
        self.assertEqual(self.lines(self.kron("s", "--list")), ["--list"])


class DefaultShortcutTests(KronTest):
    """The built-in shortcuts, used when there is no config at all."""

    def setUp(self):
        super().setUp()
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            self.env[k] = "t"
        for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            self.env[k] = "t@example.com"
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.git("init", "-q", "--bare", str(self.root / "remote.git"))
        self.git("init", "-q")
        self.git("checkout", "-q", "-b", "feature")
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        (self.work / "new.txt").write_text("brand new line\n")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.work, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_push_commits_and_pushes_current_branch(self):
        result = self.kron("push", 'say "hi"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%s", "origin/feature"), 'say "hi"')

    def test_fullpush_describes_the_staged_diff(self):
        result = self.kron("fullpush", stdin="y\n", FAKE_REPLY="Add `new` file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("brand new line", self.log.read_text())
        self.assertEqual(self.git("log", "-1", "--format=%s", "origin/feature"), "Add `new` file")

    def test_commit_msg_prints_without_committing(self):
        self.git("add", ".")
        self.assertEqual(self.kron("commit-msg", stdin="y\n").returncode, 0)
        self.assertEqual(self.git("status", "--short"), "A  new.txt")


if __name__ == "__main__":
    unittest.main()
