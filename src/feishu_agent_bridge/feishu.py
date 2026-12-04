"""Private-message and mention access through the official Feishu CLI."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path


class FeishuError(RuntimeError):
    """A diagnostic safe for logs, without message content, identifiers or tokens."""


class FeishuSendRejected(FeishuError):
    """Feishu explicitly denied the text-send request with code 230027."""


class FeishuSenderUnavailable(FeishuError):
    """The configured application bot could not be verified before submitting a send."""


_READ_SCOPES = (
    "search:message, im:message.reactions:read, im:message:readonly (or im:message), "
    "im:message.p2p_msg:get_as_user, im:message.group_msg:get_as_user"
)
_SEND_SCOPES = "im:message.send_as_user and im:message"
_TIME_PROJECTION = "{items:[.data.items[] | {message_id,create_time}]}"


def _binary(executable: str, *, windows: bool) -> Path:
    requested = Path(executable).expanduser()
    explicit = requested.is_absolute() or bool(os.path.dirname(executable))
    roots = [requested.parent] if explicit else [
        Path(p) for p in os.get_exec_path() if p and Path(p).is_absolute()
    ]
    name = requested.name
    for root in roots:
        path = root / name
        if not windows:
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
            continue
        native = path if path.suffix else path.with_suffix(".exe")
        if native.suffix.lower() == ".exe" and native.is_file():
            return native.resolve()
        # Never pass arguments through a .cmd/.ps1 shim. The official npm package
        # installs its native executable relative to the shim directory.
        if name.lower() in ("lark-cli", "lark-cli.cmd", "lark-cli.ps1"):
            shims = [path] if path.suffix else [root / "lark-cli.cmd", root / "lark-cli.ps1"]
            bundled = root / "node_modules/@larksuite/cli/bin/lark-cli.exe"
            if any(shim.is_file() for shim in shims) and bundled.is_file():
                return bundled.resolve()
    raise FeishuError("Feishu CLI executable not found. Install the official lark-cli or configure its path.")


def _id(value: object, prefix: str) -> bool:
    return isinstance(value, str) and re.fullmatch(prefix + r"[A-Za-z0-9_-]+", value) is not None


def _check_send_rejection(envelope: object) -> None:
    if not isinstance(envelope, dict) or envelope.get("ok") is not False:
        return
    error = envelope.get("error")
    if not isinstance(error, dict) or type(error.get("code")) is not int or error["code"] != 230027:
        return
    # Use a fixed explanation, never echo stderr, upstream messages, chat IDs or tokens.
    message = error.get("message")
    if isinstance(message, str) and "no permission to operate external chats" in message.lower():
        raise FeishuSendRejected("Feishu rejected the send (230027): no permission to operate external chats.")
    raise FeishuSendRejected("Feishu rejected the send (230027): insufficient permission.")


class FeishuCLI:
    def __init__(self, executable: str = "lark-cli"):
        self.executable = executable

    def _call(self, *args: str, hint: str, body: str | None = None) -> dict:
        binary = _binary(self.executable, windows=os.name == "nt")
        try:
            result = subprocess.run(
                [str(binary), *args], input=body.encode("utf-8") if body is not None else None,
                stdin=subprocess.DEVNULL if body is None else None,
                capture_output=True, timeout=90, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise FeishuError(f"Feishu CLI timed out. {hint}") from None
        except OSError:
            raise FeishuError(f"Feishu CLI could not start. {hint}") from None
        sending = args[:2] == ("im", "+messages-send")
        if result.returncode:
            # CLI errors can include the entire request and app/account information.
            if sending:
                for stream in (result.stderr, result.stdout):
                    output = stream.decode("utf-8-sig", errors="replace").lstrip()
                    # The CLI can print warning lines before its JSON envelope.
                    for start in re.finditer(r"(?m)^\{", output):
                        try:
                            envelope, _ = json.JSONDecoder().raw_decode(output, start.start())
                        except ValueError:
                            continue
                        _check_send_rejection(envelope)
            raise FeishuError(f"Feishu CLI failed (exit {result.returncode}). {hint}")
        try:
            value = json.loads(result.stdout.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            raise FeishuError(f"Feishu CLI returned invalid JSON. {hint}") from None
        if sending:
            _check_send_rejection(value)
        if not isinstance(value, dict) or value.get("ok") is False or value.get("code", 0) != 0:
            raise FeishuError(f"Feishu CLI returned an unsuccessful result. {hint}")
        return value

    def owner_id(self) -> str:
        result = self._call("auth", "status", "--json", hint="Check lark-cli user authorization.")
        identities = result.get("identities")
        user = identities.get("user") if isinstance(identities, dict) else None
        if not isinstance(user, dict) or user.get("available") is not True or not _id(user.get("openId"), "ou_"):
            raise FeishuError("No authorized Feishu user is available. Sign in with lark-cli.")
        return user["openId"]

    def _times(self, ids: list[str]) -> dict[str, int]:
        result = self._call(
            "api", "GET", "/open-apis/im/v1/messages/mget", "--as", "user",
            "--params", json.dumps({"message_ids": ids}), "-q", _TIME_PROJECTION,
            hint=f"Check user message-read scopes: {_READ_SCOPES}.",
        )
        rows = result.get("items")
        if not isinstance(rows, list):
            raise FeishuError("Raw message timestamps were unavailable.")
        times = {
            row["message_id"]: int(row["create_time"]) for row in rows
            if isinstance(row, dict) and _id(row.get("message_id"), "om_")
            and re.fullmatch(r"[0-9]{13}", str(row.get("create_time", "")))
        }
        if any(mid not in times for mid in ids):
            raise FeishuError("Raw message timestamps were incomplete. Retry this window.")
        return times

    def messages(
        self, owner: str, start_ms: int, end_ms: int, guard: Callable[[], None] = lambda: None,
    ) -> Iterator[dict]:
        """Yield distinct inbound messages in the inclusive Unix-millisecond interval."""
        if not _id(owner, "ou_") or type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms <= end_ms:
            raise ValueError("Expected a user open ID and an ordered millisecond interval.")
        # Feishu only accepts whole-second RFC3339 search bounds. The shortcut
        # also rounds displayed creation times to minutes; use mget for exact times.
        start = datetime.fromtimestamp(start_ms // 1000, timezone.utc).isoformat(timespec="seconds")
        end = datetime.fromtimestamp((end_ms + 999) // 1000, timezone.utc).isoformat(timespec="seconds")
        seen: set[str] = set()
        guard()
        if self.owner_id() != owner:
            raise FeishuError("The signed-in Feishu account changed.")
        for kind, chat_type in (("dm", "p2p"), ("mention", "group")):
            args = ["im", "+messages-search", "--as", "user", "--format", "json", "--no-reactions",
                    "--sender-type", "user", "--page-size", "50", "--chat-type", chat_type,
                    "--start", start, "--end", end]
            if kind == "mention":
                args.append("--is-at-me")
            token = ""
            cursors: set[str] = set()
            while True:
                guard()
                result = self._call(*args, *(["--page-token", token] if token else []),
                                    hint=f"Check user message-search scopes: {_READ_SCOPES}.")
                page = result.get("data", result)
                if not isinstance(page, dict) or not isinstance(page.get("messages"), list):
                    raise FeishuError(f"Search returned no message details. Check {_READ_SCOPES}.")
                candidates = []
                for row in page["messages"]:
                    item = _inbound(row, owner, kind, chat_type)
                    if item and item["message_id"] not in seen:
                        candidates.append(item)
                times = {}
                if candidates:
                    guard()
                    times = self._times(list(dict.fromkeys(item["message_id"] for item in candidates)))
                guard()
                if self.owner_id() != owner:
                    raise FeishuError("The signed-in Feishu account changed.")
                for item in candidates:
                    guard()
                    mid = item["message_id"]
                    if mid not in seen and start_ms <= times[mid] <= end_ms:
                        seen.add(mid)
                        yield {**item, "created_ms": times[mid]}
                guard()
                if page.get("has_more") is False:
                    break
                token = page.get("page_token")
                if page.get("has_more") is not True or not isinstance(token, str) or not token or token in cursors:
                    raise FeishuError("Invalid or repeated pagination cursor. Retry this window.")
                cursors.add(token)

    def send_text(self, recipient: str, text: str, idempotency_key: str, *, bot_app_id: str | None = None) -> str:
        """Send literal text to the explicitly selected user or chat; return Feishu's receipt."""
        if not (_id(recipient, "ou_") or _id(recipient, "oc_")):
            raise ValueError("Expected a recipient open ID (ou_) or chat ID (oc_).")
        if not isinstance(text, str) or not text.strip() or not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("Nonempty text and a stable idempotency key are required.")
        identity, scopes = "user", _SEND_SCOPES
        if bot_app_id is not None:
            if not _id(recipient, "oc_") or not _id(bot_app_id, "cli_"):
                raise ValueError("A bot send requires an explicit group chat ID and a bound Feishu App ID.")
            try:
                auth = self._call("auth", "status", "--json", hint="Check the bound Feishu bot configuration.")
            except FeishuError:
                raise FeishuSenderUnavailable("Send not attempted: could not verify the bound Feishu bot.") from None
            identities = auth.get("identities")
            bot = identities.get("bot") if isinstance(identities, dict) else None
            if auth.get("appId") != bot_app_id or not isinstance(bot, dict) or bot.get("available") is not True:
                raise FeishuSenderUnavailable(
                    "Send not attempted: the bound Feishu bot is unavailable or the App ID changed."
                )
            identity, scopes = "bot", "im:message:send_as_bot"
        flag = "--user-id" if recipient.startswith("ou_") else "--chat-id"
        result = self._call(
            "im", "+messages-send", "--as", identity, flag, recipient, "--msg-type", "text",
            "--content", "-", "--idempotency-key", idempotency_key, "--json",
            body=json.dumps({"text": text}, ensure_ascii=False),
            hint=f"Delivery is unconfirmed. Reuse the same idempotency key and check {scopes}.",
        )
        data = result.get("data", result)
        if not isinstance(data, dict) or not _id(data.get("message_id"), "om_"):
            raise FeishuError("Delivery is unconfirmed: Feishu returned no message ID. Keep the same idempotency key.")
        # Older user-mode CLI receipts may omit identity or chat_id. Bot routes
        # are explicitly bound, so require affirmative evidence for both fields.
        if (identity == "bot" or "identity" in result) and result.get("identity") != identity:
            raise FeishuError("Delivery is unconfirmed: the receipt did not verify the requested sender identity.")
        if flag == "--chat-id" and (identity == "bot" or "chat_id" in data) and data.get("chat_id") != recipient:
            raise FeishuError("Delivery is unconfirmed: the receipt did not verify the requested destination chat.")
        return data["message_id"]


