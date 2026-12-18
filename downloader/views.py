"""Views for URL analysis and the video/playlist pages."""

from __future__ import annotations

import logging
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from core.models import Setting
from core.services.request_utils import read_payload
from downloader.services import format_service, playlist_service, youtube_service
from downloads.services import paths as path_service

logger = logging.getLogger("downloader")


def _read_payload(request: HttpRequest) -> dict[str, Any]:
    return read_payload(request)


@require_GET
def video_page(request: HttpRequest) -> HttpResponse:
    """Single video downloader page."""
    setting = Setting.load()
    presets = format_service.PRESET_DEFINITIONS
    return render(
        request,
        "downloader/video.html",
        {"presets": presets, "default_quality": setting.default_quality},
    )


@require_GET
def playlist_page(request: HttpRequest) -> HttpResponse:
    """Playlist downloader page."""
    setting = Setting.load()
    presets = format_service.PRESET_DEFINITIONS
    return render(
        request,
        "downloader/playlist.html",
        {"presets": presets, "default_quality": setting.default_quality},
    )


@require_POST
def analyze(request: HttpRequest) -> JsonResponse:
    """Analyse a URL and return metadata for a video or playlist."""
    payload = _read_payload(request)
    url = (payload.get("url") or "").strip()

    try:
        url_info = youtube_service.parse_url(url)
    except youtube_service.UrlValidationError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    try:
        if url_info.kind == "playlist":
            try:
                limit = int(payload.get("limit") or playlist_service.DEFAULT_PLAYLIST_LIMIT)
            except (TypeError, ValueError):
                limit = playlist_service.DEFAULT_PLAYLIST_LIMIT
            data = playlist_service.extract_playlist(url_info.url, limit=limit)
        else:
            data = youtube_service.extract_video_info(
                url_info.canonical_video_url or url_info.url,
                playlist_id=url_info.playlist_id,
            )
    except youtube_service.MetadataError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=502)

    # Suggest the folder a playlist will be saved in so the UI can show the
    # destination before the download starts.
    if data.get("type") == "playlist":
        data["suggested_folder"] = path_service.sanitize_folder_name(data.get("title") or "")

    data["ok"] = True
    return JsonResponse(data)
