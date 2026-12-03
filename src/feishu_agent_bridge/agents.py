"""Local agent CLIs. The bridge consumes the final answer, never a tool transcript."""

import json
import math
import os
from collections.abc import Iterable
from pathlib import Path
import subprocess
import tempfile
import urllib.request


COMMANDS = {
    "codex": "codex", "claude": "claude", "gemini": "gemini", "cursor": "agent",
    "grok": "grok", "antigravity": "agy",
}
NPM_PACKAGES = {
    "codex": "@openai/codex", "claude": "@anthropic-ai/claude-code",
    "gemini": "@google/gemini-cli", "grok": "@xai-official/grok",
}


class AgentError(RuntimeError):
    """The CLI could not return a verified, nonempty final answer."""


def _find(name):
    """Resolve on PATH without Windows' implicit search in the current project."""
    path = Path(name).expanduser()
    if path.is_absolute():
        candidates = [path]
    else:
        if path.parent != Path(".") or path.name != name:
            raise ValueError("Use an executable name on PATH or an absolute path.")
        candidates = [Path(part) / path for part in os.get_exec_path() if Path(part).is_absolute()]
    suffixes = [".exe", ".cmd"] if os.name == "nt" and not path.suffix else [""]
    for base in candidates:
        for suffix in suffixes:
            candidate = Path(str(base) + suffix)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
    raise AgentError(f"Executable not found: {name}")


def _windows_entry(path, kind):
    if path.suffix.lower() == ".exe":
        return [str(path)]
    if path.suffix.lower() != ".cmd":
        raise AgentError("Use a native executable or a supported vendor's Windows launcher.")
    # npm global and project-local .bin layouts. Use the package's actual entry point,
    # bypassing cmd.exe entirely so user data can never become batch syntax.
    package = NPM_PACKAGES.get(kind)
    if package:
        roots = [path.parent / "node_modules" / package]
        if path.parent.name == ".bin":
            roots.append(path.parent.parent / package)
        for root in roots:
            manifest = root / "package.json"
            if not manifest.is_file():
                continue
            data = json.loads(manifest.read_text(encoding="utf-8"))
            entry = data.get("bin")
            if isinstance(entry, dict):
                entry = entry.get(COMMANDS[kind])
            if data.get("name") != package or not isinstance(entry, str):
                continue
            target = (root / entry).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file():
                continue
            if target.suffix.lower() == ".exe":
                return [str(target)]
            if target.suffix.lower() in ("", ".js", ".cjs", ".mjs"):
                node = path.with_name("node.exe")
                return [str(node if node.is_file() else _find("node")), str(target)]
    if kind == "cursor":
        # Cursor's Windows installer ships Node beside each version's index.js.
        # Prefer the exact version named by a supplied in-version launcher.
        folders = [path.parent]
        for versions in (path.parent / "versions", Path.home() / ".local/share/cursor-agent/versions"):
            if versions.is_dir():
                folders.extend(sorted(versions.iterdir(), key=lambda p: p.name, reverse=True))
        for folder in folders:
            node, script = folder / "node.exe", folder / "index.js"
            manifest = folder / "package.json"
            if (node.is_file() and script.is_file() and manifest.is_file()
                    and json.loads(manifest.read_text(encoding="utf-8")).get("name")
                    == "@anysphere/agent-cli-runtime"):
                return [str(node), str(script)]
    raise AgentError("Unrecognized Windows launcher. Configure the native executable or interpreter.")


def _custom_args(spec, prompt, model):
    args = spec.get("args", [])
    input_mode = spec.get("input", "stdin")
    if not isinstance(args, list) or not all(isinstance(arg, str) and "\0" not in arg for arg in args):
        raise ValueError("Custom args must be a list of literal arguments.")
    if input_mode not in ("stdin", "argv") or args.count("{prompt}") != int(input_mode == "argv"):
        raise ValueError("Custom argv input requires one {prompt} argument; stdin requires none.")
    if ("{model}" in args) != (model is not None):
        raise ValueError("Custom model selection requires a model and a {model} argument.")
    output = spec.get("output", "text")
    if output not in ("text", "json"):
        raise ValueError("Custom output must be text or json.")
    if output == "json":
        path = spec.get("result_path")
        if not isinstance(path, str) or not all(path.split(".")):
            raise ValueError("Custom JSON output requires result_path, e.g. answer.text.")
    values = {"{prompt}": prompt, "{model}": model}
    return [values.get(arg, arg) for arg in args], prompt if input_mode == "stdin" else ""


