"""Helpers for turning raw yt-dlp progress data into UI friendly values."""

from __future__ import annotations

from typing import Any, Optional

from downloader.services.format_service import human_bytes

__all__ = [
    "human_bytes",
    "human_speed",
    "human_eta",
    "snapshot_from_hook",
    "compute_percentage",
]

# Progress is capped below 100% until yt-dlp reports the download as finished,
# so the bar never shows complete while work (e.g. merging) is still running.
_MAX_IN_PROGRESS = 99.9


def human_speed(value: Optional[float]) -> Optional[str]:
    """Format a bytes/second value, e.g. ``4.2 MB/s``."""
    if not value or value <= 0:
        return None
    return f"{human_bytes(value)}/s"


def human_eta(seconds: Optional[float]) -> Optional[str]:
    """Format a remaining-time value in seconds, e.g. ``1m 20s``."""
    if seconds is None:
        return None
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    if total < 0:
        return None
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def compute_percentage(downloaded: Optional[float], total: Optional[float]) -> Optional[float]:
    """Return a 0-100 percentage, or ``None`` when the total is unknown.

    No value is fabricated: if the total size is unknown and no fragment
    information exists the percentage stays ``None``.
    """
    if not total or not downloaded:
        return None
    try:
        percent = float(downloaded) / float(total) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return max(0.0, min(_MAX_IN_PROGRESS, percent))


def snapshot_from_hook(data: dict[str, Any]) -> dict[str, Any]:
    """Normalise a yt-dlp progress-hook dict into a compact snapshot."""
    downloaded = data.get("downloaded_bytes") or 0
    total = data.get("total_bytes") or data.get("total_bytes_estimate")

    percentage = compute_percentage(downloaded, total)
    if percentage is None:
        fragment_index = data.get("fragment_index")
        fragment_count = data.get("fragment_count")
        if fragment_index and fragment_count:
            percentage = compute_percentage(fragment_index, fragment_count)

    status = data.get("status")
    if status == "finished":
        percentage = 100.0

    return {
        "status": status,
        "downloaded_bytes": downloaded,
        "total_bytes": total,
        "percentage": percentage,
        "speed": human_speed(data.get("speed")),
        "eta": human_eta(data.get("eta")),
        "filename": data.get("filename"),
    }
