"""Views for starting, monitoring and cancelling downloads."""

from __future__ import annotations

import logging

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from core.services import open_service
from core.services.request_utils import read_payload
from downloads.models import Download
from downloads.services import download_service, paths as path_service
from downloads.services.download_manager import DuplicateDownloadError, get_manager

logger = logging.getLogger("downloads")


@require_GET
def queue_page(request: HttpRequest) -> HttpResponse:
    """Download queue / active downloads page."""
    manager = get_manager()
    return render(
        request,
        "downloads/queue.html",
        {"tasks": manager.list_tasks(), "outputs": path_service.list_subdirectories()},
    )


@require_POST
def start_download(request: HttpRequest) -> JsonResponse:
    """Validate a request, enqueue a task and return its status."""
    payload = read_payload(request)
    try:
        task = download_service.build_task(payload, kind=payload.get("kind"))
    except download_service.TaskRequestError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    # Persist before enqueueing so the record exists before the worker thread can
    # touch it; the worker then only ever updates this row (no insert race).
    download_service.persist_task(task)

    manager = get_manager()
    try:
        manager.submit(task)
    except DuplicateDownloadError as exc:
        Download.objects.filter(task_id=task.task_id).delete()
        return JsonResponse({"ok": False, "error": str(exc)}, status=409)

    return JsonResponse({"ok": True, "task": task.to_dict()}, status=201)


@require_GET
def task_status(request: HttpRequest, task_id: str) -> JsonResponse:
    """Return JSON status for a single task (live or from the database)."""
    task = get_manager().get(task_id)
    if task is not None:
        return JsonResponse({"ok": True, "task": task.to_dict()})

    record = Download.objects.filter(task_id=task_id).first()
    if record is None:
        return JsonResponse({"ok": False, "error": "Unknown task."}, status=404)
    return JsonResponse({"ok": True, "task": _record_to_dict(record), "persisted": True})


@require_POST
def cancel_download(request: HttpRequest, task_id: str) -> JsonResponse:
    """Request cancellation of an active or queued task."""
    if get_manager().cancel(task_id):
        return JsonResponse({"ok": True, "task_id": task_id})
    return JsonResponse(
        {"ok": False, "error": "This task is not active (it may already be finished)."},
        status=409,
    )


@require_GET
def queue_list(request: HttpRequest) -> JsonResponse:
    """Return all in-process tasks (queued, downloading and just finished)."""
    return JsonResponse({"ok": True, "tasks": get_manager().list_tasks()})


@require_POST
def open_folder(request: HttpRequest, task_id: str) -> JsonResponse:
    """Open the folder a task downloaded into (e.g. a playlist folder)."""
    record = Download.objects.filter(task_id=task_id).first()
    if record is None:
        return JsonResponse({"ok": False, "error": "Unknown task."}, status=404)
    target = record.output_directory or record.output_path
    if not target:
        return JsonResponse({"ok": False, "error": "No folder is recorded for this task."}, status=400)
    try:
        path = path_service.validate_existing_directory(target)
    except path_service.InvalidPathError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return open_service.open_path(path, is_directory=True)


@require_GET
def output_dirs(request: HttpRequest) -> JsonResponse:
    """List selectable output subdirectories within the allowed root."""
    entries = path_service.list_subdirectories(request.GET.get("path"))
    return JsonResponse({"ok": True, "entries": entries})


def _record_to_dict(record: Download) -> dict[str, object]:
    """Build a status payload from a persisted record (no live progress)."""
    return {
        "task_id": record.task_id,
        "kind": record.kind,
        "url": record.url,
        "title": record.title,
        "playlist_title": record.playlist_title,
        "status": record.status,
        "percentage": 100.0 if record.status == "completed" else 0.0,
        "speed": None,
        "eta": None,
        "downloaded_bytes": 0,
        "total_bytes": None,
        "current_video": None,
        "completed_videos": record.completed_videos,
        "total_videos": record.total_videos,
        "error": record.error_message,
        "output_path": record.output_path,
        "quality": record.quality,
        "format_selector": record.format_selector,
        "items": [],
        "created_at": record.created_at.timestamp(),
        "finished_at": record.completed_at.timestamp() if record.completed_at else None,
    }
