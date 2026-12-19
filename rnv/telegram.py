"""Telegram bot: connects chats to services and lets users disconnect again.

A service owner opens ``https://t.me/<bot>?start=<code>``; Telegram sends the
bot ``/start <code>``, which links that chat to the service. ``/stop``
unlinks every service of the chat. Updates are fetched by long polling, so
no public webhook is needed.
"""

from __future__ import annotations

import logging
import secrets
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select

from .events import log_event
from .i18n import translate
from .models import Service
from .notify import TelegramBot, TelegramError
from .security import token_hash
from .timeutil import utcnow

if TYPE_CHECKING:
    from .context import AppContext
    from .settings import Settings

log = logging.getLogger(__name__)

LINK_HOURS = 24
POLL_SECONDS = 25
IDLE_SECONDS = 30


def new_link_code(svc: Service) -> str:
    """A single-use deep-link code (letters, digits, - and _ as Telegram requires)."""
    code = secrets.token_urlsafe(18)
    svc.telegram_link_code = code
    svc.telegram_link_expires_at = utcnow() + timedelta(hours=LINK_HOURS)
    return code


def link_is_valid(svc: Service) -> bool:
    return bool(svc.telegram_link_code and svc.telegram_link_expires_at and svc.telegram_link_expires_at > utcnow())


class TelegramLinker:
    def __init__(self, ctx: AppContext, transport: httpx.BaseTransport | None = None) -> None:
        self.ctx = ctx
        self.transport = transport
        self.last_error = ""
        self._username: tuple[str, str] | None = None  # (token hash, bot username)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _bot(self, s: Settings) -> TelegramBot:
        return TelegramBot(s.telegram_bot_token, transport=self.transport)

    def bot_username(self) -> str | None:
        """The bot's @username (cached per token), needed for the connect links."""
        s = self.ctx.settings.load()
        if not s.telegram_bot_token:
            return None
        key = token_hash(s.telegram_bot_token)
        with self._lock:
            if self._username and self._username[0] == key:
                return self._username[1] or None
        try:
            username = str(self._bot(s).get_me().get("username") or "")
        except TelegramError as exc:
            self.last_error = str(exc)
            return None
        with self._lock:
            self._username = (key, username)
        return username or None

    def link_url(self, code: str) -> str | None:
        username = self.bot_username()
        return f"https://t.me/{username}?start={code}" if username else None

    # --- polling ---------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rnv-telegram", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)  # a long poll may still be waiting; the thread is a daemon
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            s = self.ctx.settings.load()
            if not (s.channel_telegram_enabled and s.telegram_bot_token):
                self._stop.wait(IDLE_SECONDS)
                continue
            try:
                self.poll_once(s)
            except TelegramError as exc:
                if str(exc) != self.last_error:
                    log.warning("Telegram polling failed: %s", exc)
                self.last_error = str(exc)
                self._stop.wait(300 if exc.code == 401 else 60)
            except Exception:
                log.exception("Telegram polling failed")
                self._stop.wait(60)

    def poll_once(self, s: Settings, timeout: int = POLL_SECONDS) -> int:
        bot = self._bot(s)
        with self.ctx.db.session() as db:
            offset = int(self.ctx.settings.get_state(db, "telegram_offset", 0))
        updates = bot.get_updates(offset, timeout)
        for update in updates:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            try:
                self.handle(bot, update)
            except TelegramError as exc:
                log.warning("Could not answer a Telegram message: %s", exc)
        if updates:
            with self.ctx.db.session() as db:
                self.ctx.settings.set_state(db, "telegram_offset", offset)
        self.last_error = ""
        return len(updates)

    def handle(self, bot: TelegramBot, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        text = str(message.get("text") or "").strip()
        if not chat_id or not text:
            return
        user_lang = "da" if str((message.get("from") or {}).get("language_code") or "").startswith("da") else "en"
        command, _, argument = text.partition(" ")
        command = command.split("@")[0].lower()
        if command == "/start" and argument.strip():
            reply = self._connect(chat_id, argument.strip(), user_lang)
        elif command == "/stop":
            reply = self._disconnect(chat_id, user_lang)
        else:
            reply = translate(
                user_lang,
                "Hi! I send train alerts from RPNV. To receive them here, open the Telegram link on your "
                "service page. Send /stop to stop all alerts in this chat.",
            )
        bot.send_message(chat_id, reply)

    def _connect(self, chat_id: str, code: str, user_lang: str) -> str:
        with self.ctx.db.session() as db:
            svc = db.scalar(
                select(Service).where(Service.telegram_link_code == code, Service.telegram_link_expires_at > utcnow())
            )
            if svc is None:
                return translate(
                    user_lang, "This link is invalid or has expired. Create a new one on your service page."
                )
            svc.telegram_chat_id = chat_id
            svc.telegram_link_code = svc.telegram_link_expires_at = None
            svc.delivery_fail_count, svc.delivery_last_error, svc.delivery_fail_alerted = 0, "", False
            log_event(db, "service", "Telegram connected", service=svc)
            return translate(
                svc.lang,
                "✅ Connected! Train alerts for “{label}” will arrive in this chat. Send /stop to disconnect.",
                label=svc.display_name,
            )

    def _disconnect(self, chat_id: str, user_lang: str) -> str:
        with self.ctx.db.session() as db:
            services = list(db.scalars(select(Service).where(Service.telegram_chat_id == chat_id)))
            for svc in services:
                svc.telegram_chat_id = ""
                log_event(db, "service", "Telegram disconnected with /stop", service=svc)
            if not services:
                return translate(user_lang, "This chat is not connected to any train alerts.")
            return translate(services[0].lang, "Disconnected – you will no longer receive train alerts here.")
