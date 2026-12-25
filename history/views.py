"""Views for download history: list, retry, open and delete records."""

from __future__ import annotations

import logging
from pathlib import Path

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from core.services import open_service
from core.services.request_utils import read_payload
from downloads.models import Download, DownloadKind, DownloadStatus
from downloads.services import download_service, paths as path_service
from downloads.services.download_manager import DuplicateDownloadError

logger = logging.getLogger("downloads")

FILTERS = {
    "all": None,
    "completed": DownloadStatus.COMPLETED,
    "failed": DownloadStatus.FAILED,
    "cancelled": DownloadStatus.CANCELLED,
}


@require_GET
def history_page(request: HttpRequest) -> HttpResponse:
    """History page listing past downloads with optional status filter."""
    active = request.GET.get("status") or "all"
    queryset = Download.objects.all()
    if FILTERS.get(active):
        queryset = queryset.filter(status=FILTERS[active])

    context = {
        "records": queryset[:500],
        "active_filter": active,
        "filters": list(FILTERS.keys()),
        "counts": {
            "all": Download.objects.count(),
            "completed": Download.objects.filter(status=DownloadStatus.COMPLETED).count(),
            "failed": Download.objects.filter(status=DownloadStatus.FAILED).count(),
            "cancelled": Download.objects.filter(status=DownloadStatus.CANCELLED).count(),
        },
    }
    return render(request, "history/history.html", context)


@require_POST
def retry_download(request: HttpRequest, pk: int) -> JsonResponse:
    """Create a new download task based on a history record."""
    record = get_object_or_404(Download, pk=pk)
    try:
        task = download_service.retry_record(record)
    except download_service.TaskRequestError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except DuplicateDownloadError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=409)

    return JsonResponse({"ok": True, "task": task.to_dict()}, status=201)


@require_POST
def delete_record(request: HttpRequest, pk: int) -> JsonResponse:
    """Delete a history record.

    Files are only removed when ``delete_files`` is explicitly confirmed.
    """
    record = get_object_or_404(Download, pk=pk)
    payload = read_payload(request)
    delete_files = str(payload.get("delete_files", "")).lower() in {"1", "true", "yes", "on"}

    file_deleted = False
    file_note = ""
    if delete_files:
        if record.kind == DownloadKind.VIDEO:
            file_path = record.file_path
            if file_path:
                try:
                    file_path.unlink()
                    file_deleted = True
                except OSError as exc:  # pragma: no cover - filesystem specific
                    file_note = f"Could not delete file: {exc}"
        else:
            file_note = "Playlist files were kept because the folder may contain other downloads."

    record.delete()
    return JsonResponse({"ok": True, "file_deleted": file_deleted, "note": file_note})


@require_POST
def open_file(request: HttpRequest, pk: int) -> JsonResponse:
    """Open the downloaded file with the operating system's default program."""
    record = get_object_or_404(Download, pk=pk)
    if not record.output_path:
        return JsonResponse({"ok": False, "error": "No file path is recorded."}, status=400)
    try:
        path = path_service.validate_existing_file(record.output_path)
    except path_service.InvalidPathError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return open_service.open_path(path, is_directory=False)


@require_POST
def open_directory(request: HttpRequest, pk: int) -> JsonResponse:
    """Open the folder containing the downloaded file."""
    record = get_object_or_404(Download, pk=pk)
    directory = record.directory
    if directory is None and record.output_directory:
        directory = Path(record.output_directory)
    if directory is None:
        return JsonResponse({"ok": False, "error": "No directory is recorded."}, status=400)
    try:
        path = path_service.validate_existing_directory(str(directory))
    except path_service.InvalidPathError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return open_service.open_path(path, is_directory=True)
