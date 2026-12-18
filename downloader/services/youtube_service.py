"""URL validation and YouTube metadata extraction.

All yt-dlp interaction for *metadata* lives here. Nothing in this module ever
downloads media; ``skip_download`` is always enabled. Downloading is handled by
``downloads.services.download_service``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from django.conf import settings

logger = logging.getLogger("downloader")

# Only these hosts are accepted. Anything else is rejected before we ever call
# yt-dlp, which prevents the app from being used to fetch arbitrary URLs.
_ALLOWED_HOSTS = {
    "youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
}

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PATH_VIDEO_PREFIXES = ("/shorts/", "/embed/", "/live/", "/v/")


class UrlValidationError(ValueError):
    """Raised when a submitted URL is not an accepted YouTube URL."""


class MetadataError(RuntimeError):
    """Raised when metadata extraction fails for a valid YouTube URL."""


@dataclass
class UrlInfo:
    """Parsed information about a submitted YouTube URL."""

    url: str
    kind: str  # "video" or "playlist"
    video_id: Optional[str] = None
    playlist_id: Optional[str] = None

    @property
    def canonical_video_url(self) -> Optional[str]:
        if self.video_id:
            return f"https://www.youtube.com/watch?v={self.video_id}"
        return None


def _normalise_host(host: str) -> str:
    host = host.lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def parse_url(url: str) -> UrlInfo:
    """Validate a YouTube URL and classify it as a video or a playlist.

    Raises :class:`UrlValidationError` for anything that is not a supported,
    well-formed YouTube URL (including non-http(s) schemes).
    """
    if not url or not isinstance(url, str):
        raise UrlValidationError("Please provide a YouTube URL.")

    candidate = url.strip()
    parts = urlsplit(candidate)
    if parts.scheme not in {"http", "https"}:
        raise UrlValidationError("Only http(s) YouTube URLs are supported.")
    if not parts.netloc:
        raise UrlValidationError("The URL is missing a host name.")

    host = _normalise_host(parts.hostname or "")
    if host not in _ALLOWED_HOSTS:
        raise UrlValidationError(
            "Only YouTube URLs are supported (youtube.com, youtu.be, music.youtube.com)."
        )

    query = parse_qs(parts.query)
    list_id = (query.get("list") or [None])[0]
    v_param = (query.get("v") or [None])[0]
    path = parts.path.rstrip("/")

    video_id: Optional[str] = None
    if v_param and _VIDEO_ID_RE.match(v_param):
        video_id = v_param
    elif host == "youtu.be" and path and _VIDEO_ID_RE.match(path.lstrip("/")):
        video_id = path.lstrip("/")
    else:
        for prefix in _PATH_VIDEO_PREFIXES:
            if path.startswith(prefix.rstrip("/")):
                tail = path[len(prefix.rstrip("/")) :].lstrip("/")
                if tail and _VIDEO_ID_RE.match(tail):
                    video_id = tail
                break

    is_playlist_path = path.startswith("/playlist") or path.startswith("/channel") or path.endswith("/videos")
    if list_id and not video_id:
        return UrlInfo(url=candidate, kind="playlist", playlist_id=list_id)
    if is_playlist_path and list_id:
        return UrlInfo(url=candidate, kind="playlist", playlist_id=list_id)
    if video_id:
        return UrlInfo(url=candidate, kind="video", video_id=video_id, playlist_id=list_id)
    if list_id:
        return UrlInfo(url=candidate, kind="playlist", playlist_id=list_id)
    raise UrlValidationError("Could not recognise this as a YouTube video or playlist URL.")


def _base_ydl_options() -> dict[str, Any]:
    """Common read-only yt-dlp options for metadata extraction."""
    return {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": settings.YTDLP_SOCKET_TIMEOUT,
        "nocheckcertificate": False,
        "logger": _YdlLogger(),
        # Never attempt to download DRM protected streams.
        "allow_unplayable_formats": False,
    }


class _YdlLogger:
    """Minimal yt-dlp logger that forwards messages to our logger."""

    def debug(self, msg: str) -> None:  # pragma: no cover - noisy
        if msg and not msg.startswith("[debug]"):
            logger.debug(msg)

    def warning(self, msg: str) -> None:
        logger.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        logger.warning("yt-dlp error: %s", msg)


def extract_video_info(url: str, *, playlist_id: Optional[str] = None) -> dict[str, Any]:
    """Extract full metadata for a single video without downloading it."""
    import yt_dlp  # local import keeps module import light

    options = _base_ydl_options()
    options["noplaylist"] = True
    target = url
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise MetadataError(_clean_error(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Unexpected error extracting %s", url)
        raise MetadataError(f"Unexpected error while reading video metadata: {exc}") from exc

    if info is None:
        raise MetadataError("YouTube did not return any metadata for this video.")
    if info.get("_type") == "playlist" and info.get("entries"):
        info = info["entries"][0]

    from downloader.services import format_service

    result = {
        "type": "video",
        "id": info.get("id"),
        "title": info.get("title"),
        "description": (info.get("description") or "")[:500],
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "duration_string": _format_duration(info.get("duration")),
        "uploader": info.get("uploader") or info.get("channel"),
        "view_count": info.get("view_count"),
        "webpage_url": info.get("webpage_url") or url,
        "availability": info.get("availability"),
        "is_live": info.get("is_live", False),
        "playlist_id": playlist_id,
        "formats": format_service.build_format_options(info),
        "presets": format_service.build_presets(info),
        "extensions": sorted(
            {fmt["ext"] for fmt in format_service.build_format_options(info) if fmt.get("ext")}
        ),
        "resolutions": sorted(
            {
                fmt["height"]
                for fmt in format_service.build_format_options(info)
                if fmt.get("height")
            },
            reverse=True,
        ),
    }
    return result


def _format_duration(seconds: Optional[int]) -> str:
    """Format a duration in seconds as ``H:MM:SS`` or ``M:SS``."""
    if not seconds and seconds != 0:
        return ""
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _clean_error(exc: Exception) -> str:
    """Turn a yt-dlp exception into a concise, user-facing message."""
    message = str(exc)
    message = re.sub(r"^ERROR:\s*", "", message)
    if "Private video" in message:
        return "This video is private and cannot be accessed."
    if "Video unavailable" in message or "This video is not available" in message:
        return "This video is unavailable."
    if "members-only" in message.lower():
        return "This video is restricted to channel members."
    if "age" in message.lower() and "confirm" in message.lower():
        return "This video is age-restricted and requires sign-in."
    return message.strip() or "Failed to read video metadata."
