"""Command line for a single operator. Use --config before the subcommand."""

import argparse
from importlib.resources import files
import json
from pathlib import Path
import sqlite3
import sys
import time

from . import service, store
from .config import load
from .feishu import FeishuCLI, FeishuError


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def instructions(value):
    if value is not None:
        return value
    if sys.stdin.isatty():
        raise ValueError("Supply --instruction or pipe a UTF-8 instruction on stdin.")
    return sys.stdin.buffer.read().decode("utf-8")


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--config", type=Path, default=Path("bridge.toml"))
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create an editable configuration in the chosen location")
    sub.add_parser("demo", help="Run an isolated example with no account or network")
    sub.add_parser("doctor", help="Check configuration and the signed-in Feishu identity")
    watcher = sub.add_parser("watch", help="Poll Feishu and deliver notifications")
    watcher.add_argument("--once", action="store_true")
    sub.add_parser("on", help="Enable scheduled polling; new messages only")
    sub.add_parser("off", help="Pause polling")
    sub.add_parser("control", help="Open the optional local polling switch (Tk)")
    listing = sub.add_parser("list", help="List the latest local task IDs")
    listing.add_argument("--limit", type=int, choices=range(1, 101), metavar="1..100", default=10)
    status = sub.add_parser("status", help="Show policy and deliveries, or one task and its operations")
    status.add_argument("task", nargs="?")
    run = sub.add_parser("run", help="Run the operator's instruction using one configured agent")
    run.add_argument("task")
    run.add_argument("--agent")
    run.add_argument("--project")
    run.add_argument("--instruction")
    run.add_argument("--model")
    run.add_argument("--new-attempt", action="store_true", help="Explicitly start a new run for identical input")
    send = sub.add_parser("send", help="Preview a Feishu message; add --confirm to send")
    send.add_argument("task")
    send.add_argument("--to", required=True, help="original, ou_ user ID or oc_ chat ID")
    body = send.add_mutually_exclusive_group(required=True)
    body.add_argument("--text", help="Exact text approved by the operator")
    body.add_argument("--result", help="Use the full successful agent result with this operation ID")
    send.add_argument("--confirm", action="store_true")
    return root


def switch_window(db, config):
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("Feishu Agent Bridge")
    enabled, label = tk.BooleanVar(root), tk.StringVar(root)
    panel = ttk.Frame(root, padding=18)
    panel.grid()
    ttk.Checkbutton(panel, text="启用轮询 / Enable polling", variable=enabled,
                    command=lambda: store.set_enabled(db, enabled.get())).grid(sticky="w")
    ttk.Label(panel, textvariable=label).grid(sticky="w", pady=6)
    def refresh():
        on = bool(store.control(db)["enabled"])
        enabled.set(on)
        inside = config.window_start(store.now_ms()) is not None
        label.set("已手动暂停" if not on else ("时段内 · 允许轮询" if inside else "时段外 · 等待开启"))
        root.after(1000, refresh)
    refresh()
    root.mainloop()


def watch_loop(db, config, once):
    def token():
        return store.active_since(db, config, store.now_ms())
    while True:
        window = token()
        if window is not None:
            try:
                service.poll(db, config, FeishuCLI(config.lark_cli))
            except (OSError, FeishuError, ValueError) as exc:
                if once:
                    raise
                print(str(exc), file=sys.stderr, flush=True)
        if once:
            return
        deadline = time.monotonic() + config.interval
        while (remaining := deadline - time.monotonic()) > 0 and token() == window:
            time.sleep(min(1, remaining))


def command(args):
    path = args.config.expanduser().resolve()
    if args.command == "init":
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as source:
            source.write(files(__package__).joinpath("default.toml").read_text(encoding="utf-8"))
        print(f"Created {path}")
        return 0
    if args.command == "demo":
        from .demo import run_demo
        return run_demo()
    config = load(path)
    with store.open_store(config.state_dir) as db:
        if args.command == "watch":
            watch_loop(db, config, args.once)
        elif args.command in ("on", "off"):
            store.set_enabled(db, args.command == "on")
            show({"enabled": bool(store.control(db)["enabled"])})
        elif args.command == "control":
            switch_window(db, config)
        elif args.command == "list":
            rows = db.execute("SELECT data FROM messages ORDER BY created_ms DESC LIMIT ?", (args.limit,))
            show([json.loads(row[0]) for row in rows])
        elif args.command == "status":
            if args.task:
                task = store.message(db, args.task)
                ops = db.execute("SELECT * FROM operations WHERE task=? ORDER BY created_ms", (task["task"],))
                deliveries = db.execute("SELECT event,channel,state FROM deliveries "
                    "WHERE event=? OR event IN (SELECT id FROM operations WHERE task=?)",
                    (task["task"], task["task"]))
                show(dict(message=json.loads(task["data"]), operations=[dict(r) for r in ops],
                          deliveries=[dict(r) for r in deliveries]))
            else:
                c = store.control(db)
                counts = db.execute("SELECT state,count(*) AS count FROM deliveries GROUP BY state")
                show(dict(enabled=bool(c["enabled"]), within_schedule=config.window_start(store.now_ms()) is not None,
                          account_bound=bool(c["owner"]), last_scanned_ms=c["cursor_ms"],
                          deliveries=[dict(r) for r in counts]))
        elif args.command == "doctor":
            feishu = FeishuCLI(config.lark_cli)
            owner = feishu.owner_id()
            if store.control(db)["owner"] not in (None, owner):
                raise ValueError("Current Feishu user does not match the bound account.")
            show(dict(feishu_user_ready=True, agents=list(config.agents), channels=list(config.channels)))
        elif args.command == "run":
            result = service.run(db, config, FeishuCLI(config.lark_cli), args.task, args.agent or config.default_agent,
                                 instructions(args.instruction), args.project, args.model, args.new_attempt)
            show(result)
            return 0 if result["state"] == "responded" else 1
        elif args.command == "send":
            text = args.text
            if args.result:
                op = db.execute("SELECT result FROM operations WHERE id=? AND task=? AND action='run' "
                                "AND state='responded'", (args.result, args.task.upper())).fetchone()
                if op is None:
                    raise ValueError("No successful result with this ID for this task.")
                text = op["result"]
            client = FeishuCLI(config.lark_cli) if args.confirm else None
            result = service.send(db, client, args.task, args.to, text, args.confirm,
                                  bot_chats=config.bot_chats)
            show(result)
            return 0 if result["state"] in ("preview", "sent") else 1
    return 0


def main():
    try:
        return command(parser().parse_args())
    except KeyboardInterrupt:
        return 130
    except (ValueError, FeishuError, OSError, sqlite3.Error, ImportError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
