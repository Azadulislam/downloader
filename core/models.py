"""Core models: a single-row application settings record."""

from __future__ import annotations

from django.conf import settings as django_settings
from django.db import models


def _default_output_directory() -> str:
    """Default download directory defined in settings."""
    return str(django_settings.DOWNLOAD_ROOT)


class Setting(models.Model):
    """Persisted, single-row application settings.

    Only one row ever exists (``pk=1``) which keeps the schema simple and
    avoids storing redundant configuration.
    """

    output_directory = models.CharField(
        max_length=500,
        default=_default_output_directory,
        help_text="Folder where downloaded files are stored.",
    )
    default_quality = models.CharField(
        max_length=32,
        default="best",
        help_text="Default format preset used when starting a download.",
    )
    max_concurrent = models.PositiveSmallIntegerField(
        default=1,
        help_text="Number of downloads processed at the same time.",
    )
    ffmpeg_path = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Optional explicit path to the FFmpeg executable.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Setting"
        verbose_name_plural = "Settings"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return "Application settings"

    def save(self, *args, **kwargs) -> None:
        """Enforce a single settings row."""
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "Setting":
        """Return the settings row, creating it on first access."""
        setting, _ = cls.objects.get_or_create(pk=1)
        return setting
