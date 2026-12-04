"""Polling and dispatch. Incoming Feishu text never schedules an agent run."""

import json
from pathlib import Path
import re
import sys
import uuid

from . import store
from .agents import run_agent, AgentError
from .feishu import FeishuError, FeishuSenderUnavailable, FeishuSendRejected
from .notify import deliver, DeliveryError, DeliveryRetryable, DeliveryUncertain


class WindowEnded(Exception):
    pass


def dispatch(db, config, *, since=None, guard=None, event_id=None):
    # Select per channel so a broken recipient cannot starve other destinations.
    for channel, spec in config.channels.items():
        args = [channel, store.now_ms()]
        where = "channel=? AND state='pending' AND retry_ms<=?"
        if event_id is not None:
            where += " AND event=?"
            args.append(event_id)
        if since is not None:
            where += " AND (category<>'feishu_message' OR created_ms>=?)"
            args.append(since)
        rows = db.execute(f"SELECT event,data,destination FROM deliveries WHERE {where} ORDER BY created_ms LIMIT 50",
                          args).fetchall()
        for row in rows:
            key = (row["event"], channel)
            if row["destination"] != store.destination(spec):
                with db:
                    db.execute("UPDATE deliveries SET state='destination_changed' "
                               "WHERE event=? AND channel=? AND state='pending'", key)
                continue
            with db:
                # Reserve before I/O: a crash after remote acceptance must not resend.
                claimed = db.execute("UPDATE deliveries SET state='unknown' WHERE event=? AND channel=? "
                                     "AND state='pending' AND retry_ms<=?", (*key, store.now_ms())).rowcount
                if guard:
                    guard()
            if not claimed:
                continue
            try:
                deliver(spec, json.loads(row["data"]))
                state = "accepted"
            except DeliveryUncertain:
                state = "unknown"
            except DeliveryRetryable:
                state = "pending"
            except DeliveryError:
                state = "failed"
            with db:
                db.execute("UPDATE deliveries SET state=?,retry_ms=? WHERE event=? AND channel=?",
                           (state, store.now_ms() + 60_000 if state == "pending" else 0, *key))
            if state != "accepted":
                print(f"delivery {row['event']} / {channel}: {state}", file=sys.stderr)


def poll(db, config, feishu):
    now = store.now_ms()
    since = store.active_since(db, config, now)
    if since is None:
        return 0
    owner = feishu.owner_id()
    store.bind(db, owner, now)
    since = store.active_since(db, config, store.now_ms())
    if since is None:
        return 0

    def guard():
        if store.active_since(db, config, store.now_ms()) != since:
            raise WindowEnded()

    count = 0
    try:
        try:
            previous = store.control(db)["cursor_ms"]
            start = max(since, previous - 300_000)
            while start < now:
                end = min(now, start + 3_600_000)
                guard()
                items = list(feishu.messages(owner, start, end, guard=guard))
                guard()
                ensure_owner(db, feishu)
                with db:
                    for item in items:
                        if start <= item["created_ms"] <= end:
                            store.record_message(db, config.channels, owner, item)
                    db.execute("UPDATE control SET cursor_ms=MAX(cursor_ms,?) WHERE id=1", (end,))
                    guard()
                count += len(items)
                start = end
        finally:
            # Already queued events can still go out if only the search failed.
            guard()
            ensure_owner(db, feishu)
            dispatch(db, config, since=since, guard=guard)
    except WindowEnded:
        pass
    return count


def ensure_owner(db, feishu):
    if store.control(db)["owner"] != feishu.owner_id():
        raise ValueError("The logged-in Feishu account does not match these tasks.")


def run(db, config, feishu, task, agent_name, instruction, project=None, model=None, new_attempt=False):
    task = store.message(db, task)["task"]
    ensure_owner(db, feishu)
    if agent_name not in config.agents:
        raise ValueError(f"Unknown agent: {agent_name}")
    if not instruction.strip():
        raise ValueError("An operator instruction is required.")
    cwd = Path(project).expanduser().resolve() if project else config.state_dir / "work" / task
    if project and not cwd.is_dir():
        raise ValueError("Project directory does not exist.")
    cwd.mkdir(parents=True, exist_ok=True)
    key, fresh = store.reserve(db, task, "run", agent_name, str(cwd), model, instruction,
                               str(uuid.uuid4()) if new_attempt else "")
    if not fresh:
        return store.operation(db, key)
    try:
        private_env = {spec[field] for spec in config.channels.values()
                       for field in ("url_env", "bearer_env", "password_env") if spec.get(field)}
        result = run_agent(config.agents[agent_name], instruction, cwd, model=model, exclude_env=private_env)
        state = "responded"
    except Exception as exc:
        # Agent stderr may contain local paths or credentials. Keep full logs with the agent.
        state, result = "failed", f"Agent run failed ({type(exc).__name__}). Check the local agent login and configuration."
        if isinstance(exc, (ValueError, AgentError)):
            print(str(exc), file=sys.stderr)
    with db:
        db.execute("UPDATE operations SET state=?,result=? WHERE id=?", (state, result, key))
        store.enqueue(db, config.channels, dict(event_type="task_result", event_id=key, operation_id=key,
                      task_id=task, state=state, summary=result[:2400]), store.now_ms())
    dispatch(db, config, event_id=key)
    return store.operation(db, key)


def send(db, feishu, task, target, text, confirm, *, bot_chats=None):
    message = store.message(db, task)
    address = message["chat"] if target == "original" else target
    if not re.fullmatch(r"(?:oc|ou)_[A-Za-z0-9_-]+", address) or not text.strip():
        raise ValueError("A unique Feishu chat/user ID and non-empty text are required.")
    bot_app_id = (bot_chats or {}).get(address)
    if not confirm:
        preview = dict(state="preview", task=message["task"], to=address, text=text,
                       identity="bot" if bot_app_id else "user")
        if bot_app_id:
            preview["bot_app_id"] = bot_app_id
        return preview
    ensure_owner(db, feishu)
    key, fresh = store.reserve_send(db, message["task"], address, text, bot_app_id)
    if fresh:
        try:
            if bot_app_id:
                receipt = feishu.send_text(address, text, key, bot_app_id=bot_app_id)
            else:
                receipt = feishu.send_text(address, text, key)
            state = "sent"
        except FeishuSenderUnavailable as exc:
            state, receipt = "not_sent", str(exc)
        except FeishuSendRejected as exc:
            state, receipt = "rejected", str(exc)
        except FeishuError as exc:
            state, receipt = "unknown", str(exc)
        except Exception:
            state, receipt = "unknown", "No verified Feishu receipt. Inspect the destination chat before retrying."
        with db:
            db.execute("UPDATE operations SET state=?,result=? WHERE id=?", (state, receipt, key))
    return store.operation(db, key)
