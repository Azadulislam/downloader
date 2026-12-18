"""Format listing, quality presets and selector resolution.

Everything here is derived from the format list that yt-dlp returns for a
specific video. Format IDs are never hard-coded: presets use resolution/ext
based selectors and the UI exposes the concrete formats returned by yt-dlp.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Resolution presets.
#
# Every alternative inside a preset selector describes the *same* quality, so
# yt-dlp can never silently fall back to an unrelated format: the exact height
# is required and, when nothing matches, yt-dlp raises "Requested format is not
# available" which we turn into a clear, actionable message. The ``height`` key
# is only used to compute per-video availability for the UI.
PRESET_DEFINITIONS: list[dict[str, Any]] = [
    {
        "key": "best",
        "label": "Best available quality",
        "description": "Highest quality video merged with the best audio (FFmpeg required).",
        "selector": "bestvideo+bestaudio/best",
        "audio_only": False,
    },
    {
        "key": "best_mp4",
        "label": "Best MP4-compatible quality",
        "description": "Best MP4 video with M4A audio for maximum compatibility.",
        "selector": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio/best[ext=mp4]",
        "audio_only": False,
    },
    {
        "key": "1080p",
        "label": "1080p",
        "description": "1080p video merged with the best audio.",
        "selector": "bestvideo[height=1080]+bestaudio/best[height=1080]",
        "audio_only": False,
        "height": 1080,
    },
    {
        "key": "720p",
        "label": "720p",
        "description": "720p video merged with the best audio.",
        "selector": "bestvideo[height=720]+bestaudio/best[height=720]",
        "audio_only": False,
        "height": 720,
    },
    {
        "key": "480p",
        "label": "480p",
        "description": "480p video merged with the best audio.",
        "selector": "bestvideo[height=480]+bestaudio/best[height=480]",
        "audio_only": False,
        "height": 480,
    },
    {
        "key": "360p",
        "label": "360p",
        "description": "360p video merged with the best audio.",
        "selector": "bestvideo[height=360]+bestaudio/best[height=360]",
        "audio_only": False,
        "height": 360,
    },
    {
        "key": "audio",
        "label": "Audio only",
        "description": "Best available audio stream.",
        "selector": "bestaudio/best",
        "audio_only": True,
    },
]

PRESET_KEYS = {preset["key"] for preset in PRESET_DEFINITIONS}

# yt-dlp format ids (e.g. "137", "sb0", "233-1") are alphanumeric with dots,
# dashes or underscores. Anything else is rejected so a user-supplied value can
# never be interpreted as a format *selector* or inject extra filter syntax.
_FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class FormatSelectionError(ValueError):
    """Raised when a requested format or preset cannot be resolved."""


@dataclass
class FormatChoice:
    """Resolved format selection ready to be passed to yt-dlp."""

    selector: str
    label: str
    audio_only: bool = False
    merge_required: bool = False
    format_id: Optional[str] = None


def human_bytes(size: Optional[float]) -> str:
    """Return a compact human readable size string, or an empty string."""
    if not size:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _filesize(fmt: dict[str, Any]) -> Optional[float]:
    return fmt.get("filesize") or fmt.get("filesize_approx")


def _is_storyboard(fmt: dict[str, Any]) -> bool:
    note = (fmt.get("format_note") or "").lower()
    if "storyboard" in note:
        return True
    if fmt.get("ext") == "mhtml":
        return True
    return fmt.get("vcodec") == "none" and fmt.get("acodec") == "none"


def _classify(vcodec: str, acodec: str) -> str:
    has_video = vcodec not in ("none", None)
    has_audio = acodec not in ("none", None)
    if has_video and has_audio:
        return "video+audio"
    if has_video:
        return "video only"
    if has_audio:
        return "audio only"
    return "unknown"


def _resolution_label(fmt: dict[str, Any]) -> str:
    height = fmt.get("height")
    if height:
        label = f"{height}p"
        fps = fmt.get("fps")
        if fps:
            label += f"{int(fps)}"
        return label
    if fmt.get("acodec") not in ("none", None) and fmt.get("vcodec") in ("none", None):
        abr = fmt.get("abr")
        return f"audio {int(abr)}kbps" if abr else "audio"
    return "unknown"


def normalise_format(fmt: dict[str, Any]) -> dict[str, Any]:
    """Convert a raw yt-dlp format dict into a UI friendly structure."""
    vcodec = fmt.get("vcodec") or "none"
    acodec = fmt.get("acodec") or "none"
    size = _filesize(fmt)
    return {
        "format_id": str(fmt.get("format_id")),
        "ext": fmt.get("ext"),
        "resolution": _resolution_label(fmt),
        "height": fmt.get("height"),
        "width": fmt.get("width"),
        "fps": fmt.get("fps"),
        "vcodec": None if vcodec == "none" else vcodec,
        "acodec": None if acodec == "none" else acodec,
        "filesize": size,
        "filesize_display": human_bytes(size),
        "has_video": vcodec not in ("none", None),
        "has_audio": acodec not in ("none", None),
        "kind": _classify(vcodec, acodec),
        "tbr": fmt.get("tbr"),
        "abr": fmt.get("abr"),
        "format_note": fmt.get("format_note"),
        "protocol": fmt.get("protocol"),
    }


def build_format_options(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the list of usable formats for a video or playlist entry."""
    formats = []
    for fmt in info.get("formats") or []:
        if not fmt.get("format_id"):
            continue
        if _is_storyboard(fmt):
            continue
        formats.append(normalise_format(fmt))
    formats.sort(key=lambda item: (item["height"] or 0, item["tbr"] or 0), reverse=True)
    return formats


