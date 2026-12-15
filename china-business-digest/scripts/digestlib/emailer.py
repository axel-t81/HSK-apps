import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from datetime import datetime

from .errors import ConfigurationError

SMTP_TIMEOUT_SECONDS = 45


class DeliveryError(Exception):
    """SMTP did not complete; `cause` is a short, credential-free description."""

    def __init__(self, cause):
        self.cause = " ".join(str(cause).split())[:240]
        super().__init__(self.cause)


class DeliveryNotSent(DeliveryError):
    """The server is known not to hold the message, so a retry cannot duplicate it."""


class DeliveryUncertain(DeliveryError):
    """The message body was transmitted but the server's acceptance is unknown."""


class _Progress:
    def __init__(self):
        self.body_started = False
        self.tracked = False
        self.content_sent = False
        self.accepted = False
        self._in_data = False
        self._body_phase = False


def _track_body(smtp, progress):
    """Shadow smtplib's DATA step to learn whether the message body left the client.

    Returns a function that restores the original methods, or None when the client does
    not expose them. smtplib refuses DATA with SMTPDataError before the body is sent and
    returns the server's final reply afterwards; a failure in between may or may not have
    reached the server.
    """
    original_data = getattr(smtp, "data", None)
    original_send = getattr(smtp, "send", None)
    original_getreply = getattr(smtp, "getreply", None)
    if not all(callable(method) for method in (original_data, original_send, original_getreply)):
        return None

    def data(message):
        progress._in_data = True
        progress._body_phase = False
        try:
            reply = original_data(message)
        finally:
            progress._in_data = False
            progress._body_phase = False
        progress.accepted = reply[0] == 250
        return reply

    def send(payload):
        # The body is transmitted only after the server accepts DATA with 354.
        if progress._body_phase and isinstance(payload, (bytes, bytearray)):
            progress.content_sent = True
        return original_send(payload)

    def getreply():
        reply = original_getreply()
        if progress._in_data and reply[0] == 354:
            progress._body_phase = True
        return reply

    smtp.data, smtp.send, smtp.getreply = data, send, getreply
    progress.tracked = True

    def restore():
        smtp.data, smtp.send, smtp.getreply = original_data, original_send, original_getreply

    return restore


def _transmit(smtp, config, message, progress):
    if config.username:
        smtp.login(config.username, config.password)
    restore = _track_body(smtp, progress)
    try:
        progress.body_started = True
        smtp.send_message(message)
    finally:
        if restore:
            restore()


def _failure(error, progress):
    description = f"{type(error).__name__}: {error}"
    refused = isinstance(error, (
        smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError,
    ))
    if refused:
        return DeliveryNotSent(description)
    body_may_have_left = progress.content_sent if progress.tracked else progress.body_started
    return DeliveryUncertain(description) if body_may_have_left else DeliveryNotSent(description)


@dataclass(frozen=True)
class SMTPConfig:
    host: str
    port: int
    security: str
    username: str
    password: str
    sender: str
    recipient: str

    @classmethod
    def from_environment(cls):
        host = os.environ.get("DIGEST_SMTP_HOST", "").strip()
        sender = os.environ.get("DIGEST_EMAIL_FROM", "").strip()
        recipient = os.environ.get("DIGEST_EMAIL_TO", "").strip()
        if not host or not sender or not recipient:
            raise ConfigurationError(
                "Set DIGEST_SMTP_HOST, DIGEST_EMAIL_FROM, and DIGEST_EMAIL_TO to send email"
            )
        try:
            port = int(os.environ.get("DIGEST_SMTP_PORT", "587"))
        except ValueError as error:
            raise ConfigurationError("DIGEST_SMTP_PORT must be an integer") from error
        if not 1 <= port <= 65535:
            raise ConfigurationError("DIGEST_SMTP_PORT is outside the valid range")
        security = os.environ.get("DIGEST_SMTP_SECURITY", "starttls").lower()
        if security not in ("starttls", "ssl"):
            raise ConfigurationError("DIGEST_SMTP_SECURITY must be starttls or ssl")
        for label, value in (("sender", sender), ("recipient", recipient), ("host", host)):
            if "\r" in value or "\n" in value:
                raise ConfigurationError(f"Invalid newline in SMTP {label}")
        return cls(
            host=host, port=port, security=security,
            username=os.environ.get("DIGEST_SMTP_USERNAME", ""),
            password=os.environ.get("DIGEST_SMTP_PASSWORD", ""),
            sender=sender, recipient=recipient,
        )


def build_message(config, subject, text_body, html_body):
    if "\r" in subject or "\n" in subject:
        raise ConfigurationError("Email subject contains a newline")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = config.sender
    message["To"] = config.recipient
    message["Date"] = format_datetime(datetime.now().astimezone())
    domain = config.sender.rsplit("@", 1)[-1] if "@" in config.sender else None
    message["Message-ID"] = make_msgid("china-business-digest", domain)
    message.set_content(text_body, subtype="plain", charset="utf-8")
    message.add_alternative(html_body, subtype="html", charset="utf-8")
    return message


def send_email(config, subject, text_body, html_body, smtp_factory=None):
    """Send one message, raising DeliveryNotSent or DeliveryUncertain when it is not accepted."""
    message = build_message(config, subject, text_body, html_body)
    context = ssl.create_default_context()
    progress = _Progress()
    try:
        if config.security == "ssl":
            factory = smtp_factory or smtplib.SMTP_SSL
            with factory(config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS, context=context) as smtp:
                _transmit(smtp, config, message, progress)
        else:
            factory = smtp_factory or smtplib.SMTP
            with factory(config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                _transmit(smtp, config, message, progress)
    except (smtplib.SMTPException, OSError) as error:
        if progress.accepted:
            # The server took the message; only the closing handshake failed.
            return
        raise _failure(error, progress) from error