def _inbound(row: dict, owner: str, kind: str, chat_type: str) -> dict | None:
    if not isinstance(row, dict):
        raise FeishuError("Unexpected Feishu message shape.")
    if row.get("deleted") or (row.get("chat_type") and row["chat_type"] != chat_type):
        return None
    sender = row.get("sender")
    if not isinstance(sender, dict):
        raise FeishuError("Message sender metadata was unavailable.")
    if sender.get("sender_type") in {"bot", "app"} or sender.get("id") == owner:
        return None
    if not _id(sender.get("id"), "ou_"):
        raise FeishuError("No user open ID in message sender metadata.")
    if kind == "mention" and not any(
        isinstance(m, dict) and m.get("id") == owner for m in (row.get("mentions") or [])
    ):
        return None
    if not _id(row.get("message_id"), "om_") or not _id(row.get("chat_id"), "oc_"):
        raise FeishuError("Feishu returned incomplete message identifiers.")
    content = row.get("content")
    return {
        "message_id": row["message_id"], "chat_id": row["chat_id"], "sender_id": sender["id"],
        "sender_name": (sender.get("name") or "")[:80], "chat_name": (row.get("chat_name") or "")[:100],
        "kind": kind, "preview": " ".join(content.split())[:160] if isinstance(content, str) else "",
    }
