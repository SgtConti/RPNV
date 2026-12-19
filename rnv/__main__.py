"""Command line: ``python -m rnv [serve | healthcheck | reset-admin | set-setting | backup]``."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys

from .config import load_boot_config


class _MaskSecrets(logging.Filter):
    """Keep serial numbers and confirmation codes out of access logs."""

    _pattern = re.compile(r"/(m|confirm|privacy/verify)/[^\s\"?]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(self._pattern.sub(r"/\1/***", a) if isinstance(a, str) else a for a in record.args)
        return True


def setup_logging(level: str) -> None:
    logging.basicConfig(level=level.upper(), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    # httpx logs full request URLs at INFO level, which would include the API access ID.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_MaskSecrets())


def serve() -> None:
    import uvicorn

    from .app import create_app

    boot = load_boot_config()
    setup_logging(boot.log_level)
    uvicorn.run(
        create_app(boot),
        host=boot.host,
        port=boot.port,
        proxy_headers=True,
        forwarded_allow_ips=boot.forwarded_allow_ips,
        access_log=boot.access_log,
        log_config=None,
        server_header=False,
    )


def _new_password(value: str | None) -> str | None:
    """reset-admin's password: None (generate one), typed at a prompt, read from stdin, or given as a value."""
    import getpass

    if value is None:
        return None
    if value:
        print(
            "Warning: a password given on the command line stays in the shell history. "
            "Use --password without a value to type it instead.",
            file=sys.stderr,
        )
        return value
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("New admin password: ")
    if getpass.getpass("Repeat it: ") != password:
        sys.exit("The passwords do not match.")
    return password


def reset_admin(password: str | None, keep_totp: bool) -> None:
    from .db import Database
    from .models import AdminAccount
    from .security import MIN_PASSWORD_LENGTH, generate_password, hash_password
    from .settings import SettingsStore

    password = _new_password(password)
    if password is not None and len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"The password must have at least {MIN_PASSWORD_LENGTH} characters.")
    boot = load_boot_config()
    db = Database(boot.database_url)
    db.create_all()
    new_password = password or generate_password()
    with db.session() as session:
        account = session.get(AdminAccount, 1)
        if account is None:
            account = AdminAccount(id=1, password_hash="")
            session.add(account)
        account.password_hash = hash_password(new_password)
        account.session_epoch = (account.session_epoch or 0) + 1
        if not keep_totp:
            account.totp_secret, account.totp_last_step = None, 0
        SettingsStore.set_state(session, "admin_devices", [])  # browsers must log in again to be trusted
    print("Admin password reset." + ("" if password else f" New password: {new_password}"))
    if not keep_totp:
        print("Two-factor authentication was removed; set it up again at the next login.")


def set_setting(key: str, value: str) -> None:
    from .db import Database
    from .settings import BY_KEY, KEEP, SettingError, SettingsStore, parse_input

    defn = BY_KEY.get(key)
    if defn is None:
        sys.exit(f"Unknown setting {key!r}. Known settings: {', '.join(sorted(BY_KEY))}")
    try:
        parsed = parse_input(defn, value, clear=defn.kind == "secret" and value == "")
    except SettingError as exc:
        sys.exit(f"Invalid value: {exc}")
    if parsed is KEEP:
        sys.exit("Nothing to change.")
    boot = load_boot_config()
    db = Database(boot.database_url)
    db.create_all()
    SettingsStore(db).update({key: parsed})
    print(f"{key} updated. A running RNV picks the change up within a minute.")


def backup(target: str) -> None:
    """Consistent copy of the database while RNV keeps running."""
    import sqlite3
    from pathlib import Path

    destination = Path(target)
    try:
        # Created empty and private first: the copy holds every secret (SMTP password, tokens, serials).
        os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        sys.exit(f"{destination} already exists.")
    boot = load_boot_config()
    source = sqlite3.connect(boot.data_dir / "rnv.sqlite3")
    copy = sqlite3.connect(destination)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    print(f"Backup written to {destination}")


def healthcheck() -> None:
    """Exit 0 if the local web server answers (used by the Docker HEALTHCHECK)."""
    import os
    import urllib.request

    url = f"http://127.0.0.1:{os.environ.get('RNV_PORT', '8000')}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=4) as response:
            sys.exit(0 if response.status == 200 else 1)
    except OSError:
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rnv", description="RNV – Rejseplan Notifikations Værktøj")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="run the web server and background workers (default)")
    commands.add_parser("healthcheck", help="check that the local server answers")
    reset = commands.add_parser("reset-admin", help="reset the admin password (and two-factor authentication)")
    reset.add_argument(
        "--password",
        nargs="?",
        const="",
        help="choose the new password: typed at a prompt, or piped on stdin (default: generate one)",
    )
    reset.add_argument("--keep-totp", action="store_true", help="keep the current authenticator")
    setting = commands.add_parser("set-setting", help="change a setting from the command line")
    setting.add_argument("key")
    setting.add_argument("value")
    copy = commands.add_parser("backup", help="write a consistent copy of the database")
    copy.add_argument("target", help="file to create, e.g. /data/backup-2026-11-01.sqlite3")
    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        serve()
    elif args.command == "healthcheck":
        healthcheck()
    elif args.command == "reset-admin":
        reset_admin(args.password, args.keep_totp)
    elif args.command == "set-setting":
        set_setting(args.key, args.value)
    elif args.command == "backup":
        backup(args.target)


if __name__ == "__main__":
    main()
