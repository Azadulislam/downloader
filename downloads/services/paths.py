"""Filesystem path validation for downloads.

All output paths and any path that will be opened on the user's machine are
validated to be inside one of the configured allowed roots. This prevents path
traversal and arbitrary filesystem access.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable

from django.conf import settings

logger = logging.getLogger("downloads")

# Characters Windows forbids in file/folder names, plus control characters.
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TRAILING_DOTS_SPACES = re.compile(r"[ .]+$")
_WHITESPACE_RUN = re.compile(r"\s+")
# Keep well under the 255-character component limit, with room for the
# " (1234)" uniqueness suffix.
_MAX_FOLDER_NAME_LENGTH = 120
# Windows reserves these names (with or without an extension) for devices.
_RESERVED_FOLDER_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class InvalidPathError(ValueError):
    """Raised when a path is missing, malformed or outside the allowed roots."""


def get_allowed_roots() -> list[Path]:
    """Return the resolved list of directories downloads may be written to."""
    roots: Iterable[Path] = getattr(settings, "ALLOWED_DOWNLOAD_ROOTS", [])
    return [Path(root).expanduser().resolve() for root in roots]


def default_download_root() -> Path:
    """The default (and always allowed) download directory."""
    root = Path(settings.DOWNLOAD_ROOT).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def is_within(path: Path, root: Path) -> bool:
    """True when ``path`` equals or lives underneath ``root``."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _ensure_allowed(path: Path) -> None:
    roots = get_allowed_roots()
    if not any(is_within(path, root) for root in roots):
        allowed = ", ".join(str(root) for root in roots) or "(none configured)"
        raise InvalidPathError(
            f"'{path}' is outside the allowed download directories. Allowed: {allowed}"
        )


def validate_output_directory(raw: str, *, create: bool = True) -> Path:
    """Validate and optionally create an output directory.

    The path must be absolute, must not escape the allowed roots via ``..`` and
    must be a directory (created on demand when ``create`` is true).
    """
    if not raw or not str(raw).strip():
        raise InvalidPathError("An output directory is required.")

    candidate = Path(str(raw).strip()).expanduser()
    if not candidate.is_absolute():
        candidate = default_download_root() / candidate

    resolved = candidate.resolve()
    _ensure_allowed(resolved)

    if resolved.exists() and not resolved.is_dir():
        raise InvalidPathError(f"'{resolved}' exists but is not a directory.")

    if not resolved.exists():
        if not create:
            raise InvalidPathError(f"Directory '{resolved}' does not exist.")
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InvalidPathError(f"Could not create '{resolved}': {exc}") from exc

    return resolved


def resolve_output_directory(raw: str | None) -> Path:
    """Return a valid output directory, falling back to the default root."""
    if not raw:
        return default_download_root()
    try:
        return validate_output_directory(raw, create=True)
    except InvalidPathError as exc:
        logger.warning("Falling back to default output directory: %s", exc)
        return default_download_root()


def validate_existing_file(raw: str) -> Path:
    """Validate that a path points at an existing file inside an allowed root."""
    if not raw:
        raise InvalidPathError("No file path provided.")
    path = Path(str(raw)).expanduser().resolve()
    _ensure_allowed(path)
    if not path.is_file():
        raise InvalidPathError(f"'{path}' is not an existing file.")
    return path


def validate_existing_directory(raw: str) -> Path:
    """Validate that a path points at an existing directory inside a root."""
    if not raw:
        raise InvalidPathError("No directory path provided.")
    path = Path(str(raw)).expanduser().resolve()
    _ensure_allowed(path)
    if not path.is_dir():
        raise InvalidPathError(f"'{path}' is not an existing directory.")
    return path


def list_subdirectories(raw: str | None = None) -> list[dict[str, str]]:
    """List immediate subdirectories of a valid (allowed) directory.

    Used by the UI so users can pick an output folder without typing a path.
    """
    if raw:
        try:
            base = validate_output_directory(raw, create=True)
        except InvalidPathError:
            base = default_download_root()
    else:
        base = default_download_root()

    entries = [{"name": base.name or str(base), "path": str(base), "current": True}]
    try:
        for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.name.startswith("."):
                entries.append({"name": child.name, "path": str(child), "current": False})
    except OSError as exc:  # pragma: no cover - defensive
        logger.warning("Could not list '%s': %s", base, exc)
    return entries


def sanitize_folder_name(title: str, *, fallback: str = "Playlist") -> str:
    """Return a Windows-safe folder name derived from a playlist title.

    Invalid filename characters are replaced, trailing dots/spaces removed
    (Windows forbids them), reserved device names prefixed, whitespace
    collapsed and overly long titles truncated. An empty/blank title falls back
    to ``fallback``. The result is always a single path component (no
    separators), so it can never escape a parent directory.
    """
    name = _INVALID_FILENAME_CHARS.sub("_", str(title or ""))
    name = _WHITESPACE_RUN.sub(" ", name).strip()
    name = _TRAILING_DOTS_SPACES.sub("", name)
    if not name:
        return fallback

    if name.split(".")[0].strip().lower() in _RESERVED_FOLDER_NAMES:
        name = f"_{name}"

    if len(name) > _MAX_FOLDER_NAME_LENGTH:
        name = _TRAILING_DOTS_SPACES.sub("", name[:_MAX_FOLDER_NAME_LENGTH]).strip()
    return name or fallback


def create_playlist_directory(base_dir: str | Path, playlist_title: str) -> Path:
    """Create a unique destination folder for a playlist inside ``base_dir``.

    The folder name is derived from the playlist title (sanitized for Windows).
    When a folder with that name already exists a numeric suffix is appended
    (``Title (2)``, ``Title (3)``, ...) so an existing playlist is never
    overwritten. Creation uses ``mkdir(exist_ok=False)`` so concurrent workers
    cannot claim the same name.

    Returns the resolved path of the newly created folder, which is guaranteed
    to live inside ``base_dir`` (and therefore inside an allowed root).
    """
    base = Path(base_dir).expanduser().resolve()
    _ensure_allowed(base)
    if base.exists() and not base.is_dir():
        raise InvalidPathError(f"'{base}' exists but is not a directory.")
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InvalidPathError(f"Could not create '{base}': {exc}") from exc

    stem = sanitize_folder_name(playlist_title)
    suffix = 1
    while True:
        name = stem if suffix == 1 else f"{stem} ({suffix})"
        candidate = (base / name).resolve()
        if not is_within(candidate, base):
            # Defense in depth: a single sanitized component cannot escape, but
            # never allow a playlist folder outside the configured base.
            raise InvalidPathError(f"Playlist folder '{name}' would escape '{base}'.")
        try:
            candidate.mkdir(exist_ok=False)
            return candidate
        except FileExistsError:
            suffix += 1
            if suffix > 10_000:  # pragma: no cover - absurd guard
                raise InvalidPathError("Could not find a unique playlist folder name.")
        except OSError as exc:
            raise InvalidPathError(f"Could not create '{candidate}': {exc}") from exc