def build_presets(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return presets annotated with availability for this specific video."""
    formats = info.get("formats") or []
    available_heights = {
        fmt.get("height")
        for fmt in formats
        if fmt.get("height") and fmt.get("vcodec") not in ("none", None)
    }
    has_video = any(fmt.get("vcodec") not in ("none", None) for fmt in formats)
    has_audio = any(fmt.get("acodec") not in ("none", None) for fmt in formats)
    has_mp4_video = any(
        fmt.get("vcodec") not in ("none", None) and fmt.get("ext") == "mp4" for fmt in formats
    )

    presets: list[dict[str, Any]] = []
    for definition in PRESET_DEFINITIONS:
        preset = dict(definition)
        key = preset["key"]
        if key == "best":
            available = has_video or has_audio
        elif key == "best_mp4":
            available = has_mp4_video
        elif key == "audio":
            available = has_audio
        else:
            available = preset.get("height") in available_heights
        preset["available"] = bool(available)
        if not available:
            preset["note"] = "Not available for this video"
        presets.append(preset)
    return presets


def validate_format_id(value: Any, *, what: str = "format") -> str:
    """Validate a user supplied yt-dlp format id.

    Only plain ids are accepted. Anything containing selector syntax (``+``,
    ``[``, ``/``, ``*``, `` `` …) is rejected so a request can never smuggle
    arbitrary format selectors into yt-dlp.
    """
    text = str(value or "").strip()
    if not text:
        raise FormatSelectionError(f"No {what} was selected.")
    if not _FORMAT_ID_RE.match(text):
        raise FormatSelectionError(f"{text!r} is not a valid {what} identifier.")
    return text


def merge_selector(video_format_id: Any, audio_format_id: Any = None) -> str:
    """Compose a ``video+audio`` selector for a video-only format.

    When no audio format is chosen the best available audio is merged in, which
    is what the UI labels "best available audio (recommended)".
    """
    video = validate_format_id(video_format_id, what="video format")
    if audio_format_id:
        audio = validate_format_id(audio_format_id, what="audio format")
        return f"{video}+{audio}"
    return f"{video}+bestaudio"


def resolve_choice(choice: dict[str, Any], info: dict[str, Any]) -> FormatChoice:
    """Resolve a user selection into a yt-dlp format selector.

    ``choice`` is either ``{"mode": "preset", "preset": "<key>"}`` or
    ``{"mode": "format", "format_id": "<id>", "audio_format_id": "<id>"}``.
    A specific video-only format is merged with the chosen audio format (or the
    best available audio) using FFmpeg.
    """
    mode = (choice or {}).get("mode")
    formats = info.get("formats") or []

    if mode == "preset":
        key = choice.get("preset")
        definition = next((p for p in PRESET_DEFINITIONS if p["key"] == key), None)
        if definition is None:
            raise FormatSelectionError(f"Unknown quality preset: {key!r}.")
        return FormatChoice(
            selector=definition["selector"],
            label=definition["label"],
            audio_only=definition.get("audio_only", False),
            merge_required=not definition.get("audio_only", False),
        )

    if mode == "format":
        format_id = validate_format_id(choice.get("format_id"), what="video format")
        match = next((f for f in formats if str(f.get("format_id")) == format_id), None)
        if match is None:
            raise FormatSelectionError(f"Format {format_id!r} is not available for this video.")
        normalised = normalise_format(match)
        if normalised["has_audio"]:
            return FormatChoice(
                selector=format_id,
                label=f"{normalised['resolution']} {normalised['ext']} ({format_id})",
                audio_only=not normalised["has_video"],
                merge_required=False,
                format_id=format_id,
            )

        requested_audio = choice.get("audio_format_id")
        if requested_audio:
            audio_match = next(
                (f for f in formats if str(f.get("format_id")) == str(requested_audio).strip()), None
            )
            if audio_match is None:
                raise FormatSelectionError(
                    f"Audio format {requested_audio!r} is not available for this video."
                )
            if not normalise_format(audio_match)["has_audio"]:
                raise FormatSelectionError(f"Format {requested_audio!r} does not contain audio.")

        selector = merge_selector(format_id, requested_audio)
        return FormatChoice(
            selector=selector,
            label=f"{normalised['resolution']} {normalised['ext']} ({format_id})",
            audio_only=False,
            merge_required=True,
            format_id=format_id,
        )

    raise FormatSelectionError("A format or quality preset is required.")
