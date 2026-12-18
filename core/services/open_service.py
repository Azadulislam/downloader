"""Open files and folders with the operating system's default handler.

This application runs locally for a single user, so "opening" a downloaded file
or its folder means handing the path to the native file manager. The path must
already have been validated (see :mod:`downloads.services.paths`) to live inside
an allowed download root; ``shell=True`` is never used.
"""

from __future__ import annotations

import logging
import os
import platform
import subprocess
from pathlib import Path

from django.http import JsonResponse

logger = logging.getLogger("downloads")


def open_path(path: Path, *, is_directory: bool) -> JsonResponse:
    """Open ``path`` with the native file manager / default application."""
    try:
        if platform.system() == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]  # Windows only
        elif platform.system() == "Darwin":  # pragma: no cover - macOS
            subprocess.run(["open", str(path)], check=False)
        else:  # pragma: no cover - Linux
            subprocess.run(["xdg-open", str(path)], check=False)
    except OSError as exc:
        logger.warning("Could not open %s: %s", path, exc)
        return JsonResponse({"ok": False, "error": f"Could not open: {exc}"}, status=500)
    kind = "directory" if is_directory else "file"
    return JsonResponse({"ok": True, "opened": kind, "path": str(path)})
