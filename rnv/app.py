"""FastAPI application factory."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import jinja2
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .config import BootConfig, load_boot_config
from .context import AppContext, UsageTracker
from .db import Database
from .mailer import Mailer
from .models import AdminAccount
from .monitor import Poller
from .i18n import CHANNEL_NAMES, days_label, products_label, reason_text, translate
from .notify import Notifier, Sender
from .rejseplan import ApiClient
from .security import MIN_PASSWORD_LENGTH, RateLimiter, generate_password, hash_password, token_hash
from .settings import Settings, SettingsStore
from .stationlist import StationList
from .telegram import TelegramLinker
from .tiles import TileCache
from .timeutil import utc_to_local
from .webpush import ensure_vapid_key
from .web import admin, public
from .web.common import render, request_lang
from .web.sessions import ServerSessionMiddleware

log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
INITIAL_PASSWORD_FILE = "initial-admin-password.txt"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        static = str(scope.get("path", "")).startswith("/static/")
        # Pages link static files with ?v=<hash of all static files>: such an address never changes its content.
        versioned = static and b"v=" in scope.get("query_string", b"")
        https = scope.get("scheme") == "https"

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
                headers.setdefault("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
                if versioned:
                    headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
                headers.setdefault("Cache-Control", "public, max-age=86400" if static else "no-store")
                if https:
                    headers.setdefault("Strict-Transport-Security", "max-age=31536000")
            await send(message)

        await self.app(scope, receive, send_wrapper)


def ensure_admin_account(db: Database, boot: BootConfig) -> None:
    """Create the admin account on first start (password from env or generated)."""
    chosen = boot.initial_admin_password
    with db.session() as session:
        if session.get(AdminAccount, 1) is not None:
            return
        if chosen and len(chosen) < MIN_PASSWORD_LENGTH:
            log.error(
                "RNV_ADMIN_PASSWORD has fewer than %d characters and was ignored; a random password is generated.",
                MIN_PASSWORD_LENGTH,
            )
            chosen = None
        password = chosen or generate_password()
        session.add(AdminAccount(id=1, password_hash=hash_password(password)))
    if chosen:
        log.info("Admin account created with the password from RNV_ADMIN_PASSWORD.")
        return
    path = boot.data_dir / INITIAL_PASSWORD_FILE
    path.unlink(missing_ok=True)
    # Created with owner-only permissions (not chmod-ed afterwards, which leaves a moment where others can read it).
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(password + "\n")
    log.warning(
        "\n%s\n  Initial admin password: %s\n  (saved in %s until you change it)\n  Log in at /admin and set up two-factor authentication.\n%s",
        "=" * 64,
        password,
        path,
        "=" * 64,
    )


def template_filters(settings: SettingsStore) -> dict[str, Callable[..., Any]]:
    def localtime(value: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
        local = utc_to_local(value, settings.load().timezone)
        return local.strftime(fmt) if local else "–"

    def hhmm(value: datetime | None) -> str:
        return value.strftime("%H:%M") if value else "?"

    def fromiso(value: str | None) -> datetime | None:
        """Timestamps kept in the settings state (naive UTC, ISO format)."""
        try:
            return datetime.fromisoformat(value) if value else None
        except ValueError:
            return None

    def channel_label(channel: str) -> str:
        return CHANNEL_NAMES.get(channel, channel)

    return {
        "endpoint_hash": token_hash,
        "localtime": localtime,
        "hhmm": hhmm,
        "fromiso": fromiso,
        "days_label": days_label,
        "products_label": products_label,
        "channel_label": channel_label,
    }


ERROR_TITLES = {
    400: "Bad request",
    403: "Not allowed",
    404: "Not found",
    405: "Not allowed",
    413: "Bad request",
    429: "Slow down",
    500: "Something went wrong",
    502: "Upstream error",
    503: "Unavailable",
}


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(admin.LoginRequired)
    async def login_required(request: Request, exc: admin.LoginRequired):
        if request.method == "GET":
            request.session["admin_next"] = request.url.path
        return RedirectResponse("/admin/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        lang = request_lang(request)
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 404 and detail in ("", "Not Found"):
            detail = "The page you are looking for does not exist."
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": translate(lang, detail)}, status_code=exc.status_code)
        context = {
            "status": exc.status_code,
            "title": translate(lang, ERROR_TITLES.get(exc.status_code, "Error")),
            "detail": translate(lang, detail),
        }
        return render(request, "error.html", context, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        lang = request_lang(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": translate(lang, "Invalid request.")}, status_code=400)
        context = {
            "status": 400,
            "title": translate(lang, "Bad request"),
            "detail": translate(lang, "The request could not be understood."),
        }
        return render(request, "error.html", context, 400)


def create_app(
    boot: BootConfig | None = None,
    *,
    start_background: bool = True,
    client_factory: Callable[[Settings], ApiClient] | None = None,
    senders: Mapping[str, Sender] | None = None,
    telegram_transport: httpx.BaseTransport | None = None,
    stations_transport: httpx.BaseTransport | None = None,
    tiles_transport: httpx.BaseTransport | None = None,
    environ: Mapping[str, str] | None = None,
) -> FastAPI:
    boot = boot or load_boot_config()
    db = Database(boot.database_url)
    db.create_all()
    settings = SettingsStore(db)
    settings.migrate()
    settings.seed_from_env(os.environ if environ is None else environ)
    ensure_admin_account(db, boot)

    filters = template_filters(settings)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters.update(filters)
    templates.env.globals["reason_text"] = reason_text
    email_env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=False, trim_blocks=True, lstrip_blocks=True
    )
    email_env.filters.update(filters)

    mailer = Mailer(db, settings, email_env)
    ctx = AppContext(
        boot=boot,
        db=db,
        settings=settings,
        usage=UsageTracker(db, settings),
        limiter=RateLimiter(),
        mailer=mailer,
        templates=templates,
        client_factory=client_factory,
    )
    ctx.vapid_key = ensure_vapid_key(ctx)
    ctx.poller = Poller(ctx)
    ctx.notifier = Notifier(ctx, senders)
    ctx.telegram = TelegramLinker(ctx, telegram_transport)
    ctx.stations = StationList(ctx, stations_transport)
    ctx.tiles = TileCache(boot.data_dir / "tiles", tiles_transport)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_background:
            mailer.start()
            ctx.poller.start()
            ctx.telegram.start()
            ctx.stations.start()
        try:
            yield
        finally:
            ctx.stations.stop()
            ctx.telegram.stop()
            ctx.poller.stop()
            mailer.stop()

    app = FastAPI(title="RNV", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx
    app.add_middleware(ServerSessionMiddleware, db=db)
    app.add_middleware(SecurityHeadersMiddleware)
    # Compressed: CSS and scripts shrink to a quarter. Pages are not – they carry the CSRF token (BREACH).
    app.mount("/static", GZipMiddleware(StaticFiles(directory=str(STATIC_DIR)), minimum_size=1024), name="static")
    app.include_router(public.router)
    app.include_router(admin.auth_router, prefix="/admin")
    app.include_router(admin.router, prefix="/admin")
    _install_error_handlers(app)
    return app
