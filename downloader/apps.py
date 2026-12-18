"""App configuration for the downloader application."""

from __future__ import annotations

from django.apps import AppConfig


class DownloaderConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "downloader"
    verbose_name = "Downloader"