def _arguments(spec, kind, prompt, model, scratch):
    model_args = ["--model", model] if model is not None else []
    if kind == "codex":
        return ["exec", *model_args, "--skip-git-repo-check", "--output-last-message",
                str(scratch / "answer"), "-"], prompt
    if kind == "claude":
        return ["--print", "--output-format", "json", *model_args], prompt
    if kind == "gemini":
        # With piped stdin and no TTY, Gemini CLI enters headless mode.
        return ["--output-format", "json", *model_args], prompt
    if kind == "cursor":
        return ["--print", "--output-format", "json", *model_args, "--", prompt], ""
    if kind == "grok":
        request = scratch / "prompt.txt"
        request.write_text(prompt, encoding="utf-8")
        return ["--output-format", "streaming-messages-json", *model_args, "--prompt-file", str(request)], ""
    if kind == "antigravity":
        return [*model_args, "--output-format", "json", "-p", prompt], ""
    return _custom_args(spec, prompt, model)


def _message_result(record):
    if (record.get("type") != "result" or record.get("subtype") != "success"
            or record.get("is_error") is not False
            or record.get("stop_reason") not in (None, "end_turn", "stop", "stop_sequence")):
        raise AgentError("The agent did not complete the turn successfully.")
    return record.get("result")


def _answer(spec, kind, scratch):
    if kind == "codex":
        answer_file = scratch / "answer"
        if not answer_file.is_file():
            raise AgentError("Codex did not write a final message.")
        return answer_file.read_text(encoding="utf-8")
    with (scratch / "stdout").open(encoding="utf-8-sig") as stream:
        if kind == "custom" and spec.get("output", "text") == "text":
            return stream.read()
        if kind == "grok":
            final = None
            for line in stream:
                if not line.strip():
                    continue
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise AgentError("Malformed agent event.")
                tag = frame.get("type")
                if tag == "error":
                    raise AgentError("The agent reported an error.")
                if tag == "result":
                    if final is not None:
                        raise AgentError("Expected one final result for a single prompt.")
                    final = frame
            if final is None:
                raise AgentError("No terminal result received.")
            return _message_result(final)
        record = json.load(stream)
    if not isinstance(record, dict) or record.get("error"):
        raise AgentError("The agent did not return a successful result.")
    if kind in ("claude", "cursor"):
        return _message_result(record)
    if kind == "gemini":
        return record.get("response")
    if kind == "antigravity":
        if record.get("status") != "SUCCESS":
            raise AgentError("Antigravity did not finish successfully.")
        return record.get("response")
    for key in spec["result_path"].split("."):
        if not isinstance(record, dict) or key not in record:
            raise AgentError("The configured result_path is missing from the agent response.")
        record = record[key]
    return record


def run_agent(spec: dict, prompt: str, cwd: Path, *, model: str | None = None,
              exclude_env: Iterable[str] = ()) -> str:
    """Run one headless turn in cwd and return its final user-facing text."""
    kind = spec.get("kind")
    if kind not in (*COMMANDS, "custom"):
        raise ValueError("Unsupported agent kind.")
    if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt:
        raise ValueError("A nonempty text prompt is required.")
    cwd = Path(cwd).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("Agent cwd must be a directory.")
    executable = spec.get("executable", COMMANDS.get(kind))
    if not isinstance(executable, str) or not executable or "\0" in executable:
        raise ValueError("A valid executable is required.")
    model = spec.get("model") if model is None else model
    if model is not None and (not isinstance(model, str) or not model.strip() or "\0" in model or model.startswith("-")):
        raise ValueError("Invalid model identifier.")
    timeout = spec.get("timeout_seconds", 900)
    if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_seconds must be positive and finite.")
    program = _find(executable)
    entry = _windows_entry(program, kind) if os.name == "nt" else [str(program)]
    env = os.environ.copy()
    if os.name == "nt":
        for scheme, proxy in urllib.request.getproxies().items():
            if scheme in ("http", "https", "no"):
                env.setdefault(scheme.upper() + "_PROXY", proxy)
    if isinstance(exclude_env, str):
        raise ValueError("exclude_env must be a collection of environment variable names.")
    excluded = {name.upper() if os.name == "nt" else name for name in exclude_env}
    env = {key: value for key, value in env.items()
           if (key.upper() if os.name == "nt" else key) not in excluded}
    with tempfile.TemporaryDirectory(prefix="feishu-agent-") as directory:
        scratch = Path(directory)
        args, stdin = _arguments(spec, kind, prompt, model, scratch)
        try:
            with (scratch / "stdout").open("wb") as out:
                process = subprocess.run([*entry, *args], cwd=cwd, input=stdin.encode("utf-8"),
                                         stdout=out, stderr=subprocess.DEVNULL, timeout=timeout,
                                         shell=False, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise AgentError(f"{kind} timed out after {timeout} seconds.") from None
        except OSError as error:
            raise AgentError(f"Could not launch {kind} ({type(error).__name__}).") from None
        if process.returncode:
            raise AgentError(f"{kind} exited with status {process.returncode}.")
        try:
            answer = _answer(spec, kind, scratch)
        except (UnicodeError, json.JSONDecodeError):
            raise AgentError(f"{kind} returned malformed output.") from None
        if not isinstance(answer, str) or not answer.strip():
            raise AgentError(f"{kind} did not return final answer text.")
        return answer.strip()
