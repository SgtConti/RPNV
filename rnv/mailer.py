"""Email outbox and SMTP delivery.

Emails are written to an outbox table inside the caller's transaction and sent
by a background thread, so web requests never wait for the SMTP server and
failed deliveries are retried (and visible in the admin panel).
"""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
import threading
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any

import jinja2
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Database
from .events import log_event
from .i18n import Translator, normalize_lang
from .models import Event, OutboxEmail, Service
from .settings import Settings, SettingsStore
from .timeutil import utcnow

log = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 15, 60, 180)  # delay after attempt 1, 2, ...; then the email is marked failed
POLL_SECONDS = 15
# Not limited per recipient: train alerts, emails to the admin and answers to privacy requests.
# Everything else (confirmations, change notices, serial reminders, tests) can be triggered from the
# public site, so at most ``max_emails_per_address`` of them go to one address per 24 hours.
UNLIMITED_KINDS = frozenset(
    {"notification", "admin_alert", "privacy_export", "privacy_deleted", "privacy_rejected", "privacy_completed"}
)
LIMIT_MESSAGE = "Daily email limit reached for an address – further emails to it are dropped for 24 hours"


def build_message(
    s: Settings, to: str, subject: str, body: str, attachment_name: str = "", attachment: str = ""
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = formataddr((s.smtp_from_name, s.smtp_from_address))
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=s.smtp_from_address.rpartition("@")[2] or None)
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body)
    if attachment_name:
        message.add_attachment(attachment.encode(), maintype="application", subtype="json", filename=attachment_name)
    return message


def deliver(s: Settings, message: EmailMessage) -> None:
    context = ssl.create_default_context()
    if s.smtp_security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds, context=context)
    else:
        server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds)
    try:
        server.ehlo()
        if s.smtp_security == "starttls":
            server.starttls(context=context)
            server.ehlo()
        if s.smtp_username:
            server.login(s.smtp_username, s.smtp_password)
        server.send_message(message)
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            server.close()


class Mailer:
    def __init__(self, db: Database, settings: SettingsStore, env: jinja2.Environment) -> None:
        self._db = db
        self._settings = settings
        self._env = env
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # composing ------------------------------------------------------------

    def render(self, template: str, lang: str = "en", **context: Any) -> tuple[str, str]:
        """Render ``email/<lang>/<template>.txt``; its first line is ``Subject: ...``."""
        s = self._settings.load()
        lang = normalize_lang(lang)
        names = [f"email/{lang}/{template}.txt", f"email/en/{template}.txt"]
        text = self._env.select_template(names).render(
            settings=s, site_name=s.site_name, lang=lang, _=Translator(lang), **context
        )
        first, _, body = text.partition("\n")
        if not first.startswith("Subject:"):
            raise ValueError(f"Email template {template!r} must start with a Subject: line")
        return first.removeprefix("Subject:").strip(), body.strip() + "\n"

    def enqueue(
        self,
        db: Session,
        template: str,
        to: str,
        *,
        lang: str = "en",
        service: Service | None = None,
        service_id: int | None = None,
        attachment: tuple[str, str] | None = None,
        kind: str | None = None,
        **context: Any,
    ) -> bool:
        """Queue an email; ``attachment`` is (file name, text content), ``kind`` defaults to the template.

        Returns False (and drops the email) when the address has reached its daily limit.
        """
        kind = kind or template
        if kind not in UNLIMITED_KINDS and self._limit_reached(db, to):
            return False
        subject, body = self.render(template, lang, service=service, **context)
        name, content = attachment or ("", "")
        db.add(
            OutboxEmail(
                kind=kind,
                to_addr=to,
                subject=subject[:300],
                body=body,
                service_id=service.id if service is not None else service_id,
                attachment_name=name,
                attachment=content,
            )
        )
        self._wake.set()
        return True

    def _limit_reached(self, db: Session, to: str) -> bool:
        since = utcnow() - timedelta(days=1)
        queued = db.scalar(
            select(func.count())
            .select_from(OutboxEmail)
            .where(OutboxEmail.to_addr == to, OutboxEmail.created_at >= since, OutboxEmail.kind.not_in(UNLIMITED_KINDS))
        )
        if queued < self._settings.load().max_emails_per_address:
            return False
        details = json.dumps({"to": to})
        logged = db.scalar(
            select(Event.id).where(Event.category == "email", Event.details == details, Event.ts >= since).limit(1)
        )
        if logged is None:
            log_event(db, "email", LIMIT_MESSAGE, level="warning", details={"to": to})
        return True

    # delivery -------------------------------------------------------------

    def send_now(self, to: str, subject: str, body: str) -> None:
        s = self._settings.load()
        if not s.smtp_configured:
            raise RuntimeError("SMTP is not configured (host and from address are required).")
        deliver(s, build_message(s, to, subject, body))

    def process_due(self) -> int:
        """Send what is due. Returns the number of emails handled."""
        s = self._settings.load()
        with self._db.session() as db:
            due_ids = list(
                db.scalars(
                    select(OutboxEmail.id)
                    .where(OutboxEmail.status == "pending", OutboxEmail.next_attempt_at <= utcnow())
                    .order_by(OutboxEmail.id)
                    .limit(20)
                )
            )
        handled = 0
        for email_id in due_ids:
            with self._db.session() as db:
                email = db.get(OutboxEmail, email_id)
                if email is None or email.status != "pending":
                    continue
                handled += 1
                if not s.smtp_configured:
                    email.status, email.last_error = "failed", "SMTP is not configured."
                    continue
                email.attempts += 1
                try:
                    deliver(
                        s,
                        build_message(
                            s, email.to_addr, email.subject, email.body, email.attachment_name, email.attachment
                        ),
                    )
                except Exception as exc:  # smtplib, ssl and socket errors
                    email.last_error = f"{exc.__class__.__name__}: {exc}"[:500]
                    if email.attempts >= len(RETRY_MINUTES):
                        email.status = "failed"
                        log_event(
                            db,
                            "email",
                            f"Email “{email.subject}” failed: {email.last_error}",
                            level="error",
                            details={"to": email.to_addr},
                        )
                    else:
                        email.next_attempt_at = utcnow() + timedelta(minutes=RETRY_MINUTES[email.attempts - 1])
                else:
                    email.status, email.sent_at, email.last_error = "sent", utcnow(), ""
        return handled

    # worker thread --------------------------------------------------------

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rnv-mailer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_due()
            except Exception:
                log.exception("Mailer loop failed")
            if self._wake.wait(POLL_SECONDS):
                self._wake.clear()
                self._stop.wait(0.5)  # let the enqueuing transaction commit first
