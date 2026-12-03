"""Send a single bridge event to one configured destination."""

from email.headerregistry import Address
from email.errors import HeaderParseError
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import formatdate
import hashlib
import http.client
import json
import os
import re
import smtplib
import socket
import ssl
import sys
from urllib import error, parse, request


class DeliveryError(Exception):
    """Definite failure that requires a configuration or event change."""


class DeliveryRetryable(DeliveryError):
    """Connection could not be established, or the service requested a retry."""


class DeliveryUncertain(DeliveryError):
    """The service might have accepted the event. Do not automatically resend."""


_EVENT_FIELDS = {
    "feishu_message": ("kind", "sender_name", "chat_name", "preview"),
    "task_result": ("kind", "state", "summary", "operation_id"),
}


def _public_event(event):
    if not isinstance(event, dict):
        raise DeliveryError("Expected a bridge event object.")
    event_type = event.get("event_type")
    if not isinstance(event_type, str) or event_type not in _EVENT_FIELDS:
        raise DeliveryError("Unsupported bridge event type.")
    public = {"event_type": event_type}
    for key in ("event_id", "task_id"):
        value = event.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value):
            raise DeliveryError("Missing or invalid bridge event identifier.")
        public[key] = value
    for key in _EVENT_FIELDS[event_type]:
        if key in event:
            if not isinstance(event[key], str):
                raise DeliveryError("Invalid bridge event field.")
            public[key] = event[key]
    public.setdefault("kind", event_type)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", public["kind"]):
        raise DeliveryError("Invalid notification kind.")
    return public


def _env(spec, field):
    name = spec.get(field)
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name):
        raise DeliveryError(f"Set {field} to an environment variable name.")
    value = os.environ.get(name)
    if not value:
        raise DeliveryError(f"The environment variable specified by {field} is empty.")
    return value


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _webhook(spec, public):
    url = _env(spec, "url_env")
    try:
        endpoint = parse.urlsplit(url)
        valid = (endpoint.scheme == "https" and endpoint.hostname and endpoint.port != 0
                 and endpoint.username is None and endpoint.password is None
                 and not endpoint.fragment and "\\" not in url and re.fullmatch(r"[!-~]+", url))
    except ValueError:
        valid = False
    if not valid:
        raise DeliveryError("The webhook requires an HTTPS URL without embedded credentials or a fragment.")
    req = request.Request(url, data=json.dumps(public).encode("utf-8"),
                          method="POST", headers={"Content-Type": "application/json; charset=utf-8",
                                                  "Idempotency-Key": public["event_id"]})
    if "bearer_env" in spec:
        bearer = _env(spec, "bearer_env")
        token = re.sub(r"^(?:Authorization: *)?Bearer +", "", bearer, flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", token):
            raise DeliveryError("Invalid webhook bearer credential.")
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with request.build_opener(_NoRedirect()).open(req, timeout=20) as response:
            status = response.status
    except error.HTTPError as exc:
        status = exc.code
        exc.close()
    except error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise DeliveryError("Webhook TLS certificate verification failed.") from None
        if isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError)):
            raise DeliveryRetryable("Could not connect to the webhook.") from None
        raise DeliveryUncertain("Webhook acceptance is unknown after a transport failure.") from None
    except (OSError, http.client.HTTPException):
        raise DeliveryUncertain("Webhook acceptance is unknown after a transport failure.") from None
    if 200 <= status < 300:
        return
    if status in (408, 425, 429) or 500 <= status < 600:
        raise DeliveryRetryable(f"Webhook returned HTTP {status}.")
    raise DeliveryError(f"Webhook returned HTTP {status}.")


def _mailbox(value):
    if not isinstance(value, str) or not value.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise DeliveryError("Configure a single ASCII email address for sender and recipient.")
    try:
        addr = Address(addr_spec=value)
        if not addr.domain or not addr.username or addr.addr_spec != value:
            raise ValueError
    except (ValueError, IndexError, HeaderParseError):
        raise DeliveryError("Invalid SMTP sender or recipient address.") from None
    return value


