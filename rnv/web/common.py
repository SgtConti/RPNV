"""Helpers shared by the public and admin views."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from functools import cache
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import FormData

from .. import __version__
from ..context import AppContext
from ..i18n import LANG_CODES, LANG_COOKIE, LANGUAGES, THEME_COOKIE, THEMES, Translator, accept_language
from ..security import ip_bucket
from ..settings import Settings

CSRF_COOKIE = "rnv_csrf"
CSRF_COOKIE_SECURE = "__Host-rnv_csrf"  # over HTTPS: cannot be set by other (sub)domains
CSRF_COOKIE_MAX_AGE = 30 * 86400
PREFERENCE_MAX_AGE = 365 * 86400
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
# Every form is small; nothing is uploaded. Checked before the CSRF token, so keep it cheap.
MAX_FORM_BYTES = 256 * 1024
FORM_LIMITS: dict[str, int] = {"max_files": 0, "max_fields": 200, "max_part_size": 64 * 1024}
INDEXED_PAGES = ("/", "/new", "/privacy")  # listed in the sitemap; search engines are told to skip all others
CROSS_SITE = frozenset({"cross-site", "same-site"})  # Sec-Fetch-Site values of requests from other sites


@cache
def asset_version() -> str:
    """Hash of the static files: a new deploy changes the URLs, so browsers never keep stale CSS/JS."""
    digest = hashlib.sha256(__version__.encode())
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(STATIC_DIR).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@cache
def license_text() -> str:
    return (STATIC_DIR.parent.parent / "LICENSE").read_text()


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def client_ip(request: Request) -> str:
    # uvicorn resolves X-Forwarded-For for proxies listed in FORWARDED_ALLOW_IPS
    host = request.client.host if request.client else "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and host not in {part.strip() for part in forwarded.split(",")} and _is_private(host):
        # A proxy that is not trusted: every visitor would share its address in the rate limits.
        # Only private peers count – anybody on the internet can send the header to plant this hint.
        get_ctx(request).untrusted_proxy = host
    return host


def client_bucket(request: Request) -> str:
    """The client's key in the rate limits (a whole IPv6 /64 counts as one client)."""
    return ip_bucket(client_ip(request))


def _is_private(host: str) -> bool:
    """Docker networks, the LAN, loopback, CGNAT/Tailscale – where a reverse proxy would be."""
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return not address.is_global


def request_lang(request: Request) -> str:
    """Language of the page: ``?lang=`` (the address search engines list for the other language), cookie,
    browser preference, then the site default. Admin is English."""
    lang = getattr(request.state, "lang", None)
    if lang is None:
        if request.url.path.startswith("/admin"):
            lang = "en"
        else:
            lang = request.query_params.get("lang", "")
            if lang not in LANG_CODES:
                lang = request.cookies.get(LANG_COOKIE, "")
            if lang not in LANG_CODES:
                default = get_ctx(request).settings.load().default_language
                lang = accept_language(request.headers.get("accept-language", ""), default)
        request.state.lang = lang
    return lang


def translator(request: Request) -> Translator:
    return Translator(request_lang(request))


def request_theme(request: Request) -> str:
    theme = request.cookies.get(THEME_COOKIE, "auto")
    return theme if theme in THEMES else "auto"


def safe_next(value: str | None) -> str:
    """Only local paths as redirect targets."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


def set_preference_cookie(request: Request, response: RedirectResponse, name: str, value: str) -> None:
    response.set_cookie(
        name,
        value,
        max_age=PREFERENCE_MAX_AGE,
        samesite="lax",
        secure=request.url.scheme == "https",
        httponly=name != THEME_COOKIE,  # the theme toggle script updates its cookie
    )


async def form_data(request: Request) -> FormData:
    """The submitted form, with size limits (nothing is read before they are checked)."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    length = request.headers.get("content-length", "")
    if content_type == "multipart/form-data" or (length and (not length.isdigit() or int(length) > MAX_FORM_BYTES)):
        raise HTTPException(status_code=413, detail="The form could not be processed.")
    return await request.form(**FORM_LIMITS)


