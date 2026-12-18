"""App configuration for the core application."""

from __future__ import annotations

import logging

from django.apps import AppConfig
from django.db.backends.signals import connection_created

logger = logging.getLogger("core")


def configure_sqlite_connection(sender, connection, **kwargs) -> None:
    """Tune every SQLite connection for concurrent background-thread access.

    Download worker threads write to the same SQLite file as the request
    threads. With SQLite's default rollback journal, two connections upgrading
    a read lock to a write lock can deadlock and SQLite returns ``SQLITE_BUSY``
    immediately (surfaced as "database is locked") instead of waiting.

    Write-Ahead Logging removes that deadlock and lets the busy timeout below
    take effect, so a concurrent writer simply waits for the first to finish.
    """
    if connection.vendor != "sqlite":
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=20000;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
    except Exception:  # pragma: no cover - pragmas are best effort
        logger.debug("Could not apply SQLite pragmas", exc_info=True)


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    verbose_name = "Core"

    def ready(self) -> None:
        connection_created.connect(
            configure_sqlite_connection,
            dispatch_uid="core.configure_sqlite_connection",
        )
