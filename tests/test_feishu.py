"""Offline Feishu CLI fixtures. The account, message and chat identifiers are synthetic."""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from feishu_agent_bridge import feishu
from feishu_agent_bridge.feishu import FeishuCLI, FeishuError


OWNER = "ou_fixture_owner"
BASE = 1_800_000_000_000


def message(mid, sender="ou_fixture_sender", **kwargs):
    return {
        "message_id": "om_" + mid, "chat_id": "oc_fixture_chat",
        "sender": {"id": sender, "name": "Test sender", "sender_type": "user"},
        "content": "Example\n message", "create_time": "2027-01-15 00:00",
        **kwargs,
    }


def page(rows, token=""):
    return {"data": {"messages": rows, "has_more": bool(token), "page_token": token}}


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.cli = FeishuCLI("fixture")
        self.owner_check = patch.object(self.cli, "owner_id", return_value=OWNER)
        self.owner = self.owner_check.start()
        self.addCleanup(self.owner_check.stop)

    def test_search_bounds_filtering_pagination_and_dedup(self):
        direct = message("direct", content="a " * 201)
        mentioned = message("mention", mentions=[{"id": OWNER}])
        mention_all = message("everyone", mentions=[{"id": "all"}])
        bot = message("bot")
        bot["sender"] = {"id": "cli_example", "sender_type": "app"}
        # Both endpoints are inside the same second as an out-of-range fixture.
        times = {"om_direct": BASE + 301, "om_mention": BASE + 999,
                 "om_early": BASE + 300, "om_late": BASE + 1000}
        calls = []

        def fake_call(*args, hint):
            calls.append(args)
            if args[0] == "api":
                self.assertEqual(args[1:3], ("GET", "/open-apis/im/v1/messages/mget"))
                ids = json.loads(args[args.index("--params") + 1])["message_ids"]
                self.assertEqual(len(ids), len(set(ids)))
                return {"items": [{"message_id": mid, "create_time": str(times[mid])} for mid in ids]}
            start = args[args.index("--start") + 1]
            end = args[args.index("--end") + 1]
            self.assertNotIn(".", start + end)
            self.assertEqual(datetime.fromisoformat(start).timestamp(), BASE // 1000)
            self.assertEqual(datetime.fromisoformat(end).timestamp(), BASE // 1000 + 1)
            if "--is-at-me" in args:
                self.assertIn("group", args)
                return page([mentioned, mention_all, message("absent"),
                             message("wrong_type", chat_type="p2p")])
            if "--page-token" in args:
                self.assertEqual(args[-1], "page_2")
                return page([direct, message("late")])
            return page([direct, direct, message("outgoing", OWNER), bot, message("early"),
                         message("recalled", deleted=True)], token="page_2")

        with patch.object(self.cli, "_call", side_effect=fake_call):
            result = list(self.cli.messages(OWNER, BASE + 301, BASE + 999))
        self.assertEqual([r["message_id"] for r in result], ["om_direct", "om_mention"])
        self.assertEqual([r["created_ms"] for r in result], [BASE + 301, BASE + 999])
        self.assertEqual([r["kind"] for r in result], ["dm", "mention"])
        self.assertEqual(len(result[0]["preview"]), 160)
        self.assertEqual(result[1]["preview"], "Example message")
        self.assertEqual(set(result[0]), {
            "message_id", "chat_id", "sender_id", "sender_name", "chat_name", "kind",
            "created_ms", "preview",
        })
        self.assertEqual(sum(1 for args in calls if args[0] == "im"), 3)

    def test_pause_before_raw_lookup_or_next_yield(self):
        active = True

        def guard():
            if not active:
                raise RuntimeError("paused")

        def pause_during_search(*args, hint):
            nonlocal active
            active = False
            return page([message("one")])

        with patch.object(self.cli, "_call", side_effect=pause_during_search) as execute:
            with self.assertRaisesRegex(RuntimeError, "paused"):
                list(self.cli.messages(OWNER, BASE, BASE + 1, guard))
            self.assertEqual(execute.call_count, 1)
        active = True
        raw = {"items": [{"message_id": "om_" + key, "create_time": BASE} for key in ("one", "two")]}
        with patch.object(self.cli, "_call", side_effect=[page([message("one"), message("two")]), raw]) as execute:
            stream = self.cli.messages(OWNER, BASE, BASE + 1, guard)
            self.assertEqual(next(stream)["message_id"], "om_one")
            active = False
            with self.assertRaisesRegex(RuntimeError, "paused"):
                next(stream)
            self.assertEqual(execute.call_count, 2)

    def test_owner_switch_cancels_page_before_yield(self):
        self.owner.side_effect = [OWNER, "ou_different"]
        raw = {"items": [{"message_id": "om_one", "create_time": str(BASE)}]}
        with patch.object(self.cli, "_call", side_effect=[page([message("one")]), raw]):
            with self.assertRaisesRegex(FeishuError, "account changed"):
                list(self.cli.messages(OWNER, BASE, BASE + 1))

    def test_damaged_results_do_not_look_like_an_empty_window(self):
        for replies in (
            [{"data": {"message_ids": ["om_one"]}}],
            [page([message("one")]), {"items": []}],
            [page([], "again"), page([], "again")],
        ):
            with self.subTest(replies=len(replies)), patch.object(self.cli, "_call", side_effect=replies):
                with self.assertRaises(FeishuError):
                    list(self.cli.messages(OWNER, BASE, BASE + 1))

    def test_text_sends_as_user_via_stdin_and_validates_receipt(self):
        text = "@literal\n--option $(example) 中文"
        for recipient, flag in (("oc_example", "--chat-id"), ("ou_example", "--user-id")):
            with self.subTest(flag=flag), patch.object(self.cli, "_call", return_value={"data": {"message_id": "om_sent"}}) as call:
                self.assertEqual(self.cli.send_text(recipient, text, "repeatable-key"), "om_sent")
                args, kwargs = call.call_args
                self.assertIn(flag, args)
                self.assertIn(recipient, args)
                self.assertNotIn(text, args)
                self.assertEqual(json.loads(kwargs["body"]), {"text": text})
                self.assertEqual(args[args.index("--as") + 1], "user")
                self.assertEqual(args[args.index("--idempotency-key") + 1], "repeatable-key")
        with patch.object(self.cli, "_call", return_value={"data": {}}):
            with self.assertRaisesRegex(FeishuError, "unconfirmed"):
                self.cli.send_text("oc_example", text, "repeatable-key")
        with patch.object(self.cli, "_call") as call:
            with self.assertRaises(ValueError):
                self.cli.send_text("oc_bad --recipient", text, "key")
            call.assert_not_called()

    def test_stderr_and_invalid_stdout_are_private(self):
        client = FeishuCLI("fixture")
        with patch.object(feishu, "_binary", return_value=Path("fixture")):
            for code, data in ((1, b"private details"), (0, b"private details"),
                               (0, b'{"ok":false,"error":"private details"}')):
                proc = subprocess.CompletedProcess([], code, stdout=data, stderr=b"private details")
                with self.subTest(code=code), patch.object(subprocess, "run", return_value=proc), self.assertRaises(FeishuError) as exc:
                    client.owner_id()
                self.assertNotIn("private details", str(exc.exception))

    def test_windows_npm_shim_and_unix_executable_resolution(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shim = root / "lark-cli.cmd"
            shim.write_text("echo never run", encoding="utf-8")
            native = root / "node_modules/@larksuite/cli/bin/lark-cli.exe"
            native.parent.mkdir(parents=True)
            native.touch()
            self.assertEqual(feishu._binary(str(shim), windows=True), native.resolve())
            with patch.object(os, "get_exec_path", return_value=[".", str(root)]):
                self.assertEqual(feishu._binary("lark-cli", windows=True), native.resolve())
                binary = root / "lark-cli"
                binary.touch()
                binary.chmod(0o700)
                self.assertEqual(feishu._binary("lark-cli", windows=False), binary.resolve())
            native.unlink()
            with self.assertRaises(FeishuError):
                feishu._binary(str(shim), windows=True)

    def test_cli_authorization_status(self):
        client = FeishuCLI("fixture")
        with patch.object(client, "_call", return_value={"identities": {"user": {"available": True, "openId": OWNER}}}):
            self.assertEqual(client.owner_id(), OWNER)
        with patch.object(client, "_call", return_value={"identities": {"user": {"available": False, "openId": OWNER}}}):
            with self.assertRaisesRegex(FeishuError, "No authorized Feishu user"):
                client.owner_id()