def csrf_cookie_name(request: Request) -> str:
    return CSRF_COOKIE_SECURE if request.url.scheme == "https" else CSRF_COOKIE


def csrf_token(request: Request) -> str:
    """Double-submit token: a random cookie that every form must echo back.

    Kept out of the server-side session so anonymous visitors cost no database rows.
    """
    token = getattr(request.state, "csrf_token", None)
    if token is None:
        token = request.cookies.get(csrf_cookie_name(request), "")
        if len(token) < 32:
            token = secrets.token_urlsafe(32)
            request.state.csrf_new = True
        request.state.csrf_token = token
    return token


def is_cross_site(request: Request) -> bool:
    """True for requests that browsers report as coming from another site (or a sibling subdomain)."""
    return request.headers.get("sec-fetch-site", "") in CROSS_SITE


async def csrf_protect(request: Request) -> None:
    """Router dependency: every POST must carry the CSRF token from its cookie."""
    if request.method != "POST":
        return
    form = await form_data(request)
    sent = str(form.get("csrf_token") or "")
    expected = request.cookies.get(csrf_cookie_name(request), "")
    if is_cross_site(request) or not sent or len(expected) < 32 or not hmac.compare_digest(sent, expected):
        raise HTTPException(
            status_code=403,
            detail="Your session has expired or the form is outdated. Please go back, reload the page and try again.",
        )


def rate_limit(request: Request, name: str, limit: int, window_seconds: float, key: str | None = None) -> None:
    bucket = f"{name}:{key if key is not None else client_bucket(request)}"
    if not get_ctx(request).limiter.hit(bucket, limit, window_seconds):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a little and try again.")


def flash(request: Request, message: str, category: str = "info") -> None:
    request.session.setdefault("_flashes", []).append({"message": message, "category": category})


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def indexed_pages(s: Settings) -> list[str]:
    """Paths that search engines may list."""
    if not s.search_engines or not s.public_base_url:
        return []
    return [path for path in INDEXED_PAGES if path != "/new" or s.registration_enabled]


def language_urls(s: Settings, path: str) -> dict[str, str]:
    """The public address of a page in each language: the plain one for the default language, else with ``?lang=``."""
    url = s.public_url(path) or path
    return {code: url if code == s.default_language else f"{url}?lang={code}" for code, _ in LANGUAGES}


def render(
    request: Request, template: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    ctx = get_ctx(request)
    lang = request_lang(request)
    theme = request_theme(request)
    s = ctx.settings.load()
    # Without ?lang=, so that the language switcher (which returns here) can change the language.
    query = request.url.remove_query_params("lang").query
    path = request.url.path + (f"?{query}" if query else "")
    indexed = status_code == 200 and request.method in ("GET", "HEAD") and request.url.path in indexed_pages(s)
    values: dict[str, Any] = {
        "settings": s,
        "language_urls": language_urls(s, request.url.path) if indexed else None,  # None: hidden from search engines
        "csrf_token": csrf_token(request),
        "flashes": request.session.pop("_flashes", []),
        "version": __version__,
        "asset_version": asset_version(),
        "lang": lang,
        "_": Translator(lang),
        "languages": LANGUAGES,
        "theme": theme,
        # without JavaScript (which knows the system preference) "auto" is assumed to look light
        "next_theme": "light" if theme == "dark" else "dark",
        "current_path": path if request.method == "GET" else "/",
    }
    values.update(context or {})
    response = ctx.templates.TemplateResponse(request, template, values, status_code=status_code)
    if getattr(request.state, "csrf_new", False):
        response.set_cookie(
            csrf_cookie_name(request),
            values["csrf_token"],
            max_age=CSRF_COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    return response
