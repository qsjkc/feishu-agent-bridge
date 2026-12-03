import contextlib
from email import policy
from email.parser import BytesParser
import io
import json
import os
import smtplib
import socket
import ssl
import traceback
import unittest
from unittest.mock import patch
from urllib import error

from feishu_agent_bridge import notify


INCOMING = {
    "event_type": "feishu_message", "event_id": "message-123", "kind": "mention",
    "task_id": "F-123", "sender_name": "Fixture sender", "chat_name": "Fixture chat",
    "preview": "合成预览", "raw_message": "PRIVATE RAW CONTENT", "owner_id": "PRIVATE ID",
}
RESULT = {
    "event_type": "task_result", "event_id": "result-100", "task_id": "F-123",
    "state": "completed", "summary": "合成结果", "operation_id": "op-100", "preview": "unused",
}
WEB = {"kind": "webhook", "url_env": "TEST_WEBHOOK", "bearer_env": "TEST_BEARER"}
MAIL = {
    "kind": "smtp", "host": "smtp.example.org", "tls": "ssl", "sender": "sender@example.org",
    "recipient": "recipient@example.org", "password_env": "TEST_PASSWORD",
}


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.enter = contextlib.ExitStack()
        self.addCleanup(self.enter.close)
        self.enter.enter_context(patch.dict(os.environ, {
            "TEST_WEBHOOK": "https://webhooks.example.org/routine/example-only",
            "TEST_BEARER": "example-only", "TEST_PASSWORD": "fixture-only password",
        }))
        self.opener = self.enter.enter_context(patch.object(notify.request, "build_opener"))
        self.transport = self.opener.return_value.open
        self.transport.return_value.__enter__.return_value.status = 202
        self.implicit = self.enter.enter_context(patch.object(smtplib, "SMTP_SSL"))
        self.explicit = self.enter.enter_context(patch.object(smtplib, "SMTP"))
        for factory in (self.implicit, self.explicit):
            smtp = factory.return_value
            smtp.mail.return_value = (250, b"ok")
            smtp.rcpt.return_value = (250, b"ok")
            smtp.data.return_value = (250, b"queued")

    def test_console_is_minimal_for_both_event_types(self):
        for event, kind in [(INCOMING, "mention"), (RESULT, "task_result")]:
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                notify.deliver({"kind": "console"}, event)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(json.loads(stderr.getvalue()), {"kind": kind, "task_id": "F-123"})

    def test_webhook_forwards_only_documented_fields(self):
        for event, expected in [(INCOMING, {"sender_name", "chat_name", "preview"}),
                                (RESULT, {"state", "summary", "operation_id"})]:
            notify.deliver(WEB, event)
            req = self.transport.call_args.args[0]
            actual = json.loads(req.data)
            self.assertEqual(set(actual), {"event_type", "event_id", "task_id", "kind"} | expected)
            self.assertEqual(req.method, "POST")
            self.assertEqual(req.get_header("Idempotency-key"), event["event_id"])
            self.assertEqual(req.unredirected_hdrs["Authorization"], "Bearer example-only")
            self.assertIsInstance(self.opener.call_args.args[0], notify._NoRedirect)
            self.assertIsNone(self.opener.call_args.args[0].redirect_request(req, None, 307, "", {}, "unused"))
        notify.deliver({"kind": "webhook", "url_env": "TEST_WEBHOOK"}, INCOMING)
        self.assertIsNone(self.transport.call_args.args[0].get_header("Authorization"))

    def test_http_failure_classification_and_redaction(self):
        for status, expected in [(302, notify.DeliveryError), (401, notify.DeliveryError),
                                 (429, notify.DeliveryRetryable), (503, notify.DeliveryRetryable)]:
            self.transport.side_effect = error.HTTPError(os.environ["TEST_WEBHOOK"], status,
                                                         "PRIVATE BODY", {}, io.BytesIO())
            with self.assertRaises(expected) as ctx:
                notify.deliver(WEB, RESULT)
            self.assertIs(type(ctx.exception), expected)
            self.assertNotIn("PRIVATE", str(ctx.exception))
            self.assertNotIn(os.environ["TEST_WEBHOOK"], str(ctx.exception))
        for cause, expected in [(socket.gaierror("private"), notify.DeliveryRetryable),
                                (TimeoutError("private"), notify.DeliveryUncertain),
                                (ssl.SSLCertVerificationError("private"), notify.DeliveryError)]:
            self.transport.side_effect = error.URLError(cause)
            with self.assertRaises(expected) as ctx:
                notify.deliver(WEB, RESULT)
            self.assertIs(type(ctx.exception), expected)
            self.assertNotIn("private", str(ctx.exception))

    def test_url_and_header_validation_precedes_network(self):
        for url in ["http://example.org/secret", "https://name:password@example.org",
                    "https://example.org/hook#private", "https://example.org/\r\nX: injected"]:
            with patch.dict(os.environ, TEST_WEBHOOK=url), self.assertRaises(notify.DeliveryError):
                notify.deliver(WEB, INCOMING)
        with patch.dict(os.environ, TEST_BEARER="secret\r\nX: value"), self.assertRaises(notify.DeliveryError):
            notify.deliver(WEB, INCOMING)
        self.transport.assert_not_called()

    def test_smtp_envelope_tls_and_data_minimization(self):
        for tls, event, factory in [("ssl", INCOMING, self.implicit), ("starttls", RESULT, self.explicit)]:
            notify.deliver(dict(MAIL, tls=tls), event)
            smtp = factory.return_value
            if tls == "starttls":
                calls = [call[0] for call in smtp.method_calls]
                self.assertLess(calls.index("starttls"), calls.index("login"))
                context = smtp.starttls.call_args.kwargs["context"]
            else:
                context = factory.call_args.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(factory.call_args.args, ("smtp.example.org", 465 if tls == "ssl" else 587))
            smtp.login.assert_called_once_with(MAIL["sender"], os.environ["TEST_PASSWORD"])
            smtp.rcpt.assert_called_once_with(MAIL["recipient"])
            msg = BytesParser(policy=policy.default).parsebytes(smtp.data.call_args.args[0])
            self.assertEqual(msg["To"], MAIL["recipient"])
            self.assertEqual(msg.get_body().get_content().splitlines(), [event.get("kind", "task_result"), "F-123"])
            self.assertEqual(msg["Subject"], event.get("kind", "task_result") + " · F-123")

    def test_smtp_errors_before_and_after_data(self):
        smtp = self.implicit.return_value
        smtp.login.side_effect = TimeoutError("PRIVATE")
        with self.assertRaises(notify.DeliveryRetryable):
            notify.deliver(MAIL, RESULT)
        smtp.data.assert_not_called()
        smtp.login.side_effect = None
        smtp.data.side_effect = TimeoutError("PRIVATE")
        with self.assertRaises(notify.DeliveryUncertain) as ctx:
            notify.deliver(MAIL, RESULT)
        self.assertNotIn("PRIVATE", str(ctx.exception))
        smtp.data.side_effect = [smtplib.SMTPDataError(451, b"PRIVATE"), (550, b"PRIVATE")]
        with self.assertRaises(notify.DeliveryRetryable):
            notify.deliver(MAIL, RESULT)
        with self.assertRaises(notify.DeliveryError) as ctx:
            notify.deliver(MAIL, RESULT)
        self.assertIs(type(ctx.exception), notify.DeliveryError)
        self.assertNotIn("PRIVATE", str(ctx.exception))

    def test_tls_failure_never_falls_back_and_auth_errors_are_redacted(self):
        smtp = self.explicit.return_value
        smtp.starttls.side_effect = smtplib.SMTPNotSupportedError("private server response")
        with self.assertRaises(notify.DeliveryError) as ctx:
            notify.deliver(dict(MAIL, tls="starttls"), RESULT)
        self.assertIs(type(ctx.exception), notify.DeliveryError)
        smtp.login.assert_not_called()
        smtp.mail.assert_not_called()
        self.implicit.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private server response")
        try:
            notify.deliver(MAIL, RESULT)
        except notify.DeliveryError as exc:
            self.assertIs(type(exc), notify.DeliveryError)
            trace = "".join(traceback.format_exception(exc))
            self.assertNotIn("private server response", trace)
            self.assertNotIn(os.environ["TEST_PASSWORD"], trace)
        else:
            self.fail("Expected an authentication failure.")

    def test_invalid_smtp_config_and_event_do_not_send(self):
        for patch_spec in [{"tls": "off"}, {"port": True}, {"recipient": "a@example.org,b@example.org"},
                           {"sender": "sender@example.org\r\nBcc: another@example.org"},
                           {"password_env": "MISSING_NOTIFY_TEST_PASSWORD"}]:
            with self.assertRaises(notify.DeliveryError):
                notify.deliver(dict(MAIL, **patch_spec), INCOMING)
        for fields in [{"event_id": "x\r\nInjected"}, {"event_type": "other"}, {"kind": "a\r\nb"}]:
            with self.assertRaises(notify.DeliveryError):
                notify.deliver(MAIL, dict(INCOMING, **fields))
        self.implicit.assert_not_called()
        self.explicit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
