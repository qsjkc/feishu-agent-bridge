# Local agent CLIs

Each entry under `[agents.<alias>]` names one local command. Install the vendor CLI, sign in as the user running the bridge, and verify that its headless mode works in a disposable project. Jobs run in the selected working directory. The bridge excludes the configured notification credential variables from the environment it passes to the CLI. On Windows it uses the system HTTP and HTTPS proxy settings when the corresponding environment variables are unset.

| `kind` | Default executable | Source of the final reply |
| --- | --- | --- |
| `codex` | `codex` | The file written by `codex exec --output-last-message` |
| `claude` | `claude` | The successful Claude Code JSON result |
| `gemini` | `gemini` | The `response` field in Gemini CLI's JSON output |
| `cursor` | `agent` | The successful Cursor Agent print-mode JSON result |
| `grok` | `grok` | The terminal `result` in Grok Build's `streaming-messages-json` output |
| `antigravity` | `agy` | The `response` field of a successful one-shot JSON turn |

`executable` overrides the default with a command on PATH or an absolute path. `timeout_seconds` defaults to 900. Set `model` to an identifier supported by the installed CLI and account. A model supplied for an individual invocation overrides this setting.

```toml
[agents.review]
kind = "claude"
timeout_seconds = 300

[agents.local_cursor]
kind = "cursor"
executable = "cursor-agent"
```

The adapter uses headless CLI sessions. A successful reply means the CLI returned a final answer. Check artifacts and test results before making claims about completed work. Background operations that a vendor CLI starts may have a separate lifecycle.

## Custom commands

A custom program can read a UTF-8 prompt on standard input and print a JSON object on standard output. `result_path` selects the final answer. This example uses Python to echo the input and can be tested without a model account.

```toml
[agents.echo]
kind = "custom"
executable = "python"
args = ["-c", "import sys,json; print(json.dumps({'reply':sys.stdin.buffer.read().decode('utf-8')}))"]
input = "stdin"
output = "json"
result_path = "reply"
```

For commands that require a positional prompt, set `input = "argv"` and put `"{prompt}"` in the argument array exactly once. To select a model, include `"{model}"` as a separate argument and configure or pass its value. Each placeholder becomes one literal argument. For long prompts, prefer standard input to avoid operating-system command-line length limits. `output = "text"` requires a program that writes only its final answer to stdout. Send diagnostics to stderr. A nonzero exit code, malformed result or empty final answer fails the job.

Windows native executables run directly. For supported npm-installed providers, the adapter resolves the installed package's declared entry point and invokes Node directly. A custom script can be launched by specifying its interpreter in `executable` and putting the script path in `args`. Use a Cursor launcher inside a versioned installation directory if you maintain multiple Cursor Agent installations.

## CLI references

- [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/)
- [Claude Code headless mode](https://code.claude.com/docs/en/headless)
- [Gemini CLI headless mode](https://geminicli.com/docs/cli/headless/)
- [Cursor CLI](https://cursor.com/docs/cli/overview)
- [Grok Build headless mode and event formats](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/14-headless-mode.md)
- [Antigravity headless mode](https://antigravity.google/docs/cli/headless/)