def _smtp_response(code):
    if 400 <= code < 500:
        raise DeliveryRetryable(f"SMTP temporarily refused delivery ({code}).") from None
    if 500 <= code < 600:
        raise DeliveryError(f"SMTP refused delivery ({code}).") from None
    raise DeliveryError("SMTP returned an unexpected response.") from None


def _smtp(spec, public):
    sender, recipient = _mailbox(spec.get("sender")), _mailbox(spec.get("recipient"))
    tls, host = spec.get("tls", "ssl"), spec.get("host")
    if tls not in ("ssl", "starttls"):
        raise DeliveryError("SMTP tls must be ssl or starttls.")
    if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
        raise DeliveryError("Invalid SMTP server hostname.")
    port = spec.get("port", 465 if tls == "ssl" else 587)
    if type(port) is not int or not 1 <= port <= 65535:
        raise DeliveryError("Invalid SMTP port.")
    username = spec.get("username", sender)
    if not isinstance(username, str) or not username:
        raise DeliveryError("Invalid SMTP username.")
    password = _env(spec, "password_env")
    msg = EmailMessage(policy=SMTP_POLICY)
    msg["From"], msg["To"] = sender, recipient
    msg["Date"] = formatdate(localtime=True)
    digest = hashlib.sha256(public["event_id"].encode("ascii")).hexdigest()
    msg["Message-ID"] = f"<feishu-{digest}@{sender.rsplit('@', 1)[1]}>"
    msg["Subject"] = f"{public['kind']} · {public['task_id']}"
    msg.set_content(f"{public['kind']}\n{public['task_id']}")
    body = msg.as_bytes()
    smtp = None
    try:
        context = ssl.create_default_context()
        if tls == "ssl":
            smtp = smtplib.SMTP_SSL(host, port, timeout=20, context=context)
        else:
            smtp = smtplib.SMTP(host, port, timeout=20)
            smtp.starttls(context=context)
        smtp.login(username, password)
        code, _ = smtp.mail(sender)
        if code != 250:
            _smtp_response(code)
        code, _ = smtp.rcpt(recipient)
        if code not in (250, 251, 252):
            _smtp_response(code)
        try:
            code, _ = smtp.data(body)
        except smtplib.SMTPDataError as exc:
            _smtp_response(exc.smtp_code)
        except (OSError, smtplib.SMTPException):
            raise DeliveryUncertain("SMTP acceptance is unknown after DATA.") from None
        if code != 250:
            if 400 <= code < 600:
                _smtp_response(code)
            raise DeliveryUncertain("SMTP returned an unexpected final response after DATA.")
    except ssl.SSLCertVerificationError:
        raise DeliveryError("SMTP TLS certificate verification failed.") from None
    except smtplib.SMTPResponseException as exc:
        _smtp_response(exc.smtp_code)
    except (smtplib.SMTPNotSupportedError, UnicodeError):
        raise DeliveryError("The SMTP server does not support the configured authentication or TLS mode.") from None
    except (OSError, smtplib.SMTPException):
        raise DeliveryRetryable("SMTP connection failed before DATA.") from None
    finally:
        if smtp is not None:
            try:
                smtp.close()
            except OSError:
                pass


def deliver(spec: dict, event: dict) -> None:
    """Deliver once. The caller persists each destination's state and retry decision."""
    if not isinstance(spec, dict):
        raise DeliveryError("Expected a notification destination object.")
    public = _public_event(event)
    kind = spec.get("kind")
    if kind == "console":
        print(json.dumps({key: public[key] for key in ("kind", "task_id")}), file=sys.stderr, flush=True)
    elif kind == "webhook":
        _webhook(spec, public)
    elif kind == "smtp":
        _smtp(spec, public)
    else:
        raise DeliveryError("Unknown notification destination.")
