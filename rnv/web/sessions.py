"""Server-side sessions stored in SQLite; the cookie only carries a random id.

Keeping sessions on the server means admin logins can be revoked (logout,
password change, "log out everywhere") and nothing readable sits in cookies.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..db import Database
from ..models import WebSession
from ..security import token_hash
from ..timeutil import utcnow

COOKIE_NAME = "rnv_session"
LONG_LIFETIME = timedelta(days=30)  # sessions managing a service or holding an admin login
SHORT_LIFETIME = timedelta(hours=12)  # anonymous sessions (CSRF token, flash messages)
ROTATE_KEY = "_rotate"  # set in a session to issue a new id (e.g. after login)


def _lifetime(data: dict[str, Any]) -> timedelta:
    return LONG_LIFETIME if ("manage_serial" in data or "admin" in data) else SHORT_LIFETIME


class ServerSessionMiddleware:
    def __init__(self, app: ASGIApp, db: Database) -> None:
        self.app = app
        self.db = db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = HTTPConnection(scope).cookies.get(COOKIE_NAME)
        data: dict[str, Any] = {}
        touch = False
        if token:
            loaded = await run_in_threadpool(self._load, token_hash(token))
            if loaded is None:
                token = None
            else:
                data, touch = loaded
        original = json.dumps(data, sort_keys=True)
        scope["session"] = data
        secure = scope.get("scheme") == "https"

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                await self._commit(scope["session"], original, token, touch, secure, MutableHeaders(scope=message))
            await send(message)

        await self.app(scope, receive, send_wrapper)

    async def _commit(
        self,
        session: dict[str, Any],
        original: str,
        token: str | None,
        touch: bool,
        secure: bool,
        headers: MutableHeaders,
    ) -> None:
        rotate = bool(session.pop(ROTATE_KEY, False))
        if not session:
            if token:
                await run_in_threadpool(self._delete, token_hash(token))
                headers.append("Set-Cookie", self._cookie("", secure, 0))
            return
        serialized = json.dumps(session, sort_keys=True)
        lifetime = _lifetime(session)
        if token and not rotate:
            if serialized != original or touch:
                await run_in_threadpool(self._save, token_hash(token), serialized, lifetime)
                headers.append("Set-Cookie", self._cookie(token, secure, int(lifetime.total_seconds())))
            return
        if token:
            await run_in_threadpool(self._delete, token_hash(token))
        new_token = secrets.token_urlsafe(32)
        await run_in_threadpool(self._save, token_hash(new_token), serialized, lifetime)
        headers.append("Set-Cookie", self._cookie(new_token, secure, int(lifetime.total_seconds())))

    @staticmethod
    def _cookie(value: str, secure: bool, max_age: int) -> str:
        cookie = f"{COOKIE_NAME}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
        return cookie + "; Secure" if secure else cookie

    def _load(self, id_hash: str) -> tuple[dict[str, Any], bool] | None:
        with self.db.session() as db:
            row = db.get(WebSession, id_hash)
            if row is None:
                return None
            now = utcnow()
            if row.expires_at <= now:
                db.delete(row)
                return None
            try:
                data = json.loads(row.data)
            except ValueError:
                data = {}
            # Sliding expiry: refresh when more than an hour of the lifetime has passed.
            touch = row.expires_at - now < _lifetime(data) - timedelta(hours=1)
            return data, touch

    def _save(self, id_hash: str, serialized: str, lifetime: timedelta) -> None:
        with self.db.session() as db:
            row = db.get(WebSession, id_hash)
            expires = utcnow() + lifetime
            if row is None:
                db.add(WebSession(id_hash=id_hash, data=serialized, expires_at=expires))
            else:
                row.data, row.expires_at = serialized, expires

    def _delete(self, id_hash: str) -> None:
        with self.db.session() as db:
            row = db.get(WebSession, id_hash)
            if row is not None:
                db.delete(row)
