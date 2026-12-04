"""Local state, shared by the watcher and the operator's CLI."""

from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import time


def now_ms():
    return time.time_ns() // 1_000_000


def event_key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:32]


@contextmanager
def open_store(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "state.sqlite3"
    db = sqlite3.connect(path, timeout=15)
    try:
        if os.name != "nt":
            path.chmod(0o600)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS control (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
                resumed_ms INTEGER NOT NULL, owner TEXT, cursor_ms INTEGER
            );
            INSERT OR IGNORE INTO control VALUES (1,1,0,NULL,NULL);
            CREATE TABLE IF NOT EXISTS messages (
                task TEXT PRIMARY KEY, message TEXT UNIQUE NOT NULL, chat TEXT NOT NULL,
                created_ms INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                event TEXT NOT NULL, channel TEXT NOT NULL, created_ms INTEGER NOT NULL,
                category TEXT NOT NULL, data TEXT NOT NULL, destination TEXT NOT NULL, state TEXT NOT NULL,
                retry_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(event,channel)
            );
            CREATE INDEX IF NOT EXISTS pending_deliveries ON deliveries(state,retry_ms,created_ms);
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, task TEXT NOT NULL, action TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT NOT NULL, created_ms INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bot_sends (
                intent TEXT NOT NULL, operation_id TEXT NOT NULL, app_id TEXT NOT NULL,
                PRIMARY KEY(intent, operation_id)
            );
        """)
        yield db
    finally:
        db.close()


def control(db):
    return db.execute("SELECT * FROM control WHERE id=1").fetchone()


def set_enabled(db, enabled):
    with db:
        db.execute("UPDATE control SET enabled=?, resumed_ms=? WHERE id=1 AND enabled<>?",
                   (enabled, now_ms(), enabled))


def active_since(db, config, at):
    row = control(db)
    start = config.window_start(at)
    return max(start, row["resumed_ms"]) if row["enabled"] and start is not None else None


def bind(db, owner, at):
    with db:
        db.execute("UPDATE control SET owner=?,cursor_ms=?,resumed_ms=MAX(resumed_ms,?) "
                   "WHERE id=1 AND owner IS NULL", (owner, at, at))
        if control(db)["owner"] != owner:
            raise ValueError("Feishu user changed. Use the original account or a separate state_dir.")


def message(db, task):
    row = db.execute("SELECT * FROM messages WHERE task=?", (task.upper(),)).fetchone()
    if row is None:
        raise ValueError("Unknown task ID. Use the list command to inspect this state directory.")
    return row


def destination(spec):
    # Changing recipients must not redirect old queued messages. Token/password
    # rotation for the same endpoint can safely keep its pending notifications.
    url = os.environ.get(spec["url_env"]) if spec.get("url_env") else None
    return event_key(sorted(spec.items()), url)


def enqueue(db, channels, event, when):
    data = json.dumps(event, ensure_ascii=False)
    db.executemany("INSERT OR IGNORE INTO deliveries(event,channel,created_ms,category,data,destination,state) "
                   "VALUES (?,?,?,?,?,?,'pending')",
                   [(event["event_id"], name, when, event["event_type"], data, destination(spec))
                    for name, spec in channels.items()])


def record_message(db, channels, owner, item):
    task = "F-" + event_key(owner, item["message_id"])[:16].upper()
    public = {key: item[key] for key in ("kind", "sender_name", "chat_name", "created_ms", "preview")}
    public.update(event_id=task, task_id=task, event_type="feishu_message")
    insert = db.execute("INSERT INTO messages VALUES (?,?,?,?,?) ON CONFLICT(message) DO NOTHING",
                        (task, item["message_id"], item["chat_id"], item["created_ms"],
                         json.dumps(public, ensure_ascii=False)))
    if insert.rowcount:
        enqueue(db, channels, public, item["created_ms"])


def reserve(db, task, action, *parts):
    key = event_key(task, action, *parts)
    with db:
        state = "unknown" if action == "send" else "started"
        created = db.execute("INSERT OR IGNORE INTO operations VALUES (?,?,?,?,'',?)",
                             (key, task, action, state, now_ms())).rowcount
    return key, bool(created)


def operation(db, key):
    return dict(db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone())


def reserve_send(db, task, address, text, bot_app_id):
    # The legacy user operation ID is also the stable identity of this exact draft.
    intent = event_key(task, "send", address, text)
    key = event_key(intent, "bot", bot_app_id) if bot_app_id else intent
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("""
            SELECT id FROM operations WHERE id IN (
                SELECT ? UNION ALL SELECT operation_id FROM bot_sends WHERE intent=?
            ) AND state NOT IN ('rejected', 'not_sent') LIMIT 1
        """, (intent, intent)).fetchone()
        if previous:
            return previous["id"], False
        # Re-confirming after a local preflight failure is safe. A confirmed
        # server rejection can be retried under a newly selected identity.
        claimed = db.execute("""
            INSERT INTO operations (id,task,action,state,result,created_ms)
            VALUES (?,?,'send','unknown','',?)
            ON CONFLICT(id) DO UPDATE SET state='unknown',result=''
            WHERE operations.state='not_sent'
        """, (key, task, now_ms())).rowcount
        if claimed and bot_app_id:
            db.execute("INSERT OR IGNORE INTO bot_sends VALUES (?,?,?)", (intent, key, bot_app_id))
    return key, bool(claimed)
