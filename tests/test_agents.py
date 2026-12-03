import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from feishu_agent_bridge import agents


# Use a real child process with the vendor's wire format, without a vendor login.
FIXTURE = '''
import json, pathlib, sys
kind, *args = sys.argv[1:]
mode = pathlib.Path("mode").read_text()
final = "final answer"
decoy = "intermediate tool output"
msg = {"type":"result","subtype":"success","is_error":False,"result":final,"stop_reason":"end_turn"}
if kind == "codex":
    prompt = sys.stdin.read()
    if mode != "missing":
        pathlib.Path(args[args.index("--output-last-message")+1]).write_text(final,encoding="utf-8")
    print(decoy)
elif kind == "claude" or kind == "cursor":
    prompt = sys.stdin.read() if kind == "claude" else args[args.index("--")+1]
    print(json.dumps(dict(msg, is_error=mode == "failed", tool_result=decoy)))
elif kind == "gemini":
    prompt = sys.stdin.read()
    print(json.dumps({"response":final, "stats":{"tools":decoy}, "error":"test" if mode == "failed" else None}))
elif kind == "grok":
    prompt = pathlib.Path(args[args.index("--prompt-file")+1]).read_text(encoding="utf-8")
    print(json.dumps({"type":"assistant","message":{"content":[{"type":"text","text":"progress"}]}}))
    print(json.dumps({"type":"user","message":{"content":[{"type":"tool_result","content":decoy}]}}))
    if mode != "missing":
        print(json.dumps(dict(msg, stop_reason="max_tokens" if mode == "failed" else "end_turn")))
elif kind == "antigravity":
    prompt = args[args.index("-p")+1]
    print(json.dumps({"status":"WAITING" if mode == "failed" else "SUCCESS","response":final,"thought":decoy}))
assert prompt == pathlib.Path("expected").read_text(encoding="utf-8")
assert args[args.index("--model")+1] == "example-model"
if mode == "nonzero":
    sys.exit(3)
'''


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.fixture = self.project / "fake.py"
        self.fixture.write_text(FIXTURE, encoding="utf-8")
        self.prompt = '--leading-option & "%NAME%" $(example)\nnext line'
        (self.project / "expected").write_text(self.prompt, encoding="utf-8")

    def vendor(self, kind, mode):
        (self.project / "mode").write_text(mode)
        real_run = subprocess.run

        def synthetic(argv, **kwargs):
            self.assertFalse(kwargs["shell"])
            return real_run([sys.executable, "-I", str(self.fixture), kind, *argv[1:]], **kwargs)

        with patch.object(agents.subprocess, "run", side_effect=synthetic):
            return agents.run_agent({"kind": kind, "executable": sys.executable}, self.prompt,
                                    self.project, model="example-model")

    def test_all_presets_take_only_the_final_answer(self):
        for kind in agents.COMMANDS:
            with self.subTest(kind=kind):
                self.assertEqual(self.vendor(kind, "success"), "final answer")

    def test_nonzero_rejected_even_with_apparently_successful_output(self):
        for kind in agents.COMMANDS:
            with self.subTest(kind=kind), self.assertRaisesRegex(agents.AgentError, "status 3"):
                self.vendor(kind, "nonzero")

    def test_truncated_and_unsuccessful_turns(self):
        for kind in agents.COMMANDS:
            with self.subTest(kind=kind), self.assertRaises(agents.AgentError):
                self.vendor(kind, "missing" if kind == "codex" else "failed")
        with self.assertRaisesRegex(agents.AgentError, "No terminal"):
            self.vendor("grok", "missing")

    def test_custom_stdin_json_and_argv_text(self):
        program = ("import sys,json; p=sys.stdin.buffer.read().decode(); "
                   "print(json.dumps({'answer': {'text':p}, 'tool':'ignored'}))")
        custom = dict(kind="custom", executable=sys.executable, args=["-c", program],
                      input="stdin", output="json", result_path="answer.text")
        self.assertEqual(agents.run_agent(custom, self.prompt, self.project), self.prompt)
        custom.update(input="argv", output="text",
                      args=["-c", "import sys; print(sys.argv[1])", "{prompt}"])
        self.assertEqual(agents.run_agent(custom, self.prompt, self.project), self.prompt)

    def test_custom_invalid_result_and_timeout(self):
        custom = dict(kind="custom", executable=sys.executable, args=["-c", "print('not JSON')"],
                      output="json", result_path="answer")
        with self.assertRaisesRegex(agents.AgentError, "malformed"):
            agents.run_agent(custom, "demo", self.project)
        custom.update(output="text", args=["-c", "import time; time.sleep(3)"], timeout_seconds=.05)
        with self.assertRaisesRegex(agents.AgentError, "timed out"):
            agents.run_agent(custom, "demo", self.project)

    def test_notification_credentials_do_not_reach_child(self):
        custom = dict(kind="custom", executable=sys.executable, args=[
            "-c", "import os; print('absent' if 'MOCK_CHANNEL_SECRET' not in os.environ else 'present')"])
        name = "mock_channel_secret" if os.name == "nt" else "MOCK_CHANNEL_SECRET"
        with patch.dict(os.environ, MOCK_CHANNEL_SECRET="synthetic"):
            self.assertEqual(agents.run_agent(custom, "demo", self.project, exclude_env=[name]), "absent")

    def test_windows_npm_shim_is_never_interpreted_as_batch(self):
        shim = self.project / "gemini.cmd"
        package = self.project / "node_modules/@google/gemini-cli"
        package.mkdir(parents=True)
        entry = package / "index.js"
        entry.touch()
        (package / "package.json").write_text(json.dumps(
            {"name": "@google/gemini-cli", "bin": {"gemini": "./index.js"}}))
        shim.write_text("must not run")
        node = self.project / "node.exe"
        node.touch()
        self.assertEqual(agents._windows_entry(shim, "gemini"), [str(node), str(entry)])
        with self.assertRaises(agents.AgentError):
            agents._windows_entry(shim, "custom")

    def test_windows_npm_bin_cannot_escape_package(self):
        pkg = self.project / "node_modules/@google/gemini-cli"
        pkg.mkdir(parents=True)
        (self.project / "outside.exe").touch()
        (pkg / "package.json").write_text(json.dumps(
            {"name": "@google/gemini-cli", "bin": {"gemini": "../../../outside.exe"}}))
        with self.assertRaises(agents.AgentError):
            agents._windows_entry(self.project / "gemini.cmd", "gemini")
