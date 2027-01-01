# kron

Turn chains of shell commands into short, reusable shortcuts. Shortcuts are defined in JSON, can take arguments, and can use a local AI model through [Ollama](https://ollama.com), for example to write your commit messages.

```console
$ kron fullpush
[RUN] git add .
[RUN] git diff --cached
[AI] Add retry logic to the upload client
[Double check] Approve AI output? [y/n]: y
[RUN] git commit -m "Add retry logic to the upload client"
[RUN] git push origin HEAD
```

## Install

You need Python 3.10+ on macOS or Linux. On Windows, use [WSL](https://learn.microsoft.com/windows/wsl/install).

```bash
pipx install git+https://github.com/Aiden-Jun/kron.git
```

Install from GitHub as shown: the `kron` package on PyPI is an unrelated project.

AI shortcuts also need [Ollama](https://ollama.com) running with a model downloaded. Everything else works without it.

```bash
ollama pull qwen3.5:2b
```

## Built-in shortcuts

| Shortcut | What it does |
|---|---|
| `kron push "message"` | Stages everything, commits with your message, pushes the current branch |
| `kron fullpush` | The same, with an AI-written commit message |
| `kron commit-msg` | Prints an AI-written message for your staged changes, without committing |

`kron --list` shows every shortcut and the commands it runs.

## Make your own

Run `kron --init` to create the config files in `~/.config/kron`, then edit `shortcuts.json`. Each shortcut is a list of commands:

```json
{
  "greet": ["echo Hello %0"],
  "branch": ["git switch -c %0", "git push -u origin %0"],
  "where": ["echo \"You are in %o(pwd)\""]
}
```

```bash
kron greet World
```

Commands run in order, and the chain stops at the first one that fails. Each command runs in its own shell, so a `cd` only lasts for that command. Use `cd somewhere && command` to combine them.

### Syntax

| Write | To insert |
|---|---|
| `%0`, `%1`, ... | An argument given to the shortcut |
| `%o(command)` | The output of a shell command |
| `%gN(arg, ...)` | An AI reply to prompt `N` from `mcalls.json` |
| `%%0`, `%%o(`, `%%g0(` | The literal text `%0`, `%o(`, `%g0(` |

These can be nested, as in `%g0(%o(git diff --cached))`.

Inserted values are treated as plain text, so quotes or backticks in an argument or AI reply can't run as shell code. An argument always stays one word. Output from `%o` and `%g` splits on spaces unless you put it in double quotes, like `$(...)` in a shell.

### AI prompts

Prompts live in `mcalls.json`. Inside a prompt, `%0`, `%1`, ... are the arguments passed to `%gN(...)`:

```json
{
  "0": "Suggest a one line git commit message for: %0",
  "1": "Explain this error in one sentence: %0"
}
```

```json
{
  "explain": ["echo \"%g1(%0)\""]
}
```

Replies are joined into a single line.

### Settings

`settings.json`:

| Setting | Default | Meaning |
|---|---|---|
| `model` | `"qwen3.5:2b"` | Ollama model to use |
| `double_check_ai_output` | `true` | Ask before using each AI reply |

To keep the config somewhere else, set `KRON_HOME` to that directory.

## Development

```bash
git clone https://github.com/Aiden-Jun/kron.git
cd kron
python3 -m unittest discover tests
```

The tests need no dependencies, model or Ollama server.

## License

[MIT](LICENSE)
