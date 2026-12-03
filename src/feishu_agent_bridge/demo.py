"""An isolated demo: mock Feishu, real local subprocess, console notifications."""

from datetime import timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from .config import Config
from . import service, store


class DemoFeishu:
    def owner_id(self):
        return "ou_demo_owner"

    def messages(self, owner, start_ms, end_ms, guard):
        guard()
        yield dict(message_id="om_demo_incoming", chat_id="oc_demo_chat", sender_id="ou_demo_sender",
                   sender_name="Demo", chat_name="", kind="dm", created_ms=end_ms, preview="你好")

    def send_text(self, recipient, text, idempotency_key):
        return "om_demo_receipt"


def run_demo():
    with TemporaryDirectory(prefix="feishu-bridge-demo-") as tmp:
        root = Path(tmp)
        script = root / "example_agent.py"
        script.write_text("import sys\nprompt = sys.stdin.buffer.read().decode('utf-8')\n"
                          "sys.stdout.buffer.write(('Demo reply: ' + prompt).encode('utf-8'))\n", encoding="utf-8")
        spec = dict(kind="custom", executable=sys.executable, args=[str(script)], input="stdin", output="text")
        config = Config(root / "state", "example", "unused", 60, 0, 1440, timezone.utc,
                        {"example": spec}, {"terminal": {"kind": "console"}})
        source = DemoFeishu()
        with store.open_store(config.state_dir) as db:
            store.bind(db, source.owner_id(), store.now_ms() - 2000)
            service.poll(db, config, source)
            task = db.execute("SELECT task FROM messages").fetchone()[0]
            result = service.run(db, config, source, task, "example", "hello")
            if result["state"] != "responded":
                raise ValueError("Local demo agent failed.")
            preview = service.send(db, None, task, "original", result["result"], False)
            sent = service.send(db, source, task, "original", result["result"], True)
            print(f"Simulated Feishu DM: {task}\nReal custom CLI response: {preview['text']}\n"
                  f"Simulated confirmed reply: {sent['result']}\nNo network calls or real messages.")
    return 0
