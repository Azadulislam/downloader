"""Database models for downloads and download history."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from django.db import models


class DownloadStatus(models.TextChoices):
    """Lifecycle states of a download task."""

    QUEUED = "queued", "Queued"
    DOWNLOADING = "downloading", "Downloading"
    PROCESSING = "processing", "Processing"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"


class DownloadKind(models.TextChoices):
    """Whether a task targets a single video or a playlist."""

    VIDEO = "video", "Video"
    PLAYLIST = "playlist", "Playlist"


class Download(models.Model):
    """Persistent record of a download task (also serves as history)."""

    task_id = models.CharField(max_length=64, unique=True, db_index=True)
    kind = models.CharField(max_length=16, choices=DownloadKind.choices, default=DownloadKind.VIDEO)
    url = models.CharField(max_length=1000)
    title = models.CharField(max_length=500, blank=True, default="")
    playlist_title = models.CharField(max_length=500, blank=True, default="")
    output_path = models.CharField(max_length=1000, blank=True, default="")
    output_directory = models.CharField(max_length=1000, blank=True, default="")
    format_selector = models.CharField(max_length=255, blank=True, default="")
    quality = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=DownloadStatus.choices,
        default=DownloadStatus.QUEUED,
        db_index=True,
    )
    concurrency = models.PositiveSmallIntegerField(default=2)
    retry_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="retries",
    )
    total_videos = models.PositiveIntegerField(default=1)
    completed_videos = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True, default="")
    # Only the *failed* videos of a playlist are stored (small, needed so failed
    # items can be retried without re-downloading everything).
    failed_items = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.task_id} [{self.status}] {self.title or self.url}"

    def get_failed_items(self) -> list[dict[str, str]]:
        """Return the list of videos that failed within a playlist task."""
        if not self.failed_items:
            return []
        import json

        try:
            data = json.loads(self.failed_items)
        except (ValueError, TypeError):
            return []
        return data if isinstance(data, list) else []

    def set_failed_items(self, items: list[dict[str, str]]) -> None:
        import json

        self.failed_items = json.dumps(items, ensure_ascii=False) if items else ""

    @property
    def is_finished(self) -> bool:
        return self.status in {
            DownloadStatus.COMPLETED,
            DownloadStatus.FAILED,
            DownloadStatus.CANCELLED,
        }

    @property
    def file_path(self) -> Optional[Path]:
        """The primary downloaded file, if it exists on disk."""
        if not self.output_path:
            return None
        path = Path(self.output_path)
        return path if path.exists() and path.is_file() else None

    @property
    def directory(self) -> Optional[Path]:
        """Directory containing the output (a folder for playlists)."""
        if not self.output_path:
            return None
        path = Path(self.output_path)
        candidate = path if path.is_dir() else path.parent
        return candidate if candidate.exists() else None

    @property
    def filesize_display(self) -> str:
        """Human readable size of the downloaded file when available."""
        from downloads.services.progress_service import human_bytes

        path = self.file_path
        if not path:
            return ""
        try:
            return human_bytes(path.stat().st_size)
        except OSError:  # pragma: no cover - race with file deletion
            return ""
