import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from feishu_agent_bridge import service, store
from feishu_agent_bridge.config import Config
from feishu_agent_bridge.feishu import FeishuError
from feishu_agent_bridge.notify import DeliveryUncertain


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.db = self.enterContext(store.open_store(Path(tmp) / "state"))
        self.zone = timezone(timedelta(hours=8))
        self.cfg = Config(Path(tmp), "assistant", "lark-cli", 60, 600, 1260, self.zone,
                          {"assistant": {"kind": "custom"}}, {"test": {"kind": "console"}})
        self.client = Mock()
        self.client.owner_id.return_value = "ou_owner"
        self.clock = self.enterContext(patch.object(store, "now_ms"))
        self.notify = self.enterContext(patch.object(service, "deliver"))
        self.set_time("09:59:59.999")
        self.inbox = []
        self.client.messages.side_effect = lambda *a, **kw: iter(self.inbox)
        store.bind(self.db, "ou_owner", self.clock.return_value)

    def set_time(self, hms):
        self.clock.return_value = int(datetime.fromisoformat("2026-01-02T"+hms)
                                      .replace(tzinfo=self.zone).timestamp() * 1000)
        return self.clock.return_value

    def incoming(self, mid, stamp):
        self.inbox.append(dict(message_id=mid, chat_id="oc_testchat", sender_id="ou_sender",
                               sender_name="Sample", chat_name="", kind="dm", created_ms=stamp, preview="Hi"))

    def poll(self):
        service.poll(self.db, self.cfg, self.client)

    def test_window_pause_overlap_and_duplicate(self):
        self.poll()
        self.client.owner_id.assert_not_called()
        self.incoming("om_before", self.clock.return_value)
        self.incoming("om_valid", self.set_time("10:00:00.000"))
        self.set_time("10:00:00.050")
        self.poll()
        self.poll()
        self.assertEqual(self.notify.call_count, 1)
        store.set_enabled(self.db, False)
        self.incoming("om_paused", self.set_time("14:00:00.110"))
        self.poll()
        self.set_time("14:00:00.150")
        store.set_enabled(self.db, True)
        self.incoming("om_resumed", self.set_time("14:00:00.180"))
        self.poll()
        self.set_time("21:00:00.000")
        self.poll()
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM messages").fetchone()[0], 2)

    def test_result_is_explicit_and_send_is_idempotent(self):
        self.incoming("om_item", self.set_time("10:30:00.000"))
        self.poll()
        task = self.db.execute("SELECT task FROM messages").fetchone()[0]
        with patch.object(service, "run_agent", return_value="test answer") as agent:
            first = service.run(self.db, self.cfg, self.client, task, "assistant", "operator text")
            second = service.run(self.db, self.cfg, self.client, task, "assistant", "operator text")
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(agent.call_count, 1)
            self.assertEqual(agent.call_args.args[1], "operator text")
        self.assertEqual(service.send(self.db, None, task, "original", first["result"], False)["state"], "preview")
        self.client.send_text.assert_not_called()
        self.client.send_text.return_value = "om_receipt"
        for _ in range(2):
            self.assertEqual(service.send(self.db,self.client,task,"original",first["result"],True)["state"], "sent")
        self.assertEqual(self.client.send_text.call_count, 1)
        self.client.owner_id.return_value = "ou_other"
        with self.assertRaises(ValueError):
            service.send(self.db, self.client, task, "original", "new text", True)

    def test_unknown_delivery_not_replayed(self):
        self.incoming("om_item", self.set_time("10:30:00.000"))
        self.notify.side_effect = DeliveryUncertain("simulated")
        self.poll()
        self.poll()
        self.assertEqual(self.notify.call_count, 1)
        self.assertEqual(self.db.execute("SELECT state FROM deliveries").fetchone()[0], "unknown")

    def test_queued_result_survives_lookup_failure_and_destination_change(self):
        self.set_time("10:30:00.000")
        event = dict(event_type="task_result", event_id="result-1", task_id="F-demo", summary="done")
        with self.db:
            store.enqueue(self.db, self.cfg.channels, event, self.clock.return_value)
        self.client.messages.side_effect = FeishuError("simulated search failure")
        with self.assertRaises(FeishuError):
            self.poll()
        self.assertEqual(self.notify.call_count, 1)
        with self.db:
            store.enqueue(self.db, self.cfg.channels, {**event,"event_id":"result-2"}, self.clock.return_value)
        self.cfg.channels["test"] = {"kind":"webhook","url_env":"EXAMPLE_OTHER_ENDPOINT"}
        service.dispatch(self.db, self.cfg)
        self.assertEqual(self.notify.call_count, 1)
        self.assertEqual(self.db.execute("SELECT state FROM deliveries WHERE event='result-2'").fetchone()[0],
                         "destination_changed")
