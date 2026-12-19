"""Process-level configuration read from the environment.

Only what is needed before the database is open lives here. Everything else is
stored in the database and edited in the admin panel (see ``settings.py``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BootConfig:
    data_dir: Path
    initial_admin_password: str | None
    host: str
    port: int
    log_level: str
    access_log: bool
    forwarded_allow_ips: str

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'rnv.sqlite3'}"


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def load_boot_config(environ: os._Environ[str] | dict[str, str] | None = None) -> BootConfig:
    env = os.environ if environ is None else environ
    data_dir = Path(env.get("RNV_DATA_DIR", "data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    return BootConfig(
        data_dir=data_dir,
        initial_admin_password=env.get("RNV_ADMIN_PASSWORD") or None,
        host=env.get("RNV_HOST", "0.0.0.0"),
        port=int(env.get("RNV_PORT", "8000")),
        log_level=env.get("RNV_LOG_LEVEL", "info").lower(),
        access_log=_truthy(env.get("RNV_ACCESS_LOG")),
        forwarded_allow_ips=env.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )
