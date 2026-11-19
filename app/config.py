"""Configuration for the row-lock drill app."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:  # pragma: no cover - startup misconfiguration
        raise RuntimeError(f"{name} must be a number, got {raw!r}") from exc


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - startup misconfiguration
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    database_url: str
    session_prefix: str
    connect_timeout: int
    # How long to wait for the observed blocking edge to appear.
    block_confirm_seconds: float
    # How long to let the blocked UPDATE finish after a successful terminate.
    release_wait_seconds: float
    # How long to wait for an already-running UPDATE when nothing was terminated.
    refused_wait_seconds: float
    # Abandoned active drills are cleaned up after this many seconds.
    drill_ttl_seconds: float
    # --- Recovery verification (PITR drill) -------------------------------
    # Directory holding the physical base backup (base/) and manifest.json.
    backup_dir: str
    # Directory holding the live cluster's WAL archive (read-only source).
    wal_archive_dir: str
    # Scratch directory for the isolated throwaway instance. A fixed path so
    # a leftover instance can be found and cleaned after a service restart.
    recovery_work_dir: str
    # Bin directory of the PostgreSQL 16 installation used for the throwaway
    # instance (must match the base backup's major version).
    recovery_pg_bin: str
    # Port of the throwaway instance (unix socket only, inside the work dir).
    recovery_instance_port: int
    # How long to wait for the throwaway instance to reach the restore point.
    recovery_ready_timeout_seconds: float
    # Overall budget for one verification run.
    recovery_verify_timeout_seconds: float
    # How long to wait for the throwaway instance to stop.
    recovery_stop_timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get(
                "DATABASE_URL", "postgresql://drill:drill@localhost:5432/drill"
            ),
            session_prefix=os.environ.get("DRILL_SESSION_PREFIX", "lockdrill"),
            connect_timeout=_int_env("DB_CONNECT_TIMEOUT", 5),
            block_confirm_seconds=_float_env("BLOCK_CONFIRM_SECONDS", 5.0),
            release_wait_seconds=_float_env("RELEASE_WAIT_SECONDS", 10.0),
            refused_wait_seconds=_float_env("REFUSED_WAIT_SECONDS", 2.0),
            drill_ttl_seconds=_float_env("DRILL_TTL_SECONDS", 1800.0),
            backup_dir=os.environ.get("BACKUP_DIR", "/backup"),
            wal_archive_dir=os.environ.get("WAL_ARCHIVE_DIR", "/walarchive"),
            recovery_work_dir=os.environ.get(
                "RECOVERY_WORK_DIR", "/tmp/recovery-verify"
            ),
            recovery_pg_bin=os.environ.get(
                "RECOVERY_PG_BIN", "/usr/lib/postgresql/16/bin"
            ),
            recovery_instance_port=_int_env("RECOVERY_INSTANCE_PORT", 54329),
            recovery_ready_timeout_seconds=_float_env("RECOVERY_READY_TIMEOUT", 60.0),
            recovery_verify_timeout_seconds=_float_env("RECOVERY_VERIFY_TIMEOUT", 150.0),
            recovery_stop_timeout_seconds=_float_env("RECOVERY_STOP_TIMEOUT", 30.0),
        )


settings = Settings.from_env()
