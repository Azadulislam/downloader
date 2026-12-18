"""Detect external tool availability (FFmpeg, yt-dlp, JavaScript runtimes).

The downloader relies on FFmpeg to merge separate video and audio streams and
on a JavaScript runtime for some YouTube formats. This module probes the local
machine and reports clear, actionable status so the UI can show setup errors
instead of failing with an obscure traceback.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("core")

# How long a cached probe result stays valid (seconds).
_CACHE_TTL = 60.0
_cache: dict[str, "EnvironmentReport"] = {}


@dataclass
class ToolStatus:
    """State of a single external tool."""

    name: str
    available: bool = False
    path: Optional[str] = None
    version: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class EnvironmentReport:
    """Aggregated state of all external tools the app depends on."""

    ffmpeg: ToolStatus
    yt_dlp: ToolStatus
    js_runtime: ToolStatus
    checked_at: float = field(default_factory=time.time)

    @property
    def merge_ready(self) -> bool:
        """True when streams can be merged (FFmpeg present)."""
        return self.ffmpeg.available

    def to_dict(self) -> dict[str, object]:
        return {
            "ffmpeg": self.ffmpeg.to_dict(),
            "yt_dlp": self.yt_dlp.to_dict(),
            "js_runtime": self.js_runtime.to_dict(),
            "merge_ready": self.merge_ready,
            "checked_at": self.checked_at,
        }


def _run_version(executable: str, args: list[str], timeout: int = 8) -> Optional[str]:
    """Run ``executable args`` and return the first line of stdout.

    Uses an argument list (never ``shell=True``) and a hard timeout so a
    misbehaving binary cannot hang the request.
    """
    try:
        completed = subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        logger.debug("Failed to run %s: %s", executable, exc)
        return None
    output = (completed.stdout or completed.stderr or "").strip()
    return output.splitlines()[0].strip() if output else None


def _candidate_ffmpeg_paths(override: Optional[str] = None) -> list[str]:
    """Return plausible FFmpeg executable locations on Windows."""
    candidates: list[str] = []
    if override:
        candidates.append(override)
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    home = Path.home()
    candidates.extend(
        [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
            str(Path.home() / "scoop" / "shims" / "ffmpeg.exe"),
            str(home / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"),
        ]
    )
    return candidates


def detect_ffmpeg(override: Optional[str] = None) -> ToolStatus:
    """Locate FFmpeg and read its version."""
    for candidate in _candidate_ffmpeg_paths(override):
        resolved = Path(candidate)
        if candidate and (resolved.is_file() or shutil.which(candidate)):
            version = _run_version(candidate, ["-version"])
            return ToolStatus(
                name="FFmpeg",
                available=True,
                path=str(resolved if resolved.is_file() else candidate),
                version=version,
                detail="Merging and audio extraction available.",
            )
    return ToolStatus(
        name="FFmpeg",
        available=False,
        detail=(
            "FFmpeg was not found. Install it and add it to PATH (or set an "
            "explicit path in Settings) to merge video and audio streams."
        ),
    )


def detect_yt_dlp() -> ToolStatus:
    """Report the bundled yt-dlp version."""
    try:
        import yt_dlp  # noqa: PLC0415 - lazy import keeps module import cheap

        version = getattr(getattr(yt_dlp, "version", None), "__version__", None)
        return ToolStatus(
            name="yt-dlp",
            available=True,
            path=yt_dlp.__file__,
            version=version,
            detail="yt-dlp Python API is available.",
        )
    except Exception as exc:  # pragma: no cover - environment specific
        logger.error("yt-dlp import failed: %s", exc)
        return ToolStatus(
            name="yt-dlp",
            available=False,
            detail=f"yt-dlp could not be imported: {exc}",
        )


def detect_js_runtime() -> ToolStatus:
    """Detect a JavaScript runtime (needed for some YouTube formats)."""
    for name, args in (("deno", ["--version"]), ("node", ["--version"]), ("bun", ["--version"])):
        found = shutil.which(name)
        if not found:
            continue
        version = _run_version(found, args)
        return ToolStatus(
            name="JavaScript runtime",
            available=True,
            path=found,
            version=f"{name} {version}" if version else name,
            detail=f"{name} detected for yt-dlp JS challenges.",
        )
    return ToolStatus(
        name="JavaScript runtime",
        available=False,
        detail=(
            "No Node.js, Deno or Bun runtime detected. Some YouTube formats "
            "may be unavailable; install Node.js or Deno to improve support."
        ),
    )


def get_environment_report(force: bool = False, ffmpeg_override: Optional[str] = None) -> EnvironmentReport:
    """Return a (cached) probe of the local environment."""
    cache_key = ffmpeg_override or ""
    now = time.time()
    cached = _cache.get(cache_key)
    if cached and not force and (now - cached.checked_at) < _CACHE_TTL:
        return cached

    report = EnvironmentReport(
        ffmpeg=detect_ffmpeg(ffmpeg_override),
        yt_dlp=detect_yt_dlp(),
        js_runtime=detect_js_runtime(),
    )
    _cache[cache_key] = report
    return report
