"""Playlist metadata extraction using yt-dlp flat (lightweight) extraction.

Playlists can be very large, so this module never triggers a full per-video
metadata extraction. It requests a flat listing (id, title, duration only) and
caps the number of entries returned to keep the request fast.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from downloader.services.youtube_service import (
    MetadataError,
    _base_ydl_options,
    _format_duration,
)

logger = logging.getLogger("downloader")

DEFAULT_PLAYLIST_LIMIT = 100


def _thumbnail_for(entry: dict[str, Any]) -> Optional[str]:
    thumbs = entry.get("thumbnails") or []
    if thumbs:
        # Flat extraction may still return a list of thumbnails.
        return thumbs[-1].get("url")
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    video_id = entry.get("id")
    if video_id:
        return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"
    return None


def _normalise_entry(entry: Optional[dict[str, Any]], index: int) -> dict[str, Any]:
    if not entry:
        return {
            "index": index + 1,
            "id": None,
            "title": "Unavailable video",
            "url": None,
            "duration": None,
            "duration_string": "",
            "thumbnail": None,
            "available": False,
        }
    video_id = entry.get("id")
    entry_url = entry.get("url") or entry.get("webpage_url")
    if not entry_url and video_id:
        entry_url = f"https://www.youtube.com/watch?v={video_id}"
    duration = entry.get("duration")
    return {
        "index": index + 1,
        "id": video_id,
        "title": entry.get("title") or "Untitled",
        "url": entry_url,
        "duration": duration,
        "duration_string": _format_duration(duration),
        "thumbnail": _thumbnail_for(entry),
        "available": bool(video_id),
    }


def extract_playlist(url: str, limit: int = DEFAULT_PLAYLIST_LIMIT) -> dict[str, Any]:
    """Return lightweight metadata for a playlist.

    Only the first ``limit`` entries are described in detail. ``video_count``
    always reflects the real number of videos, and ``truncated`` indicates
    whether the entry list was capped.
    """
    import yt_dlp  # local import keeps module import light

    options = _base_ydl_options()
    options.update(
        {
            "noplaylist": False,
            "extract_flat": "in_playlist",
            "skip_download": True,
        }
    )
    if limit and limit > 0:
        options["playlistend"] = limit

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        message = str(exc).replace("ERROR:", "").strip()
        raise MetadataError(message or "Failed to read playlist metadata.") from exc
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Unexpected error extracting playlist %s", url)
        raise MetadataError(f"Unexpected error while reading playlist: {exc}") from exc

    if info is None:
        raise MetadataError("YouTube did not return any playlist metadata.")

    # A playlist URL that resolves to a single video.
    if info.get("_type") != "playlist" and not info.get("entries"):
        return {
            "type": "video",
            "id": info.get("id"),
            "title": info.get("title"),
            "webpage_url": info.get("webpage_url") or url,
        }

    raw_entries = list(info.get("entries") or [])
    entries = [_normalise_entry(entry, i) for i, entry in enumerate(raw_entries)]
    real_count = info.get("playlist_count") or len(entries)

    return {
        "type": "playlist",
        "id": info.get("id"),
        "title": info.get("title") or "Playlist",
        "uploader": info.get("uploader") or info.get("channel"),
        "webpage_url": info.get("webpage_url") or url,
        "video_count": real_count,
        "loaded_count": len(entries),
        "truncated": bool(limit and real_count > len(entries)),
        "entries": entries,
    }
