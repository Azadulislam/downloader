"""Template context processors for shared UI data."""

from __future__ import annotations

import logging

from django.http import HttpRequest

from core.models import Setting
from core.services.environment_service import get_environment_report

logger = logging.getLogger("core")

APP_NAME = "YouTube Downloader"
APP_VERSION = "1.0.0"


def app_context(request: HttpRequest) -> dict[str, object]:
    """Expose application settings and tool status to every template."""
    setting = None
    try:
        setting = Setting.load()
    except Exception as exc:  # pragma: no cover - e.g. before migrations run
        logger.debug("Settings unavailable: %s", exc)

    override = setting.ffmpeg_path if setting and setting.ffmpeg_path else None
    try:
        environment = get_environment_report(ffmpeg_override=override)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Environment probe failed: %s", exc)
        environment = None

    return {
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
        "app_settings": setting,
        "environment": environment,
    }
